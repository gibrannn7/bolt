import asyncio
import logging
import math
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple
import numpy as np

from src.domain.dtos import (
    CandleDTO,
    EngineCRankEntryDTO,
    HyperliquidAssetContextDTO,
    MarketAnomalyDTO,
    TradeRecordDTO,
)
from src.domain.enums import SignalDirection, StrategyType, VenueType
from src.domain.interfaces import (
    AiRadarServiceProtocol,
    HyperliquidVenueAdapter,
    TelemetryEventBusProtocol,
)
from src.domain.precision import hyperliquid_size_quantum
from src.use_cases.gate1_quant_filter import calculate_atr_14

logger = logging.getLogger(__name__)

_STABLECOIN_AND_PEG_SYMBOLS = frozenset(
    {
        "USDC",
        "USDT",
        "USDE",
        "DAI",
        "FDUSD",
        "TUSD",
        "USDD",
        "USDH",
        "PYUSD",
        "PAXG",
        "XAUT",
        "EURC",
        "USDT0",
    }
)


def _zscore_map(values: Dict[str, float]) -> Dict[str, float]:
    """Cross-sectional z-score normalization clamped to [-3.0, +3.0]."""
    if not values:
        return {}
    arr = np.asarray(list(values.values()), dtype=np.float64)
    mean = float(np.mean(arr))
    std = float(np.std(arr))
    if not math.isfinite(std) or std <= 1e-12:
        return {k: 0.0 for k in values}
    out: Dict[str, float] = {}
    for k, v in values.items():
        z = (v - mean) / std
        out[k] = max(-3.0, min(3.0, z)) if math.isfinite(z) else 0.0
    return out


class EngineCCrossSectional:
    """
    BOLT v3.0 Engine C (`CROSS_SECTIONAL_ROTATION` — 4H Rebalance Beta-Neutral Sleeve).

    Ranks the top 30 most liquid Hyperliquid perpetuals (excluding stablecoins and
    active Hazard Blacklist symbols) using a pure-quant multi-factor composite:
    - 60% Risk-adjusted multi-horizon momentum (`24h` + `72h` return / realized vol)
    - 25% 1h/4h OI expansion & volume liquidity momentum
    - 15% Funding carry edge (penalizes crowded longs / rewards favorable carry)

    Selects Top 1-2 (`LONG`) and Bottom 1-2 (`SHORT`) as a paired beta-neutral sleeve,
    with per-leg ATR stop-loss capped at `<= 3.5%`, and emits automatic 4H rotation exits
    whenever an open Engine C leg drops out of its top/bottom quartile.
    """

    TOP_UNIVERSE_SIZE: int = 30
    MIN_24H_VOLUME_USD: Decimal = Decimal("2000000")
    MAX_ENGINE_C_SL_PCT: Decimal = Decimal("0.035")
    MIN_ENGINE_C_SL_PCT: Decimal = Decimal("0.005")
    WEIGHT_MOMENTUM: float = 0.60
    WEIGHT_OI_VOLUME: float = 0.25
    WEIGHT_FUNDING_CARRY: float = 0.15
    MIN_UNIVERSE_FOR_ROTATION: int = 6

    def __init__(
        self,
        hyperliquid_client: Optional[HyperliquidVenueAdapter] = None,
        ai_radar: Optional[AiRadarServiceProtocol] = None,
        telemetry_bus: Optional[TelemetryEventBusProtocol] = None,
        legs_per_side: int = 2,
        hl_sl_atr_multiplier: Decimal = Decimal("2.4"),
        max_concurrent_candles: int = 4,
        min_hold_hours: float = 24.0,
        hold_top_k: int = 5,
        min_zscore_spread: float = 1.0,
    ) -> None:
        self._hl_client = hyperliquid_client
        self._ai_radar = ai_radar
        self._telemetry_bus = telemetry_bus
        self._legs_per_side = max(1, min(2, int(legs_per_side)))
        self._hl_sl_atr_multiplier = hl_sl_atr_multiplier
        self._candle_semaphore = asyncio.Semaphore(max(1, int(max_concurrent_candles)))
        self._min_hold_hours = max(0.0, float(min_hold_hours))
        self._hold_top_k = max(2, int(hold_top_k))
        self._min_zscore_spread = max(0.0, float(min_zscore_spread))
        self.latest_rankings: List[EngineCRankEntryDTO] = []

    @staticmethod
    def is_excluded_symbol(symbol: str) -> bool:
        s = (symbol or "").strip().upper()
        if not s:
            return True
        return s in _STABLECOIN_AND_PEG_SYMBOLS

    @classmethod
    def rank_universe_from_candles(
        cls,
        assets: Sequence[HyperliquidAssetContextDTO],
        candles_1h_by_coin: Dict[str, Sequence[CandleDTO]],
        oi_delta_1h_by_coin: Optional[Dict[str, Optional[float]]] = None,
        blacklisted_symbols: Optional[Sequence[str]] = None,
    ) -> List[EngineCRankEntryDTO]:
        """
        Pure, deterministic cross-sectional factor ranker usable both live and in backtests.
        Returns `EngineCRankEntryDTO` sorted descending by `composite_score` (rank 1 = strongest LONG).
        """
        bl_set = {s.strip().upper() for s in (blacklisted_symbols or ())}
        oi_map = oi_delta_1h_by_coin or {}

        raw_mom: Dict[str, float] = {}
        raw_oi_vol: Dict[str, float] = {}
        raw_carry: Dict[str, float] = {}
        meta_stats: Dict[str, Tuple[float, float, float]] = {}

        eligible_assets = [
            a
            for a in assets
            if not cls.is_excluded_symbol(a.coin)
            and a.coin.upper() not in bl_set
            and a.day_ntl_vlm.is_finite()
            and a.day_ntl_vlm >= cls.MIN_24H_VOLUME_USD
            and (a.mid_px > Decimal("0") or a.mark_px > Decimal("0"))
        ]
        eligible_assets.sort(key=lambda a: a.day_ntl_vlm, reverse=True)
        top_assets = eligible_assets[: cls.TOP_UNIVERSE_SIZE]

        for asset in top_assets:
            bars = list(candles_1h_by_coin.get(asset.coin) or ())
            if len(bars) < 26:
                continue
            bars.sort(key=lambda c: c.timestamp_open_ms)
            closes = np.asarray([float(c.close) for c in bars], dtype=np.float64)
            vols = np.asarray([float(c.volume) for c in bars], dtype=np.float64)
            if closes.size < 26 or not np.all(np.isfinite(closes)) or np.any(closes <= 0.0):
                continue

            close_now = float(closes[-1])
            close_24h = float(closes[-25])
            idx_72h = -73 if closes.size >= 73 else 0
            close_72h = float(closes[idx_72h])
            ret_24h = (close_now - close_24h) / close_24h
            ret_72h = (close_now - close_72h) / close_72h

            log_rets = np.diff(np.log(closes[-min(73, closes.size) :]))
            vol_1h = float(np.std(log_rets)) if log_rets.size >= 4 else 0.01
            realized_vol_24h = max(0.005, vol_1h * math.sqrt(24.0))

            risk_adj_mom = (0.55 * ret_24h + 0.45 * ret_72h) / realized_vol_24h

            # 25% factor: 1h OI delta + 4h volume surge + log liquidity stability
            oi_1h = oi_map.get(asset.coin)
            vol_recent_4h = float(np.sum(vols[-4:])) if vols.size >= 4 else 0.0
            vol_prev_mean_4h = (
                float(np.mean(vols[-28:-4])) * 4.0 if vols.size >= 28 else max(1.0, vol_recent_4h)
            )
            vol_expansion = (
                (vol_recent_4h / vol_prev_mean_4h) - 1.0
                if vol_prev_mean_4h > 0.0
                else 0.0
            )
            vol_expansion = max(-1.0, min(4.0, vol_expansion))
            log_liq = math.log10(max(1.0, float(asset.day_ntl_vlm)))
            oi_component = float(oi_1h) * 10.0 if (oi_1h is not None and math.isfinite(oi_1h)) else 0.0
            # Directional sign of OI/volume follows price momentum so rising OI on dump favors SHORT
            mom_sign = 1.0 if (0.55 * ret_24h + 0.45 * ret_72h) >= 0.0 else -1.0
            oi_vol_signal = mom_sign * (0.5 * oi_component + 0.5 * max(0.0, vol_expansion)) + (
                0.05 * (log_liq - 7.0)
            )

            # 15% factor: funding carry edge (-funding favors LONG with negative/low funding, SHORT with high positive funding)
            funding_carry = -float(asset.funding_hourly) if math.isfinite(asset.funding_hourly) else 0.0

            raw_mom[asset.coin] = risk_adj_mom
            raw_oi_vol[asset.coin] = oi_vol_signal
            raw_carry[asset.coin] = funding_carry
            meta_stats[asset.coin] = (ret_24h * 100.0, ret_72h * 100.0, realized_vol_24h * 100.0)

        if len(raw_mom) < cls.MIN_UNIVERSE_FOR_ROTATION:
            return []

        z_mom = _zscore_map(raw_mom)
        z_oi = _zscore_map(raw_oi_vol)
        z_carry = _zscore_map(raw_carry)

        scored: List[EngineCRankEntryDTO] = []
        for coin in raw_mom:
            comp = (
                cls.WEIGHT_MOMENTUM * z_mom[coin]
                + cls.WEIGHT_OI_VOLUME * z_oi[coin]
                + cls.WEIGHT_FUNDING_CARRY * z_carry[coin]
            )
            r24, r72, rvol_pct = meta_stats[coin]
            scored.append(
                EngineCRankEntryDTO(
                    coin=coin,
                    composite_score=round(comp, 4),
                    momentum_score=round(z_mom[coin], 4),
                    oi_volume_score=round(z_oi[coin], 4),
                    funding_carry_score=round(z_carry[coin], 4),
                    return_24h_pct=round(r24, 3),
                    return_72h_pct=round(r72, 3),
                    realized_vol_pct=round(rvol_pct, 3),
                    rank=1,
                )
            )

        scored.sort(key=lambda e: e.composite_score, reverse=True)
        return [
            entry.model_copy(update={"rank": idx + 1})
            for idx, entry in enumerate(scored)
        ]

    @staticmethod
    def compute_rotation_exits(
        open_trades: Sequence[TradeRecordDTO],
        rankings: Sequence[EngineCRankEntryDTO],
        blacklisted_symbols: Optional[Sequence[str]] = None,
        now_utc: Optional[datetime] = None,
        min_hold_hours: float = 0.0,
        hold_top_k: Optional[int] = None,
    ) -> List[TradeRecordDTO]:
        """
        Identifies open `CROSS_SECTIONAL_ROTATION` trades that dropped out of their
        hysteresis hold band (or entered the Hazard Blacklist) on a rebalance cycle.
        Honors `min_hold_hours` (e.g. 24h) before rank-drop rotation exits; blacklisted
        symbols always exit immediately.
        """
        if not open_trades:
            return []
        bl_set = {s.strip().upper() for s in (blacklisted_symbols or ())}
        n = len(rankings)
        rank_by_coin = {r.coin.upper(): r.rank for r in rankings}
        if n > 0:
            default_band = max(2, math.ceil(0.25 * n))
            top_hold_max_rank = (
                max(2, min(n // 2, int(hold_top_k)))
                if hold_top_k is not None
                else default_band
            )
            bottom_hold_min_rank = max(1, n - top_hold_max_rank + 1)
        else:
            top_hold_max_rank = 0
            bottom_hold_min_rank = 0

        to_exit: List[TradeRecordDTO] = []
        for trade in open_trades:
            if trade.strategy_type != StrategyType.CROSS_SECTIONAL_ROTATION:
                continue
            coin_u = trade.symbol_or_market_id.upper()
            if coin_u in bl_set:
                to_exit.append(trade)
                continue
            if min_hold_hours > 0.0 and now_utc is not None:
                held_h = (now_utc - trade.opened_at_utc).total_seconds() / 3600.0
                if held_h < min_hold_hours:
                    continue
            if n == 0:
                continue
            cur_rank = rank_by_coin.get(coin_u)
            if cur_rank is None:
                to_exit.append(trade)
                continue
            if trade.direction == SignalDirection.LONG and cur_rank > top_hold_max_rank:
                to_exit.append(trade)
            elif trade.direction == SignalDirection.SHORT and cur_rank < bottom_hold_min_rank:
                to_exit.append(trade)
        return to_exit

    def build_anomalies_from_rankings(
        self,
        rankings: Sequence[EngineCRankEntryDTO],
        assets_by_coin: Dict[str, HyperliquidAssetContextDTO],
        candles_1h_by_coin: Dict[str, Sequence[CandleDTO]],
        oi_delta_1h_by_coin: Optional[Dict[str, Optional[float]]] = None,
        now_utc: Optional[datetime] = None,
    ) -> List[MarketAnomalyDTO]:
        """
        Converts Top K (`LONG`) and Bottom K (`SHORT`) ranked perpetuals into
        `MarketAnomalyDTO` candidates (`StrategyType.CROSS_SECTIONAL_ROTATION`),
        enforcing per-leg ATR stop <= 3.5% and >= 0.5%.
        """
        if len(rankings) < self.MIN_UNIVERSE_FOR_ROTATION:
            return []
        if self._min_zscore_spread > 0.0:
            z_spread = float(rankings[0].composite_score - rankings[-1].composite_score)
            if z_spread < self._min_zscore_spread:
                return []
        ref_now = now_utc or datetime.now(timezone.utc)
        oi_map = oi_delta_1h_by_coin or {}
        legs = self._legs_per_side if len(rankings) >= 10 else 1

        top_picks = list(rankings[:legs])
        bottom_picks = list(reversed(rankings[-legs:]))
        selected: List[Tuple[EngineCRankEntryDTO, SignalDirection]] = []
        # Interleave LONG and SHORT to maintain paired beta-neutral balance
        for i in range(max(len(top_picks), len(bottom_picks))):
            if i < len(top_picks):
                if (
                    self._min_zscore_spread <= 0.0
                    or top_picks[i].composite_score >= (self._min_zscore_spread * 0.5)
                ):
                    selected.append((top_picks[i], SignalDirection.LONG))
            if i < len(bottom_picks):
                if (
                    self._min_zscore_spread <= 0.0
                    or bottom_picks[i].composite_score <= -(self._min_zscore_spread * 0.5)
                ):
                    selected.append((bottom_picks[i], SignalDirection.SHORT))

        anomalies: List[MarketAnomalyDTO] = []
        for entry, direction in selected:
            asset = assets_by_coin.get(entry.coin)
            if asset is None:
                continue
            current_px = asset.mid_px if asset.mid_px > Decimal("0") else asset.mark_px
            if not current_px.is_finite() or current_px <= Decimal("0"):
                continue

            bars = list(candles_1h_by_coin.get(entry.coin) or ())
            if len(bars) < 14:
                continue
            atr_1h = calculate_atr_14(bars, period=14)
            if atr_1h <= Decimal("0"):
                continue
            # Convert 1h ATR to 15m-equivalent volatility unit (sqrt(1/4) = 0.5)
            atr_15m_equiv = (atr_1h * Decimal("0.5")).quantize(Decimal("0.00000001"))
            sl_dist_pct = (self._hl_sl_atr_multiplier * atr_15m_equiv) / current_px
            if sl_dist_pct > self.MAX_ENGINE_C_SL_PCT:
                # Cap ATR stop cleanly at 3.5% if marginally over, reject extreme >5% spikes
                if sl_dist_pct > Decimal("0.055"):
                    continue
                atr_15m_equiv = (
                    (current_px * self.MAX_ENGINE_C_SL_PCT) / self._hl_sl_atr_multiplier
                ).quantize(Decimal("0.00000001"))
            elif sl_dist_pct < self.MIN_ENGINE_C_SL_PCT:
                atr_15m_equiv = (
                    (current_px * self.MIN_ENGINE_C_SL_PCT) / self._hl_sl_atr_multiplier
                ).quantize(Decimal("0.00000001"))

            # Map cross-sectional z-score magnitude into [70, 92] deterministic score
            z_mag = min(2.5, abs(entry.composite_score))
            quant_score = Decimal(f"{min(92.0, max(70.0, 70.0 + (z_mag / 2.5) * 22.0)):.2f}")

            spread = (
                abs(asset.impact_ask_px - asset.impact_bid_px)
                if (
                    asset.impact_bid_px is not None
                    and asset.impact_ask_px is not None
                    and asset.impact_bid_px.is_finite()
                    and asset.impact_ask_px.is_finite()
                )
                else Decimal("0.0")
            )
            sz_step = hyperliquid_size_quantum(sz_decimals=asset.sz_decimals)
            anomalies.append(
                MarketAnomalyDTO(
                    anomaly_id=f"hl-engc-{asset.coin.lower()}-{uuid.uuid4().hex[:8]}",
                    timestamp_utc=ref_now,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id=asset.coin,
                    asset_name_or_question=f"{asset.coin} Hyperliquid 4H Cross-Sectional Rotation",
                    target_token_id=None,
                    no_token_id=None,
                    sz_decimals=asset.sz_decimals,
                    tick_size=sz_step,
                    sz_decimals_or_tick=sz_step,
                    current_price=current_px,
                    rvol_ratio=1.5,
                    oi_delta_1h_pct=oi_map.get(asset.coin),
                    funding_rate_hourly=asset.funding_hourly,
                    vwap_distance_pct=0.0,
                    btc_1h_return_pct=0.0,
                    atr_14=atr_15m_equiv,
                    hours_to_resolution=None,
                    market_volume_usd=asset.day_ntl_vlm,
                    neg_risk=False,
                    bid_ask_spread=spread,
                    proposed_direction=direction,
                    strategy_type=StrategyType.CROSS_SECTIONAL_ROTATION,
                    quant_composite_score=quant_score,
                )
            )
        return anomalies

    async def scan_rotation(
        self,
        now_utc: Optional[datetime] = None,
    ) -> Tuple[List[MarketAnomalyDTO], List[EngineCRankEntryDTO]]:
        """
        Fetches top 30 liquid Hyperliquid perpetuals + 80h of 1h candles, ranks cross-sectionally,
        and returns `(candidate_anomalies, full_rankings)`.
        """
        if self._hl_client is None:
            return [], []
        ref_now = now_utc or datetime.now(timezone.utc)
        now_ms = int(ref_now.timestamp() * 1000)

        assets = await self._hl_client.fetch_meta_and_asset_ctxs()
        if not assets:
            return [], []

        bl_symbols: List[str] = []
        if self._ai_radar is not None:
            bl_symbols = [
                e.symbol for e in self._ai_radar.get_active_blacklist(now_utc=ref_now)
            ]

        eligible = [
            a
            for a in assets
            if not self.is_excluded_symbol(a.coin)
            and a.coin.upper() not in set(bl_symbols)
            and a.day_ntl_vlm >= self.MIN_24H_VOLUME_USD
        ]
        eligible.sort(key=lambda a: a.day_ntl_vlm, reverse=True)
        top_assets = eligible[: self.TOP_UNIVERSE_SIZE]
        assets_by_coin = {a.coin: a for a in top_assets}

        oi_metrics: Dict[str, Dict[str, Optional[float]]] = {}
        try:
            oi_metrics = await self._hl_client.record_oi_snapshots_and_get_metrics(
                top_assets, current_epoch_ms=now_ms
            )
        except Exception as exc:
            logger.warning("[WARN] Engine C OI metrics lookup failed (continuing): %s", exc)
        oi_delta_1h_by_coin = {
            coin: m.get("oi_delta_1h_pct") for coin, m in oi_metrics.items()
        }

        start_ms = now_ms - 80 * 3_600_000
        candles_1h_by_coin: Dict[str, List[CandleDTO]] = {}

        async def _fetch_one(coin: str) -> Tuple[str, List[CandleDTO]]:
            assert self._hl_client is not None
            async with self._candle_semaphore:
                try:
                    bars = await self._hl_client.fetch_candles(
                        coin=coin,
                        interval="1h",
                        start_time_ms=start_ms,
                        end_time_ms=now_ms,
                    )
                    return coin, bars
                except Exception as exc:
                    logger.debug("[WARN] Engine C 1h candle fetch failed for %s: %s", coin, exc)
                    return coin, []

        fetched = await asyncio.gather(*[_fetch_one(a.coin) for a in top_assets])
        for coin, bars in fetched:
            if bars:
                candles_1h_by_coin[coin] = bars

        rankings = self.rank_universe_from_candles(
            assets=top_assets,
            candles_1h_by_coin=candles_1h_by_coin,
            oi_delta_1h_by_coin=oi_delta_1h_by_coin,
            blacklisted_symbols=bl_symbols,
        )
        self.latest_rankings = rankings
        anomalies = self.build_anomalies_from_rankings(
            rankings=rankings,
            assets_by_coin=assets_by_coin,
            candles_1h_by_coin=candles_1h_by_coin,
            oi_delta_1h_by_coin=oi_delta_1h_by_coin,
            now_utc=ref_now,
        )

        if self._telemetry_bus is not None:
            top_names = [r.coin for r in rankings[:2]]
            bot_names = [r.coin for r in rankings[-2:]] if len(rankings) >= 2 else []
            self._telemetry_bus.emit(
                venue=VenueType.HYPERLIQUID.value,
                symbol="UNIVERSE",
                strategy=StrategyType.CROSS_SECTIONAL_ROTATION.value,
                stage="GATE1_SCAN",
                outcome="PASS" if anomalies else "DROP",
                direction="NONE",
                reason=(
                    f"Engine C ranked {len(rankings)} perps | "
                    f"LONG={','.join(top_names) or 'NONE'} SHORT={','.join(bot_names) or 'NONE'}"
                ),
                metrics={
                    "ranked_count": len(rankings),
                    "candidates_emitted": len(anomalies),
                    "top_longs": top_names,
                    "top_shorts": bot_names,
                },
                ts_utc=ref_now,
            )
        return anomalies, rankings
