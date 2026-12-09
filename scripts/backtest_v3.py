"""
BOLT v3.1 Multi-Regime Historical Hyperliquid Backtester ($0 Cost).

Fetches real historical 15m and 1h candles (`candleSnapshot`) plus hourly funding
rates (`fundingHistory`) from the public Hyperliquid Info API (or generates a
deterministic multi-regime synthetic dataset via `--offline-fixture` for CI/unit
tests), then replays and compares side-by-side with Per-Engine Attribution and
chronological 60% In-Sample / 40% Out-of-Sample Walk-Forward Validation:

  1. v2.0 Fixed-2R Baseline (Engine A+B, fixed 1.5% risk, fixed 2.0R TP, Taker-only)
  2. v3.0.2 Previous Defaults (Maker-First, BE=1.20R->+0.12R, TP1=1.80R, ATR=1.5x)
  3. v3.1 High-WR Dynamic TP (Maker-First & Taker-Only stress test: Engine B strict
     directional funding, Climax RVOL 8x/10x cap, 6h Post-SL cooldown, BE=0.95R->+0.10R,
     TP1=1.00R [50% harvest, floor +0.30R], 1.2x ATR Chandelier + 0.75x exhaustion tighten)

Usage:
    python scripts/backtest_v3.py --days 90
    python scripts/backtest_v3.py --days 90 --coins BTC,ETH,SOL,XRP,DOGE,SUI,NEAR,BCH,BNB,AVAX,JUP,LTC
    python scripts/backtest_v3.py --offline-fixture
"""

import argparse
import asyncio
import bisect
import json
import math
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import httpx
import numpy as np

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.config.settings import Settings
from src.domain.dtos import (
    AIVerificationResultDTO,
    BtcMacroRegimeDTO,
    CandleDTO,
    HyperliquidAssetContextDTO,
    MarketAnomalyDTO,
    TradeRecordDTO,
)
from src.domain.enums import (
    BtcRegimeState,
    ExecutionMode,
    OrderStatus,
    RiskRegimeMode,
    SignalDirection,
    StrategyType,
    VenueType,
)
from src.domain.precision import hyperliquid_size_quantum, round_hyperliquid_price, safe_decimal
from src.infrastructure.venues.hyperliquid_client import HyperliquidClient
from src.use_cases.engine_c_cross_sectional import EngineCCrossSectional
from src.use_cases.gate1_quant_filter import (
    Gate1QuantFilter,
    aggregate_1h_to_4h_candles,
    calculate_atr_14,
    compute_btc_macro_regime,
)
from src.use_cases.gate3_risk_engine import Gate3RiskEngine

DEFAULT_COINS = "BTC,ETH,SOL,XRP,DOGE,SUI,NEAR,BCH,BNB,AVAX,JUP,LTC"
FIFTEEN_MIN_MS = 900_000
ONE_HOUR_MS = 3_600_000
FOUR_HOUR_MS = 4 * ONE_HOUR_MS
ONE_DAY_MS = 86_400_000
WARMUP_BARS_15M = 220

MAKER_FEE_RATE = Decimal("0.00015")  # 1.5 bps
TAKER_FEE_RATE = Decimal("0.00045")  # 4.5 bps
TAKER_SLIPPAGE_RATE = Decimal("0.0004")  # 4.0 bps market/IOC slippage


@dataclass
class SimPosition:
    order_id: str
    coin: str
    strategy: StrategyType
    direction: SignalDirection
    opened_ms: int
    entry_price: Decimal
    initial_stop_price: Decimal
    stop_price: Decimal
    take_profit_price: Decimal
    initial_units: Decimal
    units: Decimal
    initial_notional_usd: Decimal
    notional_usd: Decimal
    margin_locked_usd: Decimal
    initial_risk_usd: Decimal
    entry_fee_usd: Decimal
    entry_slippage_usd: Decimal
    entry_fee_rate: Decimal
    initial_atr_15m: Decimal
    sz_decimals: int
    partial_tp_eligible: bool
    is_maker_entry: bool
    risk_regime_mode: str = "BASE"
    ratchet_stage: int = 0
    partial_tp_taken: bool = False
    realized_partial_pnl_usd: Decimal = Decimal("0")
    partial_gross_pnl_usd: Decimal = Decimal("0")
    partial_fees_usd: Decimal = Decimal("0")
    runner_peak_price: Optional[Decimal] = None


@dataclass
class SimClosedTrade:
    coin: str
    strategy: str
    direction: str
    opened_ms: int
    closed_ms: int
    entry_price: Decimal
    exit_price: Decimal
    initial_risk_usd: Decimal
    gross_pnl_usd: Decimal
    runner_gross_pnl_usd: Decimal
    fees_usd: Decimal
    slippage_usd: Decimal
    net_pnl_usd: Decimal
    r_multiple: float
    close_reason: str
    partial_tp_taken: bool
    is_maker_entry: bool
    risk_regime_mode: str


@dataclass
class BacktestConfig:
    enable_engine_a: bool = True
    enable_engine_b: bool = True
    enable_engine_c: bool = True
    max_daily_new_trades: Optional[int] = None
    hl_sl_atr_multiplier: Decimal = Decimal("2.4")
    hl_min_rvol: float = 2.2
    hl_min_clv: float = 0.65
    hl_min_adx_15m: float = 0.0
    hl_require_1h_ema_trend: bool = False
    hl_donchian_breakout_bars: int = 0
    hl_min_momentum_score: Decimal = Decimal("76")
    mr_min_rvol: float = 1.4
    mr_min_vwap_z: float = 2.0
    mr_min_clv: float = 0.65
    mr_long_max_rsi: float = 24.0
    mr_short_min_rsi: float = 76.0
    mr_min_crowded_funding: float = 0.00003
    mr_require_crowded_funding: bool = True
    engine_c_interval_hours: int = 4
    engine_c_min_hold_hours: float = 0.0
    engine_c_entry_top_k: int = 2
    engine_c_hold_top_k: int = 3
    engine_c_min_zscore_spread: float = 0.0
    engine_c_skip_stagnation_stop: bool = False
    symbol_cooldown_minutes: int = 90
    symbol_sl_cooldown_hours: float = 0.0
    hl_max_climax_rvol: Optional[float] = None
    hl_unconditional_climax_rvol: float = 10.0
    ratchet_be_trigger_r: Decimal = Decimal("1.20")
    ratchet_be_lock_r: Decimal = Decimal("0.12")
    partial_tp_trigger_r: Decimal = Decimal("1.80")
    partial_tp_fraction: Decimal = Decimal("0.50")
    runner_floor_lock_r: Decimal = Decimal("0.25")
    runner_atr_multiplier: Decimal = Decimal("1.5")
    runner_exhaustion_atr_multiplier: Optional[Decimal] = None
    enable_early_be_on_non_partial: bool = False
    start_ts_ms: Optional[int] = None
    end_ts_ms: Optional[int] = None

    @classmethod
    def v301_default(cls) -> "BacktestConfig":
        """Calibrated BOLT v3.0.1 / v3.0.2 production configuration (baseline for v3.1)."""
        return cls(
            enable_engine_a=True,
            enable_engine_b=True,
            enable_engine_c=False,
            max_daily_new_trades=6,
            hl_sl_atr_multiplier=Decimal("2.4"),
            hl_min_rvol=2.2,
            hl_min_clv=0.65,
            hl_min_adx_15m=25.0,
            hl_require_1h_ema_trend=True,
            hl_donchian_breakout_bars=20,
            hl_min_momentum_score=Decimal("76"),
            mr_min_rvol=1.4,
            mr_min_vwap_z=2.0,
            mr_min_clv=0.65,
            mr_long_max_rsi=24.0,
            mr_short_min_rsi=76.0,
            mr_min_crowded_funding=0.000010,
            mr_require_crowded_funding=True,
            engine_c_interval_hours=12,
            engine_c_min_hold_hours=24.0,
            engine_c_entry_top_k=2,
            engine_c_hold_top_k=5,
            engine_c_min_zscore_spread=1.0,
            engine_c_skip_stagnation_stop=True,
            symbol_cooldown_minutes=240,
            symbol_sl_cooldown_hours=0.0,
            hl_max_climax_rvol=None,
            ratchet_be_trigger_r=Decimal("1.20"),
            ratchet_be_lock_r=Decimal("0.12"),
            partial_tp_trigger_r=Decimal("1.80"),
            partial_tp_fraction=Decimal("0.50"),
            runner_floor_lock_r=Decimal("0.25"),
            runner_atr_multiplier=Decimal("1.5"),
            runner_exhaustion_atr_multiplier=None,
            enable_early_be_on_non_partial=False,
        )

    @classmethod
    def v302_default(cls) -> "BacktestConfig":
        """Alias for the BOLT v3.0.2 production baseline."""
        return cls.v301_default()

    @classmethod
    def v31_default(cls) -> "BacktestConfig":
        """
        Calibrated BOLT v3.1 High-WR Hybrid + Dynamic Early Partial-TP & Runner config
        (selected strictly on In-Sample 60% plateau and validated on unseen OOS 40%).
        """
        return cls(
            enable_engine_a=True,
            enable_engine_b=True,
            enable_engine_c=False,
            max_daily_new_trades=6,
            hl_sl_atr_multiplier=Decimal("2.4"),
            hl_min_rvol=2.2,
            hl_min_clv=0.65,
            hl_min_adx_15m=25.0,
            hl_require_1h_ema_trend=True,
            hl_donchian_breakout_bars=20,
            hl_min_momentum_score=Decimal("76"),
            mr_min_rvol=1.4,
            mr_min_vwap_z=2.0,
            mr_min_clv=0.65,
            mr_long_max_rsi=24.0,
            mr_short_min_rsi=76.0,
            mr_min_crowded_funding=0.000010,
            mr_require_crowded_funding=True,
            engine_c_interval_hours=12,
            engine_c_min_hold_hours=24.0,
            engine_c_entry_top_k=2,
            engine_c_hold_top_k=5,
            engine_c_min_zscore_spread=1.0,
            engine_c_skip_stagnation_stop=True,
            symbol_cooldown_minutes=240,
            symbol_sl_cooldown_hours=6.0,
            hl_max_climax_rvol=8.0,
            hl_unconditional_climax_rvol=10.0,
            ratchet_be_trigger_r=Decimal("0.95"),
            ratchet_be_lock_r=Decimal("0.10"),
            partial_tp_trigger_r=Decimal("1.00"),
            partial_tp_fraction=Decimal("0.50"),
            runner_floor_lock_r=Decimal("0.30"),
            runner_atr_multiplier=Decimal("1.2"),
            runner_exhaustion_atr_multiplier=Decimal("0.75"),
            enable_early_be_on_non_partial=True,
        )


@dataclass
class EngineAttributionRow:
    engine: str
    trades: int
    wins: int
    losses: int
    breakevens: int
    win_rate_pct: float
    win_rate_incl_partial_pct: float
    partial_tp_hits: int
    profit_factor: float
    payoff_ratio: float
    expectancy_r: float
    gross_pnl_usd: float
    friction_usd: float
    net_pnl_usd: float


@dataclass
class BacktestMetrics:
    label: str
    start_equity_usd: float
    end_equity_usd: float
    total_return_pct: float
    monthly_equiv_return_pct: float
    cagr_pct: float
    total_trades: int
    wins: int
    losses: int
    breakevens: int
    win_rate_pct: float
    win_rate_incl_partial_pct: float
    partial_tp_hits: int
    profit_factor: float
    payoff_ratio: float
    expectancy_r: float
    max_drawdown_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    total_fees_usd: float
    total_slippage_usd: float
    runner_closes: int
    runner_upside_contrib_pct: float
    maker_fill_rate_pct: float
    engine_counts: Dict[str, int] = field(default_factory=dict)
    days_covered: float = 0.0
    engine_attribution: List[Dict[str, Any]] = field(default_factory=list)


def aggregate_15m_to_1h(candles_15m: Sequence[CandleDTO]) -> List[CandleDTO]:
    buckets: Dict[int, List[CandleDTO]] = {}
    for c in candles_15m:
        b_open = (c.timestamp_open_ms // ONE_HOUR_MS) * ONE_HOUR_MS
        buckets.setdefault(b_open, []).append(c)
    out: List[CandleDTO] = []
    for b_open in sorted(buckets.keys()):
        grp = sorted(buckets[b_open], key=lambda x: x.timestamp_open_ms)
        out.append(
            CandleDTO(
                timestamp_open_ms=b_open,
                timestamp_close_ms=b_open + ONE_HOUR_MS,
                symbol=grp[0].symbol,
                interval="1h",
                open=grp[0].open,
                high=max(x.high for x in grp),
                low=min(x.low for x in grp),
                close=grp[-1].close,
                volume=sum((x.volume for x in grp), Decimal("0")),
                num_trades=sum(x.num_trades for x in grp),
            )
        )
    return out


def generate_offline_multi_regime_fixture(
    coins: Sequence[str],
    days: int = 90,
) -> Tuple[
    Dict[str, List[CandleDTO]],
    Dict[str, List[CandleDTO]],
    Dict[str, List[Tuple[int, float]]],
    Dict[str, int],
]:
    """
    Deterministic multi-regime synthetic 90-day dataset (15m + 1h + funding) covering:
    - Phase 1 (days 0-25): Trending Bull Rally with clean breakouts and altcoin dispersion
    - Phase 2 (days 25-50): Choppy Sideways Range with blow-off mean-reversion spikes
    - Phase 3 (days 50-70): Bear Selloff / Flash Crash (tests BTC regime guard + SHORT breakouts)
    - Phase 4 (days 70-90): Recovery & Cross-Sectional Rotation dispersion
    """
    rng = np.random.default_rng(302026)
    total_bars_15m = max(600, int(days) * 96 + WARMUP_BARS_15M)
    end_ms = int(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    start_ms = end_ms - total_bars_15m * FIFTEEN_MIN_MS

    base_prices: Dict[str, float] = {
        "BTC": 88000.0,
        "ETH": 3100.0,
        "SOL": 185.0,
        "XRP": 1.45,
        "DOGE": 0.28,
        "SUI": 3.20,
        "NEAR": 5.40,
        "BCH": 460.0,
        "BNB": 640.0,
        "AVAX": 36.0,
        "JUP": 1.15,
        "LTC": 92.0,
    }
    sz_decimals_map: Dict[str, int] = {
        "BTC": 4,
        "ETH": 3,
        "SOL": 2,
        "XRP": 0,
        "DOGE": 0,
        "SUI": 1,
        "NEAR": 1,
        "BCH": 2,
        "BNB": 2,
        "AVAX": 2,
        "JUP": 0,
        "LTC": 2,
    }

    # Generate shared BTC market factor across 4 distinct regimes
    market_rets = np.zeros(total_bars_15m, dtype=np.float64)
    for i in range(total_bars_15m):
        frac = i / float(total_bars_15m)
        if frac < 0.30:
            drift, vol = 0.00018, 0.0028
        elif frac < 0.56:
            drift, vol = 0.00001, 0.0032
        elif frac < 0.78:
            drift, vol = -0.00024, 0.0038
        else:
            drift, vol = 0.00022, 0.0030
        market_rets[i] = drift + rng.normal(0.0, vol)

    candles_15m_by_coin: Dict[str, List[CandleDTO]] = {}
    candles_1h_by_coin: Dict[str, List[CandleDTO]] = {}
    funding_by_coin: Dict[str, List[Tuple[int, float]]] = {}

    for idx, coin in enumerate(coins):
        c_up = coin.upper()
        beta = 1.0 if c_up == "BTC" else (1.15 + 0.12 * (idx % 4))
        # Relative alpha bias rotates across phases so Engine C has genuine cross-sectional spread
        alpha_sign = 1.0 if (idx % 3 == 0) else (-1.0 if (idx % 3 == 2) else 0.15)
        px = base_prices.get(c_up, 25.0 + idx * 7.0)
        bars: List[CandleDTO] = []
        fund_list: List[Tuple[int, float]] = []
        base_vol = 2_500_000.0 / max(0.05, px) / 96.0

        for i in range(total_bars_15m):
            t_open = start_ms + i * FIFTEEN_MIN_MS
            t_close = t_open + FIFTEEN_MIN_MS
            frac = i / float(total_bars_15m)
            # Rotate alpha leader/laggard halfway through
            rot_sign = alpha_sign if frac < 0.55 else -alpha_sign
            idio_drift = 0.00009 * rot_sign
            r = beta * market_rets[i] + idio_drift + rng.normal(0.0, 0.0024)

            # Inject deterministic breakout volume + directional impulse bursts every ~90 bars
            vol_mult = float(rng.lognormal(0.0, 0.35))
            if i > WARMUP_BARS_15M and ((i + idx * 17) % 88 == 0):
                burst_dir = 1.0 if (market_rets[max(0, i - 4) : i + 1].sum() >= 0) else -1.0
                r = burst_dir * 0.0095
                vol_mult = 3.6
            elif i > WARMUP_BARS_15M and ((i + idx * 23) % 137 == 0):
                # Blow-off exhaustion reversal candle
                r = -0.0085 if rot_sign > 0 else 0.0085
                vol_mult = 2.4

            o_px = px
            c_px = max(px * 0.1, px * math.exp(r))
            body_hi = max(o_px, c_px)
            body_lo = min(o_px, c_px)
            wick = abs(c_px - o_px) * 0.22 + o_px * 0.0014
            hi_px = body_hi + wick * (0.25 if c_px > o_px else 0.9)
            lo_px = max(o_px * 0.05, body_lo - wick * (0.9 if c_px > o_px else 0.25))
            vol_units = max(1.0, base_vol * vol_mult * (1.0 + abs(r) * 25.0))

            bars.append(
                CandleDTO(
                    timestamp_open_ms=t_open,
                    timestamp_close_ms=t_close,
                    symbol=c_up,
                    interval="15m",
                    open=Decimal(f"{o_px:.6f}"),
                    high=Decimal(f"{hi_px:.6f}"),
                    low=Decimal(f"{lo_px:.6f}"),
                    close=Decimal(f"{c_px:.6f}"),
                    volume=Decimal(f"{vol_units:.4f}"),
                    num_trades=int(80 * vol_mult),
                )
            )
            if i % 4 == 0:
                f_rate = 0.000012 * (1.0 if r > 0 else -1.0) - 0.000008 * rot_sign
                fund_list.append((t_open, round(f_rate, 7)))
            px = c_px

        candles_15m_by_coin[c_up] = bars
        candles_1h_by_coin[c_up] = aggregate_15m_to_1h(bars)
        funding_by_coin[c_up] = fund_list

    return candles_15m_by_coin, candles_1h_by_coin, funding_by_coin, sz_decimals_map


async def _post_info_polite(
    http_client: httpx.AsyncClient,
    info_url: str,
    payload: Dict[str, Any],
    max_retries: int = 5,
) -> Any:
    """Rate-limit-polite Hyperliquid Info POST with exponential 429 backoff."""
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            resp = await http_client.post(info_url, json=payload)
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After") or "0")
                wait_s = max(retry_after, 1.5 * (2**attempt))
                await asyncio.sleep(wait_s)
                continue
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_retries:
                await asyncio.sleep(1.2 * (2**attempt))
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Hyperliquid Info POST failed after {max_retries} attempts")


async def fetch_coin_candles_chunked(
    http_client: httpx.AsyncClient,
    info_url: str,
    coin: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    chunk_days: int,
    semaphore: asyncio.Semaphore,
) -> List[CandleDTO]:
    collected: Dict[int, CandleDTO] = {}
    chunk_ms = chunk_days * ONE_DAY_MS
    cursor = start_ms
    while cursor < end_ms:
        chunk_end = min(end_ms, cursor + chunk_ms)
        async with semaphore:
            try:
                raw_candles = await _post_info_polite(
                    http_client,
                    info_url,
                    {
                        "type": "candleSnapshot",
                        "req": {
                            "coin": coin,
                            "interval": interval,
                            "startTime": cursor,
                            "endTime": chunk_end,
                        },
                    },
                )
                if isinstance(raw_candles, list):
                    for item in raw_candles:
                        if not isinstance(item, dict):
                            continue
                        open_px = safe_decimal(item.get("o"), Decimal("0"))
                        high_px = safe_decimal(item.get("h"), Decimal("0"))
                        low_px = safe_decimal(item.get("l"), Decimal("0"))
                        close_px = safe_decimal(item.get("c"), Decimal("0"))
                        vol = safe_decimal(item.get("v"), Decimal("0"))
                        if close_px <= Decimal("0") or high_px < low_px:
                            continue
                        c = CandleDTO(
                            timestamp_open_ms=int(item.get("t", 0)),
                            timestamp_close_ms=int(item.get("T", 0)),
                            symbol=str(item.get("s", coin)),
                            interval=str(item.get("i", interval)),
                            open=open_px,
                            high=high_px,
                            low=low_px,
                            close=close_px,
                            volume=max(Decimal("0"), vol),
                            num_trades=int(item.get("n", 0)),
                        )
                        collected[c.timestamp_open_ms] = c
            except Exception as exc:
                print(
                    f"[WARN] candleSnapshot({coin}, {interval}) slice failed: {exc}",
                    file=sys.stderr,
                )
            await asyncio.sleep(0.32)
        cursor = chunk_end
    return [collected[k] for k in sorted(collected.keys())]


async def fetch_funding_history_chunked(
    http_client: httpx.AsyncClient,
    info_url: str,
    coin: str,
    start_ms: int,
    end_ms: int,
    semaphore: asyncio.Semaphore,
) -> List[Tuple[int, float]]:
    entries: Dict[int, float] = {}
    cursor = start_ms
    chunk_ms = 20 * ONE_DAY_MS
    while cursor < end_ms:
        chunk_end = min(end_ms, cursor + chunk_ms)
        async with semaphore:
            try:
                data = await _post_info_polite(
                    http_client,
                    info_url,
                    {
                        "type": "fundingHistory",
                        "coin": coin,
                        "startTime": cursor,
                        "endTime": chunk_end,
                    },
                )
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and "time" in item:
                            entries[int(item["time"])] = float(item.get("fundingRate") or 0.0)
            except Exception as exc:
                print(
                    f"[WARN] fundingHistory({coin}) slice failed: {exc}",
                    file=sys.stderr,
                )
            await asyncio.sleep(0.32)
        cursor = chunk_end
    return [(ts, entries[ts]) for ts in sorted(entries.keys())]


def save_dataset_cache(
    cache_path: Path,
    candles_15m: Dict[str, List[CandleDTO]],
    candles_1h: Dict[str, List[CandleDTO]],
    funding: Dict[str, List[Tuple[int, float]]],
    sz_decimals_map: Dict[str, int],
) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "candles_15m": {
            k: [c.model_dump(mode="json") for c in v] for k, v in candles_15m.items()
        },
        "candles_1h": {
            k: [c.model_dump(mode="json") for c in v] for k, v in candles_1h.items()
        },
        "funding": {k: [[ts, r] for ts, r in v] for k, v in funding.items()},
        "sz_decimals_map": sz_decimals_map,
    }
    cache_path.write_text(json.dumps(payload), encoding="utf-8")


def load_dataset_cache(
    cache_path: Path,
) -> Tuple[
    Dict[str, List[CandleDTO]],
    Dict[str, List[CandleDTO]],
    Dict[str, List[Tuple[int, float]]],
    Dict[str, int],
]:
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    c15 = {
        k: [CandleDTO.model_validate(item) for item in v]
        for k, v in raw.get("candles_15m", {}).items()
    }
    c1h = {
        k: [CandleDTO.model_validate(item) for item in v]
        for k, v in raw.get("candles_1h", {}).items()
    }
    fh = {
        k: [(int(pair[0]), float(pair[1])) for pair in v]
        for k, v in raw.get("funding", {}).items()
    }
    sz = {k: int(v) for k, v in raw.get("sz_decimals_map", {}).items()}
    return c15, c1h, fh, sz


async def load_live_hyperliquid_dataset(
    coins: Sequence[str],
    days: int,
    cache_file: Optional[str] = None,
) -> Tuple[
    Dict[str, List[CandleDTO]],
    Dict[str, List[CandleDTO]],
    Dict[str, List[Tuple[int, float]]],
    Dict[str, int],
]:
    if cache_file:
        cp = Path(cache_file)
        if cp.exists():
            return load_dataset_cache(cp)

    settings = Settings()
    end_ms = int(time.time() * 1000)
    # Hyperliquid retains at most 5,000 15m bars (~52 days); request 56 days in 28d chunks (2 calls/coin)
    effective_15m_days = min(days + 4, 56)
    start_15m_ms = end_ms - effective_15m_days * ONE_DAY_MS
    start_1h_ms = end_ms - (days + 6) * ONE_DAY_MS
    # Funding aligns with 15m replay window + 6d warmup (avoids wasting 429 quota on unused older months)
    start_fund_ms = end_ms - (effective_15m_days + 4) * ONE_DAY_MS
    semaphore = asyncio.Semaphore(1)

    candles_15m: Dict[str, List[CandleDTO]] = {}
    candles_1h: Dict[str, List[CandleDTO]] = {}
    funding: Dict[str, List[Tuple[int, float]]] = {}
    sz_decimals_map: Dict[str, int] = {}

    async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=8.0)) as http_client:
        try:
            meta = await _post_info_polite(
                http_client,
                settings.hyperliquid_info_url,
                {"type": "metaAndAssetCtxs"},
            )
            if isinstance(meta, list) and len(meta) >= 1 and isinstance(meta[0], dict):
                for u in meta[0].get("universe", []):
                    if isinstance(u, dict) and u.get("name"):
                        sz_decimals_map[str(u["name"])] = max(0, int(u.get("szDecimals", 2)))
        except Exception as exc:
            print(f"[WARN] metaAndAssetCtxs failed (using default szDecimals): {exc}", file=sys.stderr)
        await asyncio.sleep(0.35)

        for coin in coins:
            c15 = await fetch_coin_candles_chunked(
                http_client,
                settings.hyperliquid_info_url,
                coin,
                "15m",
                start_15m_ms,
                end_ms,
                chunk_days=28,
                semaphore=semaphore,
            )
            c1h = await fetch_coin_candles_chunked(
                http_client,
                settings.hyperliquid_info_url,
                coin,
                "1h",
                start_1h_ms,
                end_ms,
                chunk_days=96,
                semaphore=semaphore,
            )
            fh = await fetch_funding_history_chunked(
                http_client,
                settings.hyperliquid_info_url,
                coin,
                start_fund_ms,
                end_ms,
                semaphore,
            )
            if c15:
                candles_15m[coin] = c15
            if c1h:
                candles_1h[coin] = c1h
            elif c15:
                candles_1h[coin] = aggregate_15m_to_1h(c15)
            funding[coin] = fh

    if cache_file:
        save_dataset_cache(Path(cache_file), candles_15m, candles_1h, funding, sz_decimals_map)
    return candles_15m, candles_1h, funding, sz_decimals_map


def _lookup_funding(
    series: Sequence[Tuple[int, float]],
    ts_ms: int,
    times: Optional[Sequence[int]] = None,
) -> float:
    if not series:
        return 0.0
    t_arr = times if times is not None else [x[0] for x in series]
    idx = bisect.bisect_right(t_arr, ts_ms) - 1
    if idx < 0:
        return series[0][1]
    return series[idx][1]


def _lookup_funding_with_delta(
    series: Sequence[Tuple[int, float]],
    ts_ms: int,
    times: Optional[Sequence[int]] = None,
) -> Tuple[float, float]:
    """Returns `(current_hourly_funding, delta_vs_1h_ago)` using strictly closed prior samples."""
    if not series:
        return 0.0, 0.0
    t_arr = times if times is not None else [x[0] for x in series]
    idx = bisect.bisect_right(t_arr, ts_ms) - 1
    if idx < 0:
        return series[0][1], 0.0
    cur_val = series[idx][1]
    prev_val = series[idx - 1][1] if idx >= 1 else cur_val
    return cur_val, (cur_val - prev_val)


def _precompute_coin_arrays(bars: Sequence[CandleDTO]) -> Dict[str, np.ndarray]:
    n = len(bars)
    ts = np.array([c.timestamp_open_ms for c in bars], dtype=np.int64)
    opens = np.array([float(c.open) for c in bars], dtype=np.float64)
    highs = np.array([float(c.high) for c in bars], dtype=np.float64)
    lows = np.array([float(c.low) for c in bars], dtype=np.float64)
    closes = np.array([float(c.close) for c in bars], dtype=np.float64)
    vols = np.array([float(c.volume) for c in bars], dtype=np.float64)

    # EMA-50 and EMA-200
    ema50 = np.empty(n, dtype=np.float64)
    ema200 = np.empty(n, dtype=np.float64)
    a50 = 2.0 / 51.0
    a200 = 2.0 / 201.0
    if n > 0:
        ema50[0] = closes[0]
        ema200[0] = closes[0]
        for i in range(1, n):
            ema50[i] = a50 * closes[i] + (1.0 - a50) * ema50[i - 1]
            ema200[i] = a200 * closes[i] + (1.0 - a200) * ema200[i - 1]

    # ATR-14
    prev_c = np.roll(closes, 1)
    if n > 0:
        prev_c[0] = closes[0]
    tr = np.maximum(highs - lows, np.maximum(np.abs(highs - prev_c), np.abs(lows - prev_c)))
    atr14 = np.zeros(n, dtype=np.float64)
    if n >= 14:
        csum_tr = np.cumsum(np.insert(tr, 0, 0.0))
        atr14[13:] = (csum_tr[14:] - csum_tr[:-14]) / 14.0

    # Wilder RSI-14
    rsi14 = np.full(n, 50.0, dtype=np.float64)
    if n >= 15:
        deltas = np.diff(closes)
        gains = np.where(deltas > 0.0, deltas, 0.0)
        losses = np.where(deltas < 0.0, -deltas, 0.0)
        avg_g = float(np.mean(gains[:14]))
        avg_l = float(np.mean(losses[:14]))
        for i in range(14, len(deltas)):
            avg_g = (avg_g * 13.0 + gains[i]) / 14.0
            avg_l = (avg_l * 13.0 + losses[i]) / 14.0
            if avg_l <= 1e-12:
                rsi14[i + 1] = 100.0 if avg_g > 0.0 else 50.0
            else:
                rs = avg_g / avg_l
                rsi14[i + 1] = 100.0 - (100.0 / (1.0 + rs))

    # Wilder ADX-14 (directional trend strength filter, strictly closed bars)
    adx14 = np.zeros(n, dtype=np.float64)
    if n >= 29:
        up_move = np.diff(highs)
        down_move = -np.diff(lows)
        plus_dm = np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0)
        tr_d = tr[1:]
        sm_tr = float(np.sum(tr_d[:14]))
        sm_pdm = float(np.sum(plus_dm[:14]))
        sm_mdm = float(np.sum(minus_dm[:14]))
        dx_vals: List[float] = []
        for i in range(14, len(tr_d)):
            if i > 14:
                sm_tr = sm_tr - (sm_tr / 14.0) + float(tr_d[i])
                sm_pdm = sm_pdm - (sm_pdm / 14.0) + float(plus_dm[i])
                sm_mdm = sm_mdm - (sm_mdm / 14.0) + float(minus_dm[i])
            pdi = (100.0 * sm_pdm / sm_tr) if sm_tr > 1e-12 else 0.0
            mdi = (100.0 * sm_mdm / sm_tr) if sm_tr > 1e-12 else 0.0
            denom = pdi + mdi
            dx = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0
            dx_vals.append(dx)
            if len(dx_vals) == 14:
                adx_cur = float(np.mean(dx_vals))
                adx14[i + 1] = adx_cur
            elif len(dx_vals) > 14:
                adx_cur = ((adx_cur * 13.0) + dx) / 14.0
                adx14[i + 1] = adx_cur

    # RVOL-20
    rvol20 = np.zeros(n, dtype=np.float64)
    if n >= 21:
        csum_v = np.cumsum(np.insert(vols, 0, 0.0))
        sma20 = (csum_v[20:-1] - csum_v[:-21]) / 20.0
        with np.errstate(divide="ignore", invalid="ignore"):
            rvol20[20:] = np.where(sma20 > 0.0, vols[20:] / sma20, 0.0)

    # Rolling 24h notional volume
    ntl = closes * vols
    day_ntl = np.zeros(n, dtype=np.float64)
    csum_ntl = np.cumsum(np.insert(ntl, 0, 0.0))
    for i in range(n):
        lo_i = max(0, i - 95)
        day_ntl[i] = csum_ntl[i + 1] - csum_ntl[lo_i]

    # Daily UTC VWAP and StdDev (with early-session 0.5*ATR floor)
    vwap = np.copy(closes)
    vwap_std = np.zeros(n, dtype=np.float64)
    tp = (highs + lows + closes) / 3.0
    cur_day = -1
    day_bars = 0
    sum_v = 0.0
    sum_pv = 0.0
    sum_p2v = 0.0
    for i in range(n):
        d = int(ts[i] // ONE_DAY_MS)
        if d != cur_day:
            cur_day = d
            day_bars = 0
            sum_v = 0.0
            sum_pv = 0.0
            sum_p2v = 0.0
        day_bars += 1
        v_i = vols[i]
        p_i = tp[i]
        sum_v += v_i
        sum_pv += p_i * v_i
        sum_p2v += p_i * p_i * v_i
        if sum_v > 0.0:
            mu = sum_pv / sum_v
            var = max(0.0, (sum_p2v / sum_v) - (mu * mu))
            sd = math.sqrt(var)
        else:
            mu = closes[i]
            sd = 0.0
        if day_bars < 8 and atr14[i] > 0.0:
            sd = max(sd, 0.5 * atr14[i])
        vwap[i] = mu
        vwap_std[i] = sd

    return {
        "ts": ts,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": vols,
        "ema50": ema50,
        "ema200": ema200,
        "atr14": atr14,
        "rsi14": rsi14,
        "adx14": adx14,
        "rvol20": rvol20,
        "day_ntl": day_ntl,
        "vwap": vwap,
        "vwap_std": vwap_std,
    }


def _precompute_htf_1h_and_4h(bars_1h: Sequence[CandleDTO]) -> Dict[str, Any]:
    """Precomputes 1H EMA20/EMA50 and 4H EMA20 slope with zero lookahead."""
    n = len(bars_1h)
    ts_close = np.array([c.timestamp_close_ms for c in bars_1h], dtype=np.int64)
    closes = np.array([float(c.close) for c in bars_1h], dtype=np.float64)
    ema20 = np.empty(n, dtype=np.float64)
    ema50 = np.empty(n, dtype=np.float64)
    a20 = 2.0 / 21.0
    a50 = 2.0 / 51.0
    if n > 0:
        ema20[0] = closes[0]
        ema50[0] = closes[0]
        for i in range(1, n):
            ema20[i] = a20 * closes[i] + (1.0 - a20) * ema20[i - 1]
            ema50[i] = a50 * closes[i] + (1.0 - a50) * ema50[i - 1]
    bars_4h = aggregate_1h_to_4h_candles(bars_1h)
    n4 = len(bars_4h)
    ts4_close = np.array([c.timestamp_close_ms for c in bars_4h], dtype=np.int64)
    c4 = np.array([float(c.close) for c in bars_4h], dtype=np.float64)
    ema20_4h = np.empty(n4, dtype=np.float64)
    if n4 > 0:
        ema20_4h[0] = c4[0]
        for i in range(1, n4):
            ema20_4h[i] = a20 * c4[i] + (1.0 - a20) * ema20_4h[i - 1]
    return {
        "ts_close": ts_close,
        "close": closes,
        "ema20": ema20,
        "ema50": ema50,
        "ts4_close": ts4_close,
        "ema20_4h": ema20_4h,
    }


def compute_engine_attribution(
    closed_trades: Sequence[SimClosedTrade],
) -> List[EngineAttributionRow]:
    buckets: List[Tuple[str, List[SimClosedTrade]]] = [
        (
            "ENGINE_A_BREAKOUT",
            [t for t in closed_trades if t.strategy == StrategyType.MOMENTUM_BREAKOUT.value],
        ),
        (
            "ENGINE_B_SQUEEZE",
            [t for t in closed_trades if t.strategy == StrategyType.MEAN_REVERSION_SQUEEZE.value],
        ),
        (
            "ENGINE_C_ROTATION",
            [t for t in closed_trades if t.strategy == StrategyType.CROSS_SECTIONAL_ROTATION.value],
        ),
        ("COMBINED", list(closed_trades)),
    ]
    rows: List[EngineAttributionRow] = []
    for name, grp in buckets:
        wins = 0
        losses = 0
        bes = 0
        net_pos_count = 0
        partial_hits = 0
        gross_win = 0.0
        gross_loss = 0.0
        gross_pnl = 0.0
        friction = 0.0
        net_pnl = 0.0
        r_vals: List[float] = []
        for t in grp:
            n_f = float(t.net_pnl_usd)
            gross_pnl += float(t.gross_pnl_usd)
            friction += float(t.fees_usd) + float(t.slippage_usd)
            net_pnl += n_f
            r_vals.append(t.r_multiple)
            if t.partial_tp_taken:
                partial_hits += 1
            if n_f > 0.0:
                net_pos_count += 1
            if t.close_reason in ("TRAILING_BE_HIT", "TRAILING_RUNNER_BE"):
                bes += 1
            elif n_f > 0.0:
                wins += 1
                gross_win += n_f
            elif n_f < 0.0:
                losses += 1
                gross_loss += abs(n_f)
            else:
                bes += 1
        decisive = wins + losses
        wr = (wins / decisive) * 100.0 if decisive > 0 else 0.0
        wr_incl = (net_pos_count / len(grp)) * 100.0 if grp else 0.0
        pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (99.0 if gross_win > 0 else 0.0)
        avg_w = (gross_win / wins) if wins > 0 else 0.0
        avg_l = (gross_loss / losses) if losses > 0 else 0.0
        payoff = (avg_w / avg_l) if avg_l > 1e-9 else (99.0 if avg_w > 0 else 0.0)
        exp_r = float(np.mean(r_vals)) if r_vals else 0.0
        rows.append(
            EngineAttributionRow(
                engine=name,
                trades=len(grp),
                wins=wins,
                losses=losses,
                breakevens=bes,
                win_rate_pct=round(wr, 2),
                win_rate_incl_partial_pct=round(wr_incl, 2),
                partial_tp_hits=partial_hits,
                profit_factor=round(pf, 3),
                payoff_ratio=round(payoff, 3),
                expectancy_r=round(exp_r, 3),
                gross_pnl_usd=round(gross_pnl, 2),
                friction_usd=round(friction, 2),
                net_pnl_usd=round(net_pnl, 2),
            )
        )
    return rows


def _compute_metrics(
    label: str,
    start_equity: Decimal,
    end_equity: Decimal,
    closed_trades: Sequence[SimClosedTrade],
    daily_equity_points: Sequence[Tuple[int, float]],
    days_covered: float,
) -> BacktestMetrics:
    start_f = float(start_equity)
    end_f = float(end_equity)
    total_ret_pct = ((end_f - start_f) / start_f) * 100.0 if start_f > 0 else 0.0
    eff_days = max(1.0, float(days_covered))
    ratio = max(1e-6, end_f / start_f) if start_f > 0 else 1.0
    cagr_pct = ((ratio ** (365.0 / eff_days)) - 1.0) * 100.0
    monthly_pct = ((ratio ** (30.0 / eff_days)) - 1.0) * 100.0

    wins = 0
    losses = 0
    breakevens = 0
    net_pos_count = 0
    partial_tp_hits = 0
    gross_win = 0.0
    gross_loss = 0.0
    r_vals: List[float] = []
    total_fees = 0.0
    total_slip = 0.0
    runner_closes = 0
    total_gross_profit = 0.0
    runner_gross_profit = 0.0
    maker_count = 0
    engine_counts: Dict[str, int] = {}

    for t in closed_trades:
        net_f = float(t.net_pnl_usd)
        total_fees += float(t.fees_usd)
        total_slip += float(t.slippage_usd)
        r_vals.append(t.r_multiple)
        engine_counts[t.strategy] = engine_counts.get(t.strategy, 0) + 1
        if t.is_maker_entry:
            maker_count += 1
        if t.partial_tp_taken:
            partial_tp_hits += 1
        if net_f > 0.0:
            net_pos_count += 1
        if t.close_reason == "TRAILING_RUNNER_HIT":
            runner_closes += 1
        if float(t.gross_pnl_usd) > 0.0:
            total_gross_profit += float(t.gross_pnl_usd)
        if float(t.runner_gross_pnl_usd) > 0.0:
            runner_gross_profit += float(t.runner_gross_pnl_usd)

        if t.close_reason in ("TRAILING_BE_HIT", "TRAILING_RUNNER_BE"):
            breakevens += 1
        elif net_f > 0.0:
            wins += 1
            gross_win += net_f
        elif net_f < 0.0:
            losses += 1
            gross_loss += abs(net_f)
        else:
            breakevens += 1

    n_trades = len(closed_trades)
    decisive = wins + losses
    win_rate = (wins / decisive) * 100.0 if decisive > 0 else 0.0
    win_rate_incl_partial = (net_pos_count / n_trades) * 100.0 if n_trades > 0 else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (99.0 if gross_win > 0 else 0.0)
    avg_win = (gross_win / wins) if wins > 0 else 0.0
    avg_loss = (gross_loss / losses) if losses > 0 else 0.0
    payoff = (avg_win / avg_loss) if avg_loss > 1e-9 else (99.0 if avg_win > 0 else 0.0)
    expectancy_r = float(np.mean(r_vals)) if r_vals else 0.0

    # Max Drawdown + Sharpe/Sortino from daily equity series
    peak = start_f
    max_dd = 0.0
    eq_series = [start_f] + [pt[1] for pt in daily_equity_points]
    for eq in eq_series:
        if eq > peak:
            peak = eq
        if peak > 0.0:
            dd = ((peak - eq) / peak) * 100.0
            if dd > max_dd:
                max_dd = dd

    sharpe = 0.0
    sortino = 0.0
    if len(eq_series) >= 3:
        arr = np.asarray(eq_series, dtype=np.float64)
        daily_rets = np.diff(arr) / np.maximum(1e-6, arr[:-1])
        mean_r = float(np.mean(daily_rets))
        std_r = float(np.std(daily_rets, ddof=1)) if daily_rets.size > 1 else 0.0
        if std_r > 1e-12:
            sharpe = (mean_r / std_r) * math.sqrt(365.0)
        downside = daily_rets[daily_rets < 0.0]
        if downside.size >= 2:
            down_std = float(np.std(downside, ddof=1))
            if down_std > 1e-12:
                sortino = (mean_r / down_std) * math.sqrt(365.0)
        elif mean_r > 0.0:
            sortino = sharpe * 1.5

    runner_contrib = (
        (runner_gross_profit / total_gross_profit) * 100.0
        if total_gross_profit > 1e-9
        else 0.0
    )
    maker_rate = (maker_count / n_trades) * 100.0 if n_trades > 0 else 0.0

    attribution = [row.__dict__ for row in compute_engine_attribution(closed_trades)]
    return BacktestMetrics(
        label=label,
        start_equity_usd=round(start_f, 2),
        end_equity_usd=round(end_f, 2),
        total_return_pct=round(total_ret_pct, 2),
        monthly_equiv_return_pct=round(monthly_pct, 2),
        cagr_pct=round(cagr_pct, 2),
        total_trades=n_trades,
        wins=wins,
        losses=losses,
        breakevens=breakevens,
        win_rate_pct=round(win_rate, 2),
        win_rate_incl_partial_pct=round(win_rate_incl_partial, 2),
        partial_tp_hits=partial_tp_hits,
        profit_factor=round(pf, 3),
        payoff_ratio=round(payoff, 3),
        expectancy_r=round(expectancy_r, 3),
        max_drawdown_pct=round(max_dd, 2),
        sharpe_ratio=round(sharpe, 2),
        sortino_ratio=round(sortino, 2),
        total_fees_usd=round(total_fees, 4),
        total_slippage_usd=round(total_slip, 4),
        runner_closes=runner_closes,
        runner_upside_contrib_pct=round(runner_contrib, 2),
        maker_fill_rate_pct=round(maker_rate, 1),
        engine_counts=engine_counts,
        days_covered=round(eff_days, 1),
        engine_attribution=attribution,
    )


def run_simulation(
    *,
    label: str,
    mode: str,  # "v2_baseline" | "v3_taker" | "v3_maker"
    candles_15m_by_coin: Dict[str, List[CandleDTO]],
    candles_1h_by_coin: Dict[str, List[CandleDTO]],
    funding_by_coin: Dict[str, List[Tuple[int, float]]],
    sz_decimals_map: Dict[str, int],
    initial_equity_usd: Decimal = Decimal("100.00"),
    config: Optional[BacktestConfig] = None,
) -> BacktestMetrics:
    is_v3 = mode in ("v3_taker", "v3_maker")
    use_maker = mode == "v3_maker"
    cfg = config or BacktestConfig(enable_engine_c=is_v3)
    use_engine_a = cfg.enable_engine_a
    use_engine_b = cfg.enable_engine_b
    use_engine_c = is_v3 and cfg.enable_engine_c

    precomp: Dict[str, Dict[str, np.ndarray]] = {}
    ts_to_idx: Dict[str, Dict[int, int]] = {}
    all_ts_set: set[int] = set()

    for coin, bars in candles_15m_by_coin.items():
        if len(bars) < WARMUP_BARS_15M + 10:
            continue
        arrs = _precompute_coin_arrays(bars)
        precomp[coin] = arrs
        idx_map = {int(ts_v): i for i, ts_v in enumerate(arrs["ts"])}
        ts_to_idx[coin] = idx_map
        for ts_v in arrs["ts"][WARMUP_BARS_15M:]:
            ts_int = int(ts_v)
            if cfg.start_ts_ms is not None and ts_int < cfg.start_ts_ms:
                continue
            if cfg.end_ts_ms is not None and ts_int > cfg.end_ts_ms:
                continue
            all_ts_set.add(ts_int)

    timeline = sorted(all_ts_set)
    if len(timeline) < 2:
        return _compute_metrics(label, initial_equity_usd, initial_equity_usd, [], [], 1.0)

    # Build 1h and 4h BTC candles + per-coin 1h/4h HTF EMA arrays (zero lookahead)
    btc_1h_bars = candles_1h_by_coin.get("BTC") or (
        aggregate_15m_to_1h(candles_15m_by_coin["BTC"]) if "BTC" in candles_15m_by_coin else []
    )
    btc_1h_ts = [c.timestamp_close_ms for c in btc_1h_bars]
    coin_1h_ts = {
        coin: [c.timestamp_close_ms for c in bars]
        for coin, bars in candles_1h_by_coin.items()
    }
    htf_by_coin: Dict[str, Dict[str, Any]] = {
        coin: _precompute_htf_1h_and_4h(bars)
        for coin, bars in candles_1h_by_coin.items()
        if bars
    }
    funding_times_by_coin: Dict[str, List[int]] = {
        coin: [x[0] for x in series]
        for coin, series in funding_by_coin.items()
    }

    equity = initial_equity_usd
    peak_equity = initial_equity_usd
    locked_margin = Decimal("0")
    open_positions: Dict[str, SimPosition] = {}
    closed_trades: List[SimClosedTrade] = []
    cooldown_until_ms: Dict[str, int] = {}
    sl_cooldown_until_ms: Dict[str, int] = {}

    max_slots = 5 if is_v3 else 3
    max_same_dir = 3 if is_v3 else 2
    cb_hours = 8 if is_v3 else 24
    max_daily_dd = -0.08 if is_v3 else -0.05
    cb_until_ms = 0
    post_cb_defense = False
    consecutive_losses = 0
    cur_utc_day = -1
    daily_anchor_eq = initial_equity_usd
    daily_realized_pnl = Decimal("0")
    daily_new_trades = 0
    daily_equity_points: List[Tuple[int, float]] = []
    last_eng_c_bucket = -1
    eng_c_interval_ms = max(1, int(cfg.engine_c_interval_hours)) * ONE_HOUR_MS
    order_seq = 0
    last_btc_b_end = -1
    cached_btc_regime = BtcMacroRegimeDTO(state=BtcRegimeState.NEUTRAL)

    def _close_sim_position(
        pos: SimPosition,
        exit_px: Decimal,
        ts_ms: int,
        reason: str,
        is_maker_exit: bool = False,
    ) -> None:
        nonlocal equity, peak_equity, locked_margin, consecutive_losses, post_cb_defense, daily_realized_pnl, cb_until_ms
        is_long = pos.direction == SignalDirection.LONG
        gross_rem = (
            (exit_px - pos.entry_price) * pos.units
            if is_long
            else (pos.entry_price - exit_px) * pos.units
        )
        exit_fee_rate = MAKER_FEE_RATE if is_maker_exit else TAKER_FEE_RATE
        exit_fee = exit_px * pos.units * exit_fee_rate
        exit_slip = Decimal("0") if is_maker_exit else (exit_px * pos.units * TAKER_SLIPPAGE_RATE)
        unsettled_entry_fee = pos.units * pos.entry_price * pos.entry_fee_rate
        rem_net = gross_rem - unsettled_entry_fee - pos.entry_slippage_usd - exit_fee - exit_slip

        equity_delta = rem_net + unsettled_entry_fee + pos.entry_slippage_usd
        equity += equity_delta
        locked_margin = max(Decimal("0"), locked_margin - pos.margin_locked_usd)
        if equity > peak_equity:
            peak_equity = equity
        daily_realized_pnl += rem_net

        total_net = pos.realized_partial_pnl_usd + rem_net
        total_gross = pos.partial_gross_pnl_usd + gross_rem
        runner_gross = gross_rem if pos.partial_tp_taken else Decimal("0")
        total_fees = pos.entry_fee_usd + pos.partial_fees_usd + exit_fee
        total_slip = pos.entry_slippage_usd + exit_slip

        final_reason = reason
        if pos.partial_tp_taken and reason == "STOP_LOSS_HIT":
            final_reason = "TRAILING_RUNNER_HIT" if total_net > Decimal("0") else "TRAILING_RUNNER_BE"
        elif not pos.partial_tp_taken and reason == "STOP_LOSS_HIT":
            if pos.ratchet_stage >= 2 and total_net > Decimal("0"):
                final_reason = "TRAILING_PROFIT_LOCK_HIT"
            elif pos.ratchet_stage == 1 and abs(total_net) <= max(
                Decimal("0.15"), Decimal("0.20") * pos.initial_risk_usd
            ):
                final_reason = "TRAILING_BE_HIT"

        r_mult = (
            float(total_net / pos.initial_risk_usd)
            if pos.initial_risk_usd > Decimal("0")
            else 0.0
        )
        closed_trades.append(
            SimClosedTrade(
                coin=pos.coin,
                strategy=pos.strategy.value,
                direction=pos.direction.value,
                opened_ms=pos.opened_ms,
                closed_ms=ts_ms,
                entry_price=pos.entry_price,
                exit_price=exit_px,
                initial_risk_usd=pos.initial_risk_usd,
                gross_pnl_usd=total_gross,
                runner_gross_pnl_usd=runner_gross,
                fees_usd=total_fees,
                slippage_usd=total_slip,
                net_pnl_usd=total_net,
                r_multiple=round(r_mult, 4),
                close_reason=final_reason,
                partial_tp_taken=pos.partial_tp_taken,
                is_maker_entry=pos.is_maker_entry,
                risk_regime_mode=pos.risk_regime_mode,
            )
        )
        open_positions.pop(pos.coin, None)

        if (
            is_v3
            and final_reason == "STOP_LOSS_HIT"
            and cfg.symbol_sl_cooldown_hours > 0.0
        ):
            sl_cd_ms = int(cfg.symbol_sl_cooldown_hours * ONE_HOUR_MS)
            sl_cooldown_until_ms[pos.coin] = max(
                sl_cooldown_until_ms.get(pos.coin, 0), ts_ms + sl_cd_ms
            )

        if final_reason in ("TRAILING_BE_HIT", "TRAILING_RUNNER_BE"):
            consecutive_losses = 0
        elif total_net < -(Decimal("0.002") * daily_anchor_eq):
            consecutive_losses += 1
            if consecutive_losses >= 3:
                cb_until_ms = ts_ms + cb_hours * ONE_HOUR_MS
                consecutive_losses = 0
                post_cb_defense = is_v3
        else:
            consecutive_losses = 0
            if total_net > Decimal("0"):
                post_cb_defense = False

    def _try_open_position(
        *,
        coin: str,
        strategy: StrategyType,
        direction: SignalDirection,
        ts_ms: int,
        entry_px: Decimal,
        atr_15m: Decimal,
        quant_score: Decimal,
        daily_vwap: Optional[Decimal],
        rvol_ratio: float,
    ) -> None:
        nonlocal equity, locked_margin, order_seq, daily_new_trades
        if coin in open_positions or len(open_positions) >= max_slots:
            return
        if ts_ms < cb_until_ms:
            return
        if ts_ms < cooldown_until_ms.get(coin, 0):
            return
        if ts_ms < sl_cooldown_until_ms.get(coin, 0):
            return
        if (
            is_v3
            and cfg.max_daily_new_trades is not None
            and daily_new_trades >= cfg.max_daily_new_trades
        ):
            return

        same_dir_cnt = sum(1 for p in open_positions.values() if p.direction == direction)
        if same_dir_cnt >= max_same_dir:
            return

        sz_dec = sz_decimals_map.get(coin, 2)
        quantum = hyperliquid_size_quantum(sz_decimals=sz_dec)
        sl_mult = cfg.hl_sl_atr_multiplier if is_v3 else Decimal("2.4")
        delta_sl = sl_mult * atr_15m
        sl_dist_pct = delta_sl / entry_px if entry_px > Decimal("0") else Decimal("1")

        max_sl = (
            Decimal("0.035")
            if strategy == StrategyType.CROSS_SECTIONAL_ROTATION
            else (Decimal("0.040") if is_v3 else Decimal("0.15"))
        )
        min_sl = Decimal("0.005") if is_v3 else Decimal("0.001")
        if sl_dist_pct > max_sl or sl_dist_pct < min_sl:
            return

        if is_v3:
            profile = Gate3RiskEngine.resolve_risk_regime_profile(
                current_equity_usd=equity,
                starting_equity_usd=initial_equity_usd,
                peak_equity_usd=peak_equity,
                consecutive_losses=consecutive_losses,
                post_cb_defense=post_cb_defense,
            )
            score_mult = Gate3RiskEngine.compute_quant_score_multiplier(quant_score)
            trade_risk_pct = min(
                Gate3RiskEngine.MAX_SINGLE_TRADE_RISK_PCT,
                profile.base_risk_pct * score_mult,
            )
            max_open_risk_pct = profile.max_portfolio_open_risk_pct
            eff_lev = profile.max_leverage
            regime_label = profile.mode.value
        else:
            trade_risk_pct = Decimal("0.015")
            max_open_risk_pct = Decimal("0.045")
            eff_lev = Decimal("2.0")
            regime_label = "BASE"

        # Portfolio total open-risk cap
        open_risk = Decimal("0")
        for p in open_positions.values():
            dist = (
                max(Decimal("0"), p.entry_price - p.stop_price)
                if p.direction == SignalDirection.LONG
                else max(Decimal("0"), p.stop_price - p.entry_price)
            )
            open_risk += dist * p.units
        max_open_risk_usd = equity * max_open_risk_pct
        rem_risk_usd = max(Decimal("0"), max_open_risk_usd - open_risk)
        if rem_risk_usd < equity * Decimal("0.0075"):
            return

        target_risk_usd = min(equity * trade_risk_pct, rem_risk_usd)
        avail_margin = max(Decimal("0"), equity - locked_margin)
        max_margin_trade = min(equity * Decimal("0.35"), avail_margin)
        max_notional = min(eff_lev * equity, eff_lev * max_margin_trade)
        notional = min(target_risk_usd / sl_dist_pct, max_notional)
        units = (notional / entry_px).quantize(quantum, rounding=ROUND_DOWN)
        notional_r = (units * entry_px).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if notional_r < Decimal("10.00"):
            # Try safe floor scale
            min_u = (Decimal("10.00") / entry_px).quantize(quantum, rounding=ROUND_HALF_UP)
            min_not = (min_u * entry_px).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            min_risk = min_u * delta_sl
            if (
                min_not >= Decimal("10.00")
                and min_not <= max_notional
                and min_risk <= target_risk_usd
                and (min_not / eff_lev) <= avail_margin
            ):
                units = min_u
                notional_r = min_not
            else:
                return
        if units <= Decimal("0"):
            return

        # Maker-First fill model: passive fills on calm/moderate RVOL (<3.5) and Engine C;
        # extreme velocity spikes (RVOL >= 3.5) simulate realistic IOC taker fallback (~25% fallback rate).
        is_maker = use_maker and (
            strategy == StrategyType.CROSS_SECTIONAL_ROTATION or rvol_ratio < 3.5
        )
        entry_fee_rate = MAKER_FEE_RATE if is_maker else TAKER_FEE_RATE
        entry_fee = notional_r * entry_fee_rate
        entry_slip = Decimal("0") if is_maker else (notional_r * TAKER_SLIPPAGE_RATE)

        partial_eligible = is_v3 and notional_r >= Decimal("24.00")
        is_mr = strategy == StrategyType.MEAN_REVERSION_SQUEEZE
        if partial_eligible and not is_mr:
            tp_mult = cfg.partial_tp_trigger_r
        elif is_mr:
            tp_mult = Decimal("1.6")
        else:
            tp_mult = Decimal("2.2") if is_v3 else Decimal("2.0")

        if direction == SignalDirection.LONG:
            sl_px = round_hyperliquid_price(entry_px - delta_sl, sz_decimals=sz_dec)
            tp_raw = entry_px + tp_mult * delta_sl
            if is_mr and daily_vwap is not None and daily_vwap > entry_px:
                tp_raw = min(tp_raw, daily_vwap)
            tp_px = round_hyperliquid_price(tp_raw, sz_decimals=sz_dec)
            if not (Decimal("0") < sl_px < entry_px < tp_px):
                return
        else:
            sl_px = round_hyperliquid_price(entry_px + delta_sl, sz_decimals=sz_dec)
            tp_raw = entry_px - tp_mult * delta_sl
            if is_mr and daily_vwap is not None and Decimal("0") < daily_vwap < entry_px:
                tp_raw = max(tp_raw, daily_vwap)
            tp_px = round_hyperliquid_price(tp_raw, sz_decimals=sz_dec)
            if not (Decimal("0") < tp_px < entry_px < sl_px):
                return

        margin_lock = (notional_r / eff_lev).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        equity -= entry_fee + entry_slip
        locked_margin += margin_lock
        order_seq += 1
        daily_new_trades += 1

        open_positions[coin] = SimPosition(
            order_id=f"sim-{order_seq}",
            coin=coin,
            strategy=strategy,
            direction=direction,
            opened_ms=ts_ms,
            entry_price=entry_px,
            initial_stop_price=sl_px,
            stop_price=sl_px,
            take_profit_price=tp_px,
            initial_units=units,
            units=units,
            initial_notional_usd=notional_r,
            notional_usd=notional_r,
            margin_locked_usd=margin_lock,
            initial_risk_usd=abs(entry_px - sl_px) * units,
            entry_fee_usd=entry_fee,
            entry_slippage_usd=entry_slip,
            entry_fee_rate=entry_fee_rate,
            initial_atr_15m=atr_15m,
            sz_decimals=sz_dec,
            partial_tp_eligible=partial_eligible,
            is_maker_entry=is_maker,
            risk_regime_mode=regime_label,
        )
        cooldown_until_ms[coin] = ts_ms + cfg.symbol_cooldown_minutes * 60_000

    # Replay bar-by-bar across unified 15m timeline
    for ts_ms in timeline:
        utc_day = ts_ms // ONE_DAY_MS
        if utc_day != cur_utc_day:
            if cur_utc_day != -1:
                daily_equity_points.append((cur_utc_day, float(equity)))
            cur_utc_day = utc_day
            daily_anchor_eq = equity
            daily_realized_pnl = Decimal("0")
            daily_new_trades = 0

        # 1. Manage existing open positions on current 15m bar (conservative SL-first ordering)
        for coin in list(open_positions.keys()):
            pos = open_positions[coin]
            idx = ts_to_idx.get(coin, {}).get(ts_ms)
            if idx is None:
                continue
            arrs = precomp[coin]
            hi = Decimal(f"{arrs['high'][idx]:.8f}")
            lo = Decimal(f"{arrs['low'][idx]:.8f}")
            cl = Decimal(f"{arrs['close'][idx]:.8f}")
            cur_atr = Decimal(f"{max(1e-8, float(arrs['atr14'][idx])):.8f}")
            is_long = pos.direction == SignalDirection.LONG
            init_r = abs(pos.entry_price - pos.initial_stop_price)

            # SL Check (conservative intrabar low/high check)
            if (is_long and lo <= pos.stop_price) or (not is_long and hi >= pos.stop_price):
                _close_sim_position(pos, pos.stop_price, ts_ms, "STOP_LOSS_HIT", is_maker_exit=False)
                continue

            # Partial-TP1 (+1.80R) or Fixed TP check
            if not pos.partial_tp_taken:
                tp_hit = (is_long and hi >= pos.take_profit_price) or (
                    not is_long and lo <= pos.take_profit_price
                )
                if tp_hit:
                    if pos.partial_tp_eligible and init_r > Decimal("0"):
                        # Harvest configured partial fraction at TP1 and convert remainder into uncapped ATR Runner
                        q = hyperliquid_size_quantum(sz_decimals=pos.sz_decimals)
                        closed_u = (pos.units * cfg.partial_tp_fraction).quantize(q, rounding=ROUND_DOWN)
                        rem_u = (pos.units - closed_u).quantize(q, rounding=ROUND_DOWN)
                        if closed_u > Decimal("0") and rem_u > Decimal("0"):
                            tp1_px = pos.take_profit_price
                            gross_p = (
                                (tp1_px - pos.entry_price) * closed_u
                                if is_long
                                else (pos.entry_price - tp1_px) * closed_u
                            )
                            p_entry_fee = closed_u * pos.entry_price * pos.entry_fee_rate
                            p_exit_fee_rate = MAKER_FEE_RATE if use_maker else TAKER_FEE_RATE
                            p_exit_fee = closed_u * tp1_px * p_exit_fee_rate
                            p_net = gross_p - p_entry_fee - p_exit_fee
                            closed_ratio = closed_u / pos.units
                            m_unlock = pos.margin_locked_usd * closed_ratio

                            equity += p_net + p_entry_fee
                            locked_margin = max(Decimal("0"), locked_margin - m_unlock)
                            if equity > peak_equity:
                                peak_equity = equity
                            daily_realized_pnl += p_net

                            floor_sl_raw = (
                                pos.entry_price + cfg.runner_floor_lock_r * init_r
                                if is_long
                                else pos.entry_price - cfg.runner_floor_lock_r * init_r
                            )
                            floor_sl = round_hyperliquid_price(
                                floor_sl_raw, sz_decimals=pos.sz_decimals
                            )
                            pos.partial_tp_taken = True
                            pos.units = rem_u
                            pos.notional_usd = rem_u * pos.entry_price
                            pos.margin_locked_usd = max(Decimal("0"), pos.margin_locked_usd - m_unlock)
                            pos.realized_partial_pnl_usd = p_net
                            pos.partial_gross_pnl_usd = gross_p
                            pos.partial_fees_usd = p_exit_fee
                            pos.ratchet_stage = 2
                            pos.runner_peak_price = max(tp1_px, hi) if is_long else min(tp1_px, lo)
                            if (is_long and floor_sl > pos.stop_price) or (
                                not is_long and floor_sl < pos.stop_price
                            ):
                                pos.stop_price = floor_sl
                            continue
                    _close_sim_position(
                        pos, pos.take_profit_price, ts_ms, "TAKE_PROFIT_HIT", is_maker_exit=use_maker
                    )
                    continue

            # Stagnation Time-Stop (18h, only before runner activation; Engine C uses its own rotation exits when configured)
            hold_h = (ts_ms - pos.opened_ms) / float(ONE_HOUR_MS)
            skip_stag = (
                cfg.engine_c_skip_stagnation_stop
                and pos.strategy == StrategyType.CROSS_SECTIONAL_ROTATION
            )
            if not skip_stag and not pos.partial_tp_taken and hold_h >= 18.0 and init_r > Decimal("0"):
                signed = (cl - pos.entry_price) if is_long else (pos.entry_price - cl)
                pnl_r = float(signed / init_r)
                if -0.30 <= pnl_r <= 0.40:
                    _close_sim_position(pos, cl, ts_ms, "TIME_STOP_STAGNANT", is_maker_exit=False)
                    continue

            # Advance trailing stops
            if init_r > Decimal("0"):
                if pos.partial_tp_taken:
                    best_px = hi if is_long else lo
                    exh_detected = False
                    if cfg.runner_exhaustion_atr_multiplier is not None:
                        hi_b = float(arrs["high"][idx])
                        lo_b = float(arrs["low"][idx])
                        cl_b = float(arrs["close"][idx])
                        rsi_b = float(arrs["rsi14"][idx])
                        raw_clv_b = (cl_b - lo_b) / (hi_b - lo_b) if hi_b > lo_b else 0.5
                        dir_clv_b = raw_clv_b if is_long else (1.0 - raw_clv_b)
                        cur_cl_r = float(
                            ((cl - pos.entry_price) if is_long else (pos.entry_price - cl)) / init_r
                        )
                        if cur_cl_r > float(Gate3RiskEngine.RUNNER_EXHAUSTION_TRIGGER_R):
                            exh_detected = Gate3RiskEngine.detect_runner_exhaustion(
                                direction=pos.direction,
                                rsi_14=rsi_b,
                                directional_clv=dir_clv_b,
                            )
                    new_peak, new_sl = Gate3RiskEngine.compute_runner_chandelier_stop(
                        entry_price=pos.entry_price,
                        current_price=best_px,
                        runner_peak_price=pos.runner_peak_price,
                        current_stop_loss=pos.stop_price,
                        initial_r_distance=init_r,
                        atr_15m=cur_atr,
                        direction=pos.direction,
                        runner_atr_multiplier=cfg.runner_atr_multiplier,
                        floor_lock_r=cfg.runner_floor_lock_r,
                        sz_decimals=pos.sz_decimals,
                        exhaustion_detected=exh_detected,
                        exhaustion_atr_multiplier=cfg.runner_exhaustion_atr_multiplier,
                    )
                    pos.runner_peak_price = new_peak
                    if new_sl is not None:
                        pos.stop_price = new_sl
                elif pos.partial_tp_eligible and pos.ratchet_stage < 1:
                    best_px = hi if is_long else lo
                    fav = (best_px - pos.entry_price) if is_long else (pos.entry_price - best_px)
                    if fav > Decimal("0") and (fav / init_r) >= cfg.ratchet_be_trigger_r:
                        lock_raw = (
                            pos.entry_price + cfg.ratchet_be_lock_r * init_r
                            if is_long
                            else pos.entry_price - cfg.ratchet_be_lock_r * init_r
                        )
                        lock_sl = round_hyperliquid_price(lock_raw, sz_decimals=pos.sz_decimals)
                        if (is_long and lock_sl > pos.stop_price) or (
                            not is_long and lock_sl < pos.stop_price
                        ):
                            pos.stop_price = lock_sl
                            pos.ratchet_stage = 1
                elif not pos.partial_tp_eligible and pos.ratchet_stage < 2:
                    best_px = hi if is_long else lo
                    step1_trig = (
                        cfg.ratchet_be_trigger_r
                        if (is_v3 and cfg.enable_early_be_on_non_partial)
                        else None
                    )
                    step1_lock = (
                        cfg.ratchet_be_lock_r
                        if (is_v3 and cfg.enable_early_be_on_non_partial)
                        else None
                    )
                    r_res = Gate3RiskEngine.compute_stepped_ratchet_stop(
                        entry_price=pos.entry_price,
                        current_price=best_px,
                        current_stop_loss=pos.stop_price,
                        initial_r_distance=init_r,
                        direction=pos.direction,
                        strategy_type=pos.strategy,
                        current_ratchet_stage=pos.ratchet_stage,
                        sz_decimals=pos.sz_decimals,
                        step1_trigger_r=step1_trig,
                        step1_lock_r=step1_lock,
                    )
                    if r_res is not None:
                        pos.stop_price, pos.ratchet_stage = r_res

        # Daily Drawdown Circuit Breaker Check
        if daily_anchor_eq > Decimal("0"):
            dd_today = float(daily_realized_pnl / daily_anchor_eq)
            if dd_today <= max_daily_dd and ts_ms >= cb_until_ms:
                cb_until_ms = ts_ms + cb_hours * ONE_HOUR_MS
                post_cb_defense = is_v3
                for c_open in list(open_positions.keys()):
                    p_open = open_positions[c_open]
                    i_c = ts_to_idx.get(c_open, {}).get(ts_ms)
                    px_c = (
                        Decimal(f"{precomp[c_open]['close'][i_c]:.8f}")
                        if i_c is not None
                        else p_open.entry_price
                    )
                    _close_sim_position(p_open, px_c, ts_ms, "CIRCUIT_BREAKER_HALT")

        if ts_ms < cb_until_ms:
            continue

        # 2. Compute BTC 4H Macro Regime & BTC 1h return
        btc_regime = BtcMacroRegimeDTO(state=BtcRegimeState.NEUTRAL)
        btc_1h_ret = 0.0
        if "BTC" in precomp and ts_ms in ts_to_idx["BTC"]:
            bi = ts_to_idx["BTC"][ts_ms]
            if bi >= 4:
                b_prev = float(precomp["BTC"]["close"][bi - 4])
                b_now = float(precomp["BTC"]["close"][bi])
                if b_prev > 0.0:
                    btc_1h_ret = (b_now - b_prev) / b_prev
        if is_v3 and btc_1h_bars:
            b_end = bisect.bisect_right(btc_1h_ts, ts_ms)
            if b_end >= 25:
                if b_end != last_btc_b_end:
                    last_btc_b_end = b_end
                    cached_btc_regime = compute_btc_macro_regime(
                        candles_1h=btc_1h_bars[max(0, b_end - 220) : b_end]
                    )
                btc_regime = cached_btc_regime

        # 3. Engine C Cross-Sectional Rotation Rebalance (UTC-aligned clock, 1H-ATR parity, hysteresis & min hold)
        eng_c_bucket = ts_ms // eng_c_interval_ms
        if use_engine_c and eng_c_bucket != last_eng_c_bucket:
            last_eng_c_bucket = eng_c_bucket
            c_assets: List[HyperliquidAssetContextDTO] = []
            c_1h_slice: Dict[str, List[CandleDTO]] = {}
            for coin, arrs in precomp.items():
                i_c = ts_to_idx[coin].get(ts_ms)
                if i_c is None:
                    continue
                c_bars_1h = candles_1h_by_coin.get(coin)
                if not c_bars_1h:
                    continue
                h_end = bisect.bisect_right(coin_1h_ts[coin], ts_ms)
                if h_end < 30:
                    continue
                c_1h_slice[coin] = c_bars_1h[max(0, h_end - 80) : h_end]
                cur_px_d = Decimal(f"{arrs['close'][i_c]:.8f}")
                c_assets.append(
                    HyperliquidAssetContextDTO(
                        coin=coin,
                        asset_index=0,
                        sz_decimals=sz_decimals_map.get(coin, 2),
                        max_leverage=10,
                        day_ntl_vlm=Decimal(f"{arrs['day_ntl'][i_c]:.2f}"),
                        funding_hourly=_lookup_funding(
                            funding_by_coin.get(coin, ()),
                            ts_ms,
                            funding_times_by_coin.get(coin),
                        ),
                        open_interest=1_000_000.0,
                        mark_px=cur_px_d,
                        mid_px=cur_px_d,
                        oracle_px=cur_px_d,
                        prev_day_px=cur_px_d,
                    )
                )
            rankings = EngineCCrossSectional.rank_universe_from_candles(
                assets=c_assets,
                candles_1h_by_coin=c_1h_slice,
            )
            if rankings:
                # Hysteresis rotation exit: honor minimum hold duration + Top-K / Bottom-K hold buffer
                rank_map = {r.coin: r.rank for r in rankings}
                n_r = len(rankings)
                hold_k = max(cfg.engine_c_entry_top_k, min(n_r // 2, cfg.engine_c_hold_top_k))
                bot_hold_min_rank = max(1, n_r - hold_k + 1)
                for coin in list(open_positions.keys()):
                    p = open_positions[coin]
                    if p.strategy != StrategyType.CROSS_SECTIONAL_ROTATION:
                        continue
                    held_h = (ts_ms - p.opened_ms) / float(ONE_HOUR_MS)
                    if held_h < cfg.engine_c_min_hold_hours:
                        continue
                    rk = rank_map.get(coin)
                    should_rot_exit = (
                        rk is None
                        or (p.direction == SignalDirection.LONG and rk > hold_k)
                        or (p.direction == SignalDirection.SHORT and rk < bot_hold_min_rank)
                    )
                    if should_rot_exit:
                        i_c = ts_to_idx[coin].get(ts_ms)
                        px_c = (
                            Decimal(f"{precomp[coin]['close'][i_c]:.8f}")
                            if i_c is not None
                            else p.entry_price
                        )
                        _close_sim_position(p, px_c, ts_ms, "ROTATION_EXIT_RANK_DROP")

                # Entry hysteresis: Top K (LONG) / Bottom K (SHORT) with minimum cross-sectional z-score spread
                legs = min(cfg.engine_c_entry_top_k, 2 if n_r >= 8 else 1)
                spread_ok = True
                if cfg.engine_c_min_zscore_spread > 0.0 and n_r >= 2:
                    z_spread = float(rankings[0].composite_score - rankings[-1].composite_score)
                    spread_ok = z_spread >= cfg.engine_c_min_zscore_spread
                if spread_ok:
                    picks = [(r, SignalDirection.LONG) for r in rankings[:legs]] + [
                        (r, SignalDirection.SHORT) for r in reversed(rankings[-legs:])
                    ]
                    for rk_entry, p_dir in picks:
                        if cfg.engine_c_min_zscore_spread > 0.0:
                            if p_dir == SignalDirection.LONG and rk_entry.composite_score < (
                                cfg.engine_c_min_zscore_spread * 0.5
                            ):
                                continue
                            if p_dir == SignalDirection.SHORT and rk_entry.composite_score > -(
                                cfg.engine_c_min_zscore_spread * 0.5
                            ):
                                continue
                        coin = rk_entry.coin
                        i_c = ts_to_idx.get(coin, {}).get(ts_ms)
                        if i_c is None:
                            continue
                        arrs = precomp[coin]
                        px_v = Decimal(f"{arrs['close'][i_c]:.8f}")
                        bars_1h_c = c_1h_slice.get(coin) or []
                        atr_1h_c = calculate_atr_14(bars_1h_c, period=14) if len(bars_1h_c) >= 14 else Decimal("0")
                        atr_v = (
                            (atr_1h_c * Decimal("0.5")).quantize(Decimal("0.00000001"))
                            if atr_1h_c > Decimal("0")
                            else Decimal(f"{arrs['atr14'][i_c]:.8f}")
                        )
                        if atr_v <= Decimal("0") or px_v <= Decimal("0"):
                            continue
                        sl_mult_c = cfg.hl_sl_atr_multiplier if is_v3 else Decimal("2.4")
                        sl_pct_c = (sl_mult_c * atr_v) / px_v
                        if sl_pct_c > Decimal("0.035"):
                            if sl_pct_c > Decimal("0.055"):
                                continue
                            atr_v = ((px_v * Decimal("0.035")) / sl_mult_c).quantize(Decimal("0.00000001"))
                        elif sl_pct_c < Decimal("0.005"):
                            atr_v = ((px_v * Decimal("0.005")) / sl_mult_c).quantize(Decimal("0.00000001"))
                        z_mag = min(2.5, abs(rk_entry.composite_score))
                        sc = Decimal(f"{min(92.0, max(70.0, 70.0 + (z_mag / 2.5) * 22.0)):.2f}")
                        _try_open_position(
                            coin=coin,
                            strategy=StrategyType.CROSS_SECTIONAL_ROTATION,
                            direction=p_dir,
                            ts_ms=ts_ms,
                            entry_px=px_v,
                            atr_15m=atr_v,
                            quant_score=sc,
                            daily_vwap=None,
                            rvol_ratio=1.5,
                        )

        # 4. Scan Engine A (MOMENTUM_BREAKOUT) and Engine B (MEAN_REVERSION_SQUEEZE)
        if len(open_positions) >= max_slots:
            continue

        eff_min_rvol_a = cfg.hl_min_rvol if is_v3 else 2.2
        eff_min_clv_a = cfg.hl_min_clv if is_v3 else 0.65
        eff_min_score_a = cfg.hl_min_momentum_score if is_v3 else Decimal("76")
        eff_min_adx = cfg.hl_min_adx_15m if is_v3 else 0.0
        eff_req_1h = cfg.hl_require_1h_ema_trend if is_v3 else False

        candidates: List[Tuple[float, str, StrategyType, SignalDirection, Decimal, Decimal, Decimal, Optional[Decimal], float]] = []
        for coin, arrs in precomp.items():
            if coin in open_positions:
                continue
            i = ts_to_idx[coin].get(ts_ms)
            if i is None or i < WARMUP_BARS_15M:
                continue
            day_v = float(arrs["day_ntl"][i])
            if day_v < 2_000_000.0:
                continue
            rvol = float(arrs["rvol20"][i])
            if rvol < min(eff_min_rvol_a, cfg.mr_min_rvol):
                continue
            atr_f = float(arrs["atr14"][i])
            cl_f = float(arrs["close"][i])
            op_f = float(arrs["open"][i])
            hi_f = float(arrs["high"][i])
            lo_f = float(arrs["low"][i])
            vwap_f = float(arrs["vwap"][i])
            vstd_f = float(arrs["vwap_std"][i])
            if atr_f <= 0.0 or cl_f <= 0.0 or vwap_f <= 0.0 or hi_f <= lo_f:
                continue

            z_val = (cl_f - vwap_f) / vstd_f if vstd_f > vwap_f * 1e-4 else 0.0
            c_prev_1h = float(arrs["close"][i - 4])
            ret_1h = (cl_f - c_prev_1h) / c_prev_1h if c_prev_1h > 0.0 else 0.0
            raw_clv = (cl_f - lo_f) / (hi_f - lo_f)
            fund_h, fund_1h_delta = _lookup_funding_with_delta(
                funding_by_coin.get(coin, ()),
                ts_ms,
                funding_times_by_coin.get(coin),
            )

            ema50_now = float(arrs["ema50"][i])
            ema50_prev = float(arrs["ema50"][i - 4])
            ema200_now = float(arrs["ema200"][i])
            adx_now = float(arrs["adx14"][i])

            # Optional 1H EMA20/EMA50 + 4H slope check (strictly closed HTF bars)
            htf_1h_long_ok = True
            htf_1h_short_ok = True
            if eff_req_1h:
                htf_d = htf_by_coin.get(coin)
                if htf_d is None:
                    htf_1h_long_ok = False
                    htf_1h_short_ok = False
                else:
                    h_idx = int(np.searchsorted(htf_d["ts_close"], ts_ms, side="right")) - 1
                    if h_idx < 50:
                        htf_1h_long_ok = False
                        htf_1h_short_ok = False
                    else:
                        e20_1h = float(htf_d["ema20"][h_idx])
                        e50_1h = float(htf_d["ema50"][h_idx])
                        htf_1h_long_ok = e20_1h > e50_1h
                        htf_1h_short_ok = e20_1h < e50_1h
                        # 4H EMA20 slope guard: disallow LONG if 4H EMA20 dropped > 1.0% over last 3 bars (12h)
                        h4_idx = int(np.searchsorted(htf_d["ts4_close"], ts_ms, side="right")) - 1
                        if h4_idx >= 3:
                            e20_4h_now = float(htf_d["ema20_4h"][h4_idx])
                            e20_4h_prev = float(htf_d["ema20_4h"][h4_idx - 3])
                            if e20_4h_prev > 0.0:
                                slope_4h = (e20_4h_now - e20_4h_prev) / e20_4h_prev
                                if slope_4h < -0.010:
                                    htf_1h_long_ok = False
                                if slope_4h > 0.010:
                                    htf_1h_short_ok = False

            # Engine A: MOMENTUM_BREAKOUT
            if use_engine_a and rvol >= eff_min_rvol_a and adx_now >= eff_min_adx:
                donch_n = cfg.hl_donchian_breakout_bars if is_v3 else 0
                donch_long_ok = True
                donch_short_ok = True
                if donch_n > 0 and i >= donch_n:
                    prev_hi = float(np.max(arrs["high"][i - donch_n : i]))
                    prev_lo = float(np.min(arrs["low"][i - donch_n : i]))
                    donch_long_ok = cl_f > prev_hi
                    donch_short_ok = cl_f < prev_lo
                htf_long = (
                    cl_f > ema50_now > ema200_now
                    and ema50_now > ema50_prev
                    and htf_1h_long_ok
                    and donch_long_ok
                )
                htf_short = (
                    cl_f < ema50_now < ema200_now
                    and ema50_now < ema50_prev
                    and htf_1h_short_ok
                    and donch_short_ok
                )
                climax_long_blocked = is_v3 and cfg.hl_max_climax_rvol is not None and (
                    rvol > cfg.hl_unconditional_climax_rvol
                    or (rvol > cfg.hl_max_climax_rvol and raw_clv < 0.80)
                )
                climax_short_blocked = is_v3 and cfg.hl_max_climax_rvol is not None and (
                    rvol > cfg.hl_unconditional_climax_rvol
                    or (rvol > cfg.hl_max_climax_rvol and (1.0 - raw_clv) < 0.80)
                )
                if (
                    htf_long
                    and not climax_long_blocked
                    and cl_f > vwap_f
                    and abs(z_val) <= 2.4
                    and ret_1h > 0.0
                    and cl_f > op_f
                    and raw_clv >= eff_min_clv_a
                    and fund_h <= 0.00005
                    and (btc_1h_ret > -0.02 or ret_1h > 0.015)
                ):
                    if not (is_v3 and btc_regime.state == BtcRegimeState.SEVERE_BEAR):
                        sc = Gate1QuantFilter.compute_momentum_composite_score(
                            rvol_ratio=rvol,
                            oi_delta_1h_pct=None,
                            directional_clv=raw_clv,
                            vwap_zscore=z_val,
                            funding_hourly=fund_h,
                            direction=SignalDirection.LONG,
                            btc_regime=btc_regime if is_v3 else None,
                        )
                        if sc >= eff_min_score_a:
                            candidates.append(
                                (
                                    float(sc),
                                    coin,
                                    StrategyType.MOMENTUM_BREAKOUT,
                                    SignalDirection.LONG,
                                    Decimal(f"{cl_f:.8f}"),
                                    Decimal(f"{atr_f:.8f}"),
                                    sc,
                                    Decimal(f"{vwap_f:.8f}"),
                                    rvol,
                                )
                            )
                            continue
                if (
                    htf_short
                    and not climax_short_blocked
                    and cl_f < vwap_f
                    and abs(z_val) <= 2.4
                    and ret_1h < 0.0
                    and op_f > cl_f
                    and (1.0 - raw_clv) >= eff_min_clv_a
                    and fund_h >= -0.00005
                ):
                    if not (is_v3 and btc_regime.state == BtcRegimeState.SEVERE_BULL):
                        sc = Gate1QuantFilter.compute_momentum_composite_score(
                            rvol_ratio=rvol,
                            oi_delta_1h_pct=None,
                            directional_clv=1.0 - raw_clv,
                            vwap_zscore=z_val,
                            funding_hourly=fund_h,
                            direction=SignalDirection.SHORT,
                            btc_regime=btc_regime if is_v3 else None,
                        )
                        if sc >= eff_min_score_a:
                            candidates.append(
                                (
                                    float(sc),
                                    coin,
                                    StrategyType.MOMENTUM_BREAKOUT,
                                    SignalDirection.SHORT,
                                    Decimal(f"{cl_f:.8f}"),
                                    Decimal(f"{atr_f:.8f}"),
                                    sc,
                                    Decimal(f"{vwap_f:.8f}"),
                                    rvol,
                                )
                            )
                            continue

            # Engine B: MEAN_REVERSION_SQUEEZE
            if (
                use_engine_b
                and day_v >= 3_000_000.0
                and rvol >= cfg.mr_min_rvol
                and abs(z_val) >= cfg.mr_min_vwap_z
            ):
                rsi_v = float(arrs["rsi14"][i])
                min_mr_clv = cfg.mr_min_clv if is_v3 else 0.58
                if z_val >= cfg.mr_min_vwap_z and rsi_v >= cfg.mr_short_min_rsi:
                    rev_clv = 1.0 - raw_clv
                    squeeze_unwind = fund_h < 0.0 and fund_1h_delta > 0.0
                    fund_ok = (not squeeze_unwind) and (
                        (not cfg.mr_require_crowded_funding)
                        or (fund_h >= cfg.mr_min_crowded_funding)
                    )
                    if rev_clv >= min_mr_clv and fund_ok:
                        sc = Gate1QuantFilter.compute_mean_reversion_composite_score(
                            rvol_ratio=rvol,
                            abs_vwap_zscore=abs(z_val),
                            directional_clv=rev_clv,
                            funding_hourly=fund_h,
                            oi_delta_1h_pct=0.0,
                            reversal_direction=SignalDirection.SHORT,
                            rsi_14=rsi_v,
                        )
                        candidates.append(
                            (
                                float(sc),
                                coin,
                                StrategyType.MEAN_REVERSION_SQUEEZE,
                                SignalDirection.SHORT,
                                Decimal(f"{cl_f:.8f}"),
                                Decimal(f"{atr_f:.8f}"),
                                sc,
                                Decimal(f"{vwap_f:.8f}"),
                                rvol,
                            )
                        )
                elif z_val <= -cfg.mr_min_vwap_z and rsi_v <= cfg.mr_long_max_rsi:
                    rev_clv = raw_clv
                    fund_ok = (not cfg.mr_require_crowded_funding) or (
                        fund_h <= -cfg.mr_min_crowded_funding
                    )
                    if rev_clv >= min_mr_clv and fund_ok and (
                        btc_1h_ret > -0.02 or ret_1h > 0.015
                    ):
                        sc = Gate1QuantFilter.compute_mean_reversion_composite_score(
                            rvol_ratio=rvol,
                            abs_vwap_zscore=abs(z_val),
                            directional_clv=rev_clv,
                            funding_hourly=fund_h,
                            oi_delta_1h_pct=0.0,
                            reversal_direction=SignalDirection.LONG,
                            rsi_14=rsi_v,
                        )
                        candidates.append(
                            (
                                float(sc),
                                coin,
                                StrategyType.MEAN_REVERSION_SQUEEZE,
                                SignalDirection.LONG,
                                Decimal(f"{cl_f:.8f}"),
                                Decimal(f"{atr_f:.8f}"),
                                sc,
                                Decimal(f"{vwap_f:.8f}"),
                                rvol,
                            )
                        )

        candidates.sort(key=lambda x: x[0], reverse=True)
        for _, coin, strat, d_sig, e_px, atr_v, sc, vwap_d, rvol in candidates[:2]:
            _try_open_position(
                coin=coin,
                strategy=strat,
                direction=d_sig,
                ts_ms=ts_ms,
                entry_px=e_px,
                atr_15m=atr_v,
                quant_score=sc,
                daily_vwap=vwap_d,
                rvol_ratio=rvol,
            )

    # Mark-to-market flatten remaining open positions at final bar for clean accounting
    last_ts = timeline[-1]
    for coin in list(open_positions.keys()):
        pos = open_positions[coin]
        last_close = Decimal(f"{precomp[coin]['close'][-1]:.8f}")
        _close_sim_position(pos, last_close, last_ts, "END_OF_BACKTEST")
    if cur_utc_day != -1:
        daily_equity_points.append((cur_utc_day, float(equity)))

    days_covered = max(1.0, (timeline[-1] - timeline[0]) / float(ONE_DAY_MS))
    return _compute_metrics(
        label=label,
        start_equity=initial_equity_usd,
        end_equity=equity,
        closed_trades=closed_trades,
        daily_equity_points=daily_equity_points,
        days_covered=days_covered,
    )


def format_comparison_report(
    v2_base: BacktestMetrics,
    v3_taker: BacktestMetrics,
    v3_maker: BacktestMetrics,
    coins: Sequence[str],
    source_label: str,
    v302_maker: Optional[BacktestMetrics] = None,
) -> str:
    fee_slip_taker = v3_taker.total_fees_usd + v3_taker.total_slippage_usd
    fee_slip_maker = v3_maker.total_fees_usd + v3_maker.total_slippage_usd
    fee_savings_usd = max(0.0, fee_slip_taker - fee_slip_maker)
    fee_savings_pct = (fee_savings_usd / fee_slip_taker * 100.0) if fee_slip_taker > 1e-9 else 0.0

    mid_m = v302_maker if v302_maker is not None else v3_taker
    mid_header = "v3.0.2 Prev (Maker)" if v302_maker is not None else "v3.1 Taker-Only"
    mid_fee = mid_m.total_fees_usd + mid_m.total_slippage_usd

    rows = [
        ("Total Return (%)", f"{v2_base.total_return_pct:+.2f}%", f"{mid_m.total_return_pct:+.2f}%", f"{v3_maker.total_return_pct:+.2f}%"),
        ("End Equity ($)", f"${v2_base.end_equity_usd:.2f}", f"${mid_m.end_equity_usd:.2f}", f"${v3_maker.end_equity_usd:.2f}"),
        ("Monthly Equiv (%)", f"{v2_base.monthly_equiv_return_pct:+.2f}%", f"{mid_m.monthly_equiv_return_pct:+.2f}%", f"{v3_maker.monthly_equiv_return_pct:+.2f}%"),
        ("CAGR (%)", f"{v2_base.cagr_pct:+.2f}%", f"{mid_m.cagr_pct:+.2f}%", f"{v3_maker.cagr_pct:+.2f}%"),
        ("Win Rate (Excl-BE)", f"{v2_base.win_rate_pct:.2f}%", f"{mid_m.win_rate_pct:.2f}%", f"{v3_maker.win_rate_pct:.2f}%"),
        ("Win Rate (Net>0 All)", f"{v2_base.win_rate_incl_partial_pct:.2f}%", f"{mid_m.win_rate_incl_partial_pct:.2f}%", f"{v3_maker.win_rate_incl_partial_pct:.2f}%"),
        ("Profit Factor", f"{v2_base.profit_factor:.3f}", f"{mid_m.profit_factor:.3f}", f"{v3_maker.profit_factor:.3f}"),
        ("Payoff Ratio (W/L)", f"{v2_base.payoff_ratio:.3f}x", f"{mid_m.payoff_ratio:.3f}x", f"{v3_maker.payoff_ratio:.3f}x"),
        ("Expectancy (R)", f"{v2_base.expectancy_r:+.3f}R", f"{mid_m.expectancy_r:+.3f}R", f"{v3_maker.expectancy_r:+.3f}R"),
        ("Max Drawdown (%)", f"{v2_base.max_drawdown_pct:.2f}%", f"{mid_m.max_drawdown_pct:.2f}%", f"{v3_maker.max_drawdown_pct:.2f}%"),
        ("Sharpe / Sortino", f"{v2_base.sharpe_ratio:.2f} / {v2_base.sortino_ratio:.2f}", f"{mid_m.sharpe_ratio:.2f} / {mid_m.sortino_ratio:.2f}", f"{v3_maker.sharpe_ratio:.2f} / {v3_maker.sortino_ratio:.2f}"),
        ("Total Trades", f"{v2_base.total_trades}", f"{mid_m.total_trades}", f"{v3_maker.total_trades}"),
        ("W / L / BE (PT1)", f"{v2_base.wins}/{v2_base.losses}/{v2_base.breakevens} ({v2_base.partial_tp_hits})", f"{mid_m.wins}/{mid_m.losses}/{mid_m.breakevens} ({mid_m.partial_tp_hits})", f"{v3_maker.wins}/{v3_maker.losses}/{v3_maker.breakevens} ({v3_maker.partial_tp_hits})"),
        ("Runner Closes", f"{v2_base.runner_closes}", f"{mid_m.runner_closes}", f"{v3_maker.runner_closes}"),
        ("Runner Upside Share", f"{v2_base.runner_upside_contrib_pct:.1f}%", f"{mid_m.runner_upside_contrib_pct:.1f}%", f"{v3_maker.runner_upside_contrib_pct:.1f}%"),
        ("Fees + Slippage ($)", f"${v2_base.total_fees_usd + v2_base.total_slippage_usd:.2f}", f"${mid_fee:.2f}", f"${fee_slip_maker:.2f}"),
        ("Maker Fill Rate", f"{v2_base.maker_fill_rate_pct:.1f}%", f"{mid_m.maker_fill_rate_pct:.1f}%", f"{v3_maker.maker_fill_rate_pct:.1f}%"),
    ]

    lines = [
        "=" * 96,
        f"BOLT v3.1 MULTI-REGIME BACKTEST REPORT | Source: {source_label} | Coverage: {v3_maker.days_covered:.1f} days",
        f"Universe ({len(coins)} coins): {', '.join(coins)}",
        "=" * 96,
        f"{'Metric':<24} | {'v2.0 Fixed-2R':>19} | {mid_header:>19} | {'v3.1 High-WR (Maker)':>20}",
        "-" * 96,
    ]
    for k, a, b, c in rows:
        lines.append(f"{k:<24} | {a:>19} | {b:>19} | {c:>20}")
    lines.extend(
        [
            "-" * 96,
            f"v3.1 Taker-Only Stress Test: Ret={v3_taker.total_return_pct:+.2f}%, WR={v3_taker.win_rate_pct:.2f}% (Net>0 {v3_taker.win_rate_incl_partial_pct:.2f}%), PF={v3_taker.profit_factor:.3f}, MaxDD={v3_taker.max_drawdown_pct:.2f}%",
            f"Maker-First Cost Savings vs v3.1 Taker-Only: ${fee_savings_usd:.2f} ({fee_savings_pct:.1f}% friction reduction)",
            f"v3.1 Maker-First Engine Mix: {json.dumps(v3_maker.engine_counts, sort_keys=True)}",
            "=" * 96,
        ]
    )
    return "\n".join(lines)


def format_attribution_table(
    title: str,
    attribution_rows: Sequence[Dict[str, Any]],
    extra_diag_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> str:
    lines = [
        "=" * 126,
        f"PER-ENGINE ATTRIBUTION | {title}",
        "=" * 126,
        f"{'Engine':<22} | {'Trades':>6} | {'WR(ExBE)':>8} | {'WR(Net>0)':>9} | {'PF':>6} | {'Payoff':>7} | {'Exp(R)':>8} | {'Gross($)':>9} | {'Frict($)':>9} | {'Net($)':>9}",
        "-" * 126,
    ]
    for r in attribution_rows:
        wr_pos = float(r.get("win_rate_incl_partial_pct", r["win_rate_pct"]))
        lines.append(
            f"{r['engine']:<22} | {r['trades']:>6} | {r['win_rate_pct']:>7.2f}% | {wr_pos:>8.2f}% | "
            f"{r['profit_factor']:>6.3f} | {r['payoff_ratio']:>6.3f}x | {r['expectancy_r']:>+7.3f}R | "
            f"{r['gross_pnl_usd']:>+9.2f} | {r['friction_usd']:>9.2f} | {r['net_pnl_usd']:>+9.2f}"
        )
    if extra_diag_rows:
        lines.append("-" * 126)
        for r in extra_diag_rows:
            wr_pos = float(r.get("win_rate_incl_partial_pct", r["win_rate_pct"]))
            lines.append(
                f"{r['engine']:<22} | {r['trades']:>6} | {r['win_rate_pct']:>7.2f}% | {wr_pos:>8.2f}% | "
                f"{r['profit_factor']:>6.3f} | {r['payoff_ratio']:>6.3f}x | {r['expectancy_r']:>+7.3f}R | "
                f"{r['gross_pnl_usd']:>+9.2f} | {r['friction_usd']:>9.2f} | {r['net_pnl_usd']:>+9.2f}"
            )
    lines.append("=" * 126)
    return "\n".join(lines)


def format_walk_forward_table(
    v2_is: BacktestMetrics,
    v2_oos: BacktestMetrics,
    v3_is: BacktestMetrics,
    v3_oos: BacktestMetrics,
    v302_is: Optional[BacktestMetrics] = None,
    v302_oos: Optional[BacktestMetrics] = None,
) -> str:
    if v302_is is not None and v302_oos is not None:
        rows6 = [
            ("Days Covered", f"{v2_is.days_covered:.1f}d", f"{v2_oos.days_covered:.1f}d", f"{v302_is.days_covered:.1f}d", f"{v302_oos.days_covered:.1f}d", f"{v3_is.days_covered:.1f}d", f"{v3_oos.days_covered:.1f}d"),
            ("Total Return (%)", f"{v2_is.total_return_pct:+.2f}%", f"{v2_oos.total_return_pct:+.2f}%", f"{v302_is.total_return_pct:+.2f}%", f"{v302_oos.total_return_pct:+.2f}%", f"{v3_is.total_return_pct:+.2f}%", f"{v3_oos.total_return_pct:+.2f}%"),
            ("Win Rate (Excl-BE)", f"{v2_is.win_rate_pct:.2f}%", f"{v2_oos.win_rate_pct:.2f}%", f"{v302_is.win_rate_pct:.2f}%", f"{v302_oos.win_rate_pct:.2f}%", f"{v3_is.win_rate_pct:.2f}%", f"{v3_oos.win_rate_pct:.2f}%"),
            ("Win Rate (Net>0)", f"{v2_is.win_rate_incl_partial_pct:.2f}%", f"{v2_oos.win_rate_incl_partial_pct:.2f}%", f"{v302_is.win_rate_incl_partial_pct:.2f}%", f"{v302_oos.win_rate_incl_partial_pct:.2f}%", f"{v3_is.win_rate_incl_partial_pct:.2f}%", f"{v3_oos.win_rate_incl_partial_pct:.2f}%"),
            ("Profit Factor", f"{v2_is.profit_factor:.3f}", f"{v2_oos.profit_factor:.3f}", f"{v302_is.profit_factor:.3f}", f"{v302_oos.profit_factor:.3f}", f"{v3_is.profit_factor:.3f}", f"{v3_oos.profit_factor:.3f}"),
            ("Payoff Ratio", f"{v2_is.payoff_ratio:.3f}x", f"{v2_oos.payoff_ratio:.3f}x", f"{v302_is.payoff_ratio:.3f}x", f"{v302_oos.payoff_ratio:.3f}x", f"{v3_is.payoff_ratio:.3f}x", f"{v3_oos.payoff_ratio:.3f}x"),
            ("Expectancy (R)", f"{v2_is.expectancy_r:+.3f}R", f"{v2_oos.expectancy_r:+.3f}R", f"{v302_is.expectancy_r:+.3f}R", f"{v302_oos.expectancy_r:+.3f}R", f"{v3_is.expectancy_r:+.3f}R", f"{v3_oos.expectancy_r:+.3f}R"),
            ("Max Drawdown (%)", f"{v2_is.max_drawdown_pct:.2f}%", f"{v2_oos.max_drawdown_pct:.2f}%", f"{v302_is.max_drawdown_pct:.2f}%", f"{v302_oos.max_drawdown_pct:.2f}%", f"{v3_is.max_drawdown_pct:.2f}%", f"{v3_oos.max_drawdown_pct:.2f}%"),
            ("Total Trades", f"{v2_is.total_trades}", f"{v2_oos.total_trades}", f"{v302_is.total_trades}", f"{v302_oos.total_trades}", f"{v3_is.total_trades}", f"{v3_oos.total_trades}"),
            ("Fees + Slip ($)", f"${v2_is.total_fees_usd + v2_is.total_slippage_usd:.2f}", f"${v2_oos.total_fees_usd + v2_oos.total_slippage_usd:.2f}", f"${v302_is.total_fees_usd + v302_is.total_slippage_usd:.2f}", f"${v302_oos.total_fees_usd + v302_oos.total_slippage_usd:.2f}", f"${v3_is.total_fees_usd + v3_is.total_slippage_usd:.2f}", f"${v3_oos.total_fees_usd + v3_oos.total_slippage_usd:.2f}"),
        ]
        lines = [
            "=" * 128,
            "WALK-FORWARD VALIDATION SPLIT (60% In-Sample vs 40% Out-of-Sample) | v2.0 vs v3.0.2 vs v3.1",
            "=" * 128,
            f"{'Metric':<18} | {'v2.0 IS':>14} | {'v2.0 OOS':>14} | {'v3.0.2 IS':>14} | {'v3.0.2 OOS':>14} | {'v3.1 IS':>14} | {'v3.1 OOS':>14}",
            "-" * 128,
        ]
        for k, a, b, c, d, e, f in rows6:
            lines.append(f"{k:<18} | {a:>14} | {b:>14} | {c:>14} | {d:>14} | {e:>14} | {f:>14}")
        lines.append("=" * 128)
        return "\n".join(lines)

    rows = [
        ("Days Covered", f"{v2_is.days_covered:.1f}d", f"{v2_oos.days_covered:.1f}d", f"{v3_is.days_covered:.1f}d", f"{v3_oos.days_covered:.1f}d"),
        ("Total Return (%)", f"{v2_is.total_return_pct:+.2f}%", f"{v2_oos.total_return_pct:+.2f}%", f"{v3_is.total_return_pct:+.2f}%", f"{v3_oos.total_return_pct:+.2f}%"),
        ("Win Rate (Excl-BE)", f"{v2_is.win_rate_pct:.2f}%", f"{v2_oos.win_rate_pct:.2f}%", f"{v3_is.win_rate_pct:.2f}%", f"{v3_oos.win_rate_pct:.2f}%"),
        ("Win Rate (Net>0)", f"{v2_is.win_rate_incl_partial_pct:.2f}%", f"{v2_oos.win_rate_incl_partial_pct:.2f}%", f"{v3_is.win_rate_incl_partial_pct:.2f}%", f"{v3_oos.win_rate_incl_partial_pct:.2f}%"),
        ("Profit Factor", f"{v2_is.profit_factor:.3f}", f"{v2_oos.profit_factor:.3f}", f"{v3_is.profit_factor:.3f}", f"{v3_oos.profit_factor:.3f}"),
        ("Payoff Ratio", f"{v2_is.payoff_ratio:.3f}x", f"{v2_oos.payoff_ratio:.3f}x", f"{v3_is.payoff_ratio:.3f}x", f"{v3_oos.payoff_ratio:.3f}x"),
        ("Expectancy (R)", f"{v2_is.expectancy_r:+.3f}R", f"{v2_oos.expectancy_r:+.3f}R", f"{v3_is.expectancy_r:+.3f}R", f"{v3_oos.expectancy_r:+.3f}R"),
        ("Max Drawdown (%)", f"{v2_is.max_drawdown_pct:.2f}%", f"{v2_oos.max_drawdown_pct:.2f}%", f"{v3_is.max_drawdown_pct:.2f}%", f"{v3_oos.max_drawdown_pct:.2f}%"),
        ("Total Trades", f"{v2_is.total_trades}", f"{v2_oos.total_trades}", f"{v3_is.total_trades}", f"{v3_oos.total_trades}"),
        ("Fees + Slip ($)", f"${v2_is.total_fees_usd + v2_is.total_slippage_usd:.2f}", f"${v2_oos.total_fees_usd + v2_oos.total_slippage_usd:.2f}", f"${v3_is.total_fees_usd + v3_is.total_slippage_usd:.2f}", f"${v3_oos.total_fees_usd + v3_oos.total_slippage_usd:.2f}"),
    ]
    lines = [
        "=" * 108,
        "WALK-FORWARD VALIDATION SPLIT (60% In-Sample vs 40% Out-of-Sample)",
        "=" * 108,
        f"{'Metric':<20} | {'v2.0 IS (60%)':>18} | {'v2.0 OOS (40%)':>18} | {'v3.1 IS (60%)':>18} | {'v3.1 OOS (40%)':>18}",
        "-" * 108,
    ]
    for k, a, b, c, d in rows:
        lines.append(f"{k:<20} | {a:>18} | {b:>18} | {c:>18} | {d:>18}")
    lines.append("=" * 108)
    return "\n".join(lines)


def compute_walk_forward_split_ts(
    candles_15m_by_coin: Dict[str, List[CandleDTO]],
    is_fraction: float = 0.60,
) -> Optional[Tuple[int, int, int]]:
    all_ts: set[int] = set()
    for bars in candles_15m_by_coin.values():
        if len(bars) >= WARMUP_BARS_15M + 10:
            for c in bars[WARMUP_BARS_15M:]:
                all_ts.add(c.timestamp_open_ms)
    timeline = sorted(all_ts)
    if len(timeline) < 20:
        return None
    split_idx = max(10, min(len(timeline) - 10, int(len(timeline) * is_fraction)))
    return timeline[0], timeline[split_idx], timeline[-1]


async def run_backtest_cli(
    days: int = 90,
    coins_csv: str = DEFAULT_COINS,
    initial_equity: Decimal = Decimal("100.00"),
    offline_fixture: bool = False,
    out_path: Optional[str] = None,
    cache_file: Optional[str] = None,
    v3_config: Optional[BacktestConfig] = None,
) -> Dict[str, Any]:
    coins = [c.strip().upper() for c in coins_csv.split(",") if c.strip()]
    if offline_fixture:
        c15, c1h, fh, sz_map = generate_offline_multi_regime_fixture(coins=coins, days=days)
        source_label = f"OFFLINE_SYNTHETIC_{days}D"
    else:
        c15, c1h, fh, sz_map = await load_live_hyperliquid_dataset(
            coins=coins, days=days, cache_file=cache_file
        )
        source_label = f"HYPERLIQUID_LIVE_API_{days}D"

    active_cfg = v3_config or BacktestConfig.v31_default()
    v302_cfg = BacktestConfig.v302_default()
    v2_base_cfg = BacktestConfig(enable_engine_c=False)
    eng_c_diag_cfg = BacktestConfig(
        **{
            **active_cfg.__dict__,
            "enable_engine_a": False,
            "enable_engine_b": False,
            "enable_engine_c": True,
        }
    )

    v2_res = run_simulation(
        label="v2.0 Fixed-2R Baseline",
        mode="v2_baseline",
        candles_15m_by_coin=c15,
        candles_1h_by_coin=c1h,
        funding_by_coin=fh,
        sz_decimals_map=sz_map,
        initial_equity_usd=initial_equity,
        config=v2_base_cfg,
    )
    v302_maker = run_simulation(
        label="v3.0.2 Previous Defaults (Maker-First)",
        mode="v3_maker",
        candles_15m_by_coin=c15,
        candles_1h_by_coin=c1h,
        funding_by_coin=fh,
        sz_decimals_map=sz_map,
        initial_equity_usd=initial_equity,
        config=v302_cfg,
    )
    v3_taker = run_simulation(
        label="v3.1 High-WR (Taker-Only)",
        mode="v3_taker",
        candles_15m_by_coin=c15,
        candles_1h_by_coin=c1h,
        funding_by_coin=fh,
        sz_decimals_map=sz_map,
        initial_equity_usd=initial_equity,
        config=active_cfg,
    )
    v3_maker = run_simulation(
        label="v3.1 High-WR (Maker-First)",
        mode="v3_maker",
        candles_15m_by_coin=c15,
        candles_1h_by_coin=c1h,
        funding_by_coin=fh,
        sz_decimals_map=sz_map,
        initial_equity_usd=initial_equity,
        config=active_cfg,
    )

    def _extract_diag_c_row(sim_metrics: BacktestMetrics) -> List[Dict[str, Any]]:
        for r in sim_metrics.engine_attribution:
            if r["engine"] == "ENGINE_C_ROTATION":
                return [{**r, "engine": "ENGINE_C_DIAG(OFF)"}]
        return []

    eng_c_full_diag: Optional[BacktestMetrics] = None
    full_extra_diag: List[Dict[str, Any]] = []
    if not active_cfg.enable_engine_c:
        eng_c_full_diag = run_simulation(
            label="Engine C Standalone Diagnostic (OFF by default)",
            mode="v3_maker",
            candles_15m_by_coin=c15,
            candles_1h_by_coin=c1h,
            funding_by_coin=fh,
            sz_decimals_map=sz_map,
            initial_equity_usd=initial_equity,
            config=eng_c_diag_cfg,
        )
        full_extra_diag = _extract_diag_c_row(eng_c_full_diag)

    report_txt = format_comparison_report(
        v2_res, v3_taker, v3_maker, coins, source_label, v302_maker=v302_maker
    )
    print(report_txt)
    print(
        format_attribution_table(
            "v3.1 Maker-First (Full Period)",
            v3_maker.engine_attribution,
            extra_diag_rows=full_extra_diag,
        )
    )

    wf_payload: Dict[str, Any] = {}
    wf_bounds = compute_walk_forward_split_ts(c15, is_fraction=0.60)
    if wf_bounds is not None:
        t_start, t_split, t_end = wf_bounds
        is_cfg = BacktestConfig(**{**active_cfg.__dict__, "start_ts_ms": t_start, "end_ts_ms": t_split})
        oos_cfg = BacktestConfig(**{**active_cfg.__dict__, "start_ts_ms": t_split + FIFTEEN_MIN_MS, "end_ts_ms": t_end})
        v302_is_cfg = BacktestConfig(**{**v302_cfg.__dict__, "start_ts_ms": t_start, "end_ts_ms": t_split})
        v302_oos_cfg = BacktestConfig(**{**v302_cfg.__dict__, "start_ts_ms": t_split + FIFTEEN_MIN_MS, "end_ts_ms": t_end})
        v2_is_cfg = BacktestConfig(**{**v2_base_cfg.__dict__, "start_ts_ms": t_start, "end_ts_ms": t_split})
        v2_oos_cfg = BacktestConfig(**{**v2_base_cfg.__dict__, "start_ts_ms": t_split + FIFTEEN_MIN_MS, "end_ts_ms": t_end})

        v2_is = run_simulation(
            label="v2.0 IS",
            mode="v2_baseline",
            candles_15m_by_coin=c15,
            candles_1h_by_coin=c1h,
            funding_by_coin=fh,
            sz_decimals_map=sz_map,
            initial_equity_usd=initial_equity,
            config=v2_is_cfg,
        )
        v2_oos = run_simulation(
            label="v2.0 OOS",
            mode="v2_baseline",
            candles_15m_by_coin=c15,
            candles_1h_by_coin=c1h,
            funding_by_coin=fh,
            sz_decimals_map=sz_map,
            initial_equity_usd=initial_equity,
            config=v2_oos_cfg,
        )
        v302_is = run_simulation(
            label="v3.0.2 Maker IS",
            mode="v3_maker",
            candles_15m_by_coin=c15,
            candles_1h_by_coin=c1h,
            funding_by_coin=fh,
            sz_decimals_map=sz_map,
            initial_equity_usd=initial_equity,
            config=v302_is_cfg,
        )
        v302_oos = run_simulation(
            label="v3.0.2 Maker OOS",
            mode="v3_maker",
            candles_15m_by_coin=c15,
            candles_1h_by_coin=c1h,
            funding_by_coin=fh,
            sz_decimals_map=sz_map,
            initial_equity_usd=initial_equity,
            config=v302_oos_cfg,
        )
        v3_is = run_simulation(
            label="v3.1 Maker IS",
            mode="v3_maker",
            candles_15m_by_coin=c15,
            candles_1h_by_coin=c1h,
            funding_by_coin=fh,
            sz_decimals_map=sz_map,
            initial_equity_usd=initial_equity,
            config=is_cfg,
        )
        v3_oos = run_simulation(
            label="v3.1 Maker OOS",
            mode="v3_maker",
            candles_15m_by_coin=c15,
            candles_1h_by_coin=c1h,
            funding_by_coin=fh,
            sz_decimals_map=sz_map,
            initial_equity_usd=initial_equity,
            config=oos_cfg,
        )
        is_extra_diag: List[Dict[str, Any]] = []
        oos_extra_diag: List[Dict[str, Any]] = []
        eng_c_is_diag: Optional[BacktestMetrics] = None
        eng_c_oos_diag: Optional[BacktestMetrics] = None
        if not active_cfg.enable_engine_c:
            eng_c_is_diag = run_simulation(
                label="Engine C Diag IS",
                mode="v3_maker",
                candles_15m_by_coin=c15,
                candles_1h_by_coin=c1h,
                funding_by_coin=fh,
                sz_decimals_map=sz_map,
                initial_equity_usd=initial_equity,
                config=BacktestConfig(**{**eng_c_diag_cfg.__dict__, "start_ts_ms": t_start, "end_ts_ms": t_split}),
            )
            eng_c_oos_diag = run_simulation(
                label="Engine C Diag OOS",
                mode="v3_maker",
                candles_15m_by_coin=c15,
                candles_1h_by_coin=c1h,
                funding_by_coin=fh,
                sz_decimals_map=sz_map,
                initial_equity_usd=initial_equity,
                config=BacktestConfig(
                    **{**eng_c_diag_cfg.__dict__, "start_ts_ms": t_split + FIFTEEN_MIN_MS, "end_ts_ms": t_end}
                ),
            )
            is_extra_diag = _extract_diag_c_row(eng_c_is_diag)
            oos_extra_diag = _extract_diag_c_row(eng_c_oos_diag)

        print(
            format_walk_forward_table(
                v2_is, v2_oos, v3_is, v3_oos, v302_is=v302_is, v302_oos=v302_oos
            )
        )
        print(
            format_attribution_table(
                "v3.1 Maker-First (In-Sample 60%)",
                v3_is.engine_attribution,
                extra_diag_rows=is_extra_diag,
            )
        )
        print(
            format_attribution_table(
                "v3.1 Maker-First (Out-of-Sample 40%)",
                v3_oos.engine_attribution,
                extra_diag_rows=oos_extra_diag,
            )
        )
        wf_payload = {
            "v2_is": v2_is.__dict__,
            "v2_oos": v2_oos.__dict__,
            "v302_is": v302_is.__dict__,
            "v302_oos": v302_oos.__dict__,
            "v3_is": v3_is.__dict__,
            "v3_oos": v3_oos.__dict__,
            "engine_c_diag_is": eng_c_is_diag.__dict__ if eng_c_is_diag is not None else None,
            "engine_c_diag_oos": eng_c_oos_diag.__dict__ if eng_c_oos_diag is not None else None,
        }

    payload: Dict[str, Any] = {
        "source": source_label,
        "coins": coins,
        "funding_records_by_coin": {k: len(v) for k, v in fh.items()},
        "v2_baseline": v2_res.__dict__,
        "v302_maker": v302_maker.__dict__,
        "v3_taker": v3_taker.__dict__,
        "v3_maker": v3_maker.__dict__,
        "engine_c_diag_full": eng_c_full_diag.__dict__ if eng_c_full_diag is not None else None,
        "walk_forward": wf_payload,
    }
    if out_path:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(
        description="BOLT v3.1 Multi-Regime Historical Hyperliquid Backtester"
    )
    parser.add_argument("--days", type=int, default=90, help="Lookback days (default: 90)")
    parser.add_argument(
        "--coins",
        type=str,
        default=DEFAULT_COINS,
        help="Comma-separated Hyperliquid perpetual coins",
    )
    parser.add_argument(
        "--equity",
        type=str,
        default="100.00",
        help="Starting paper equity in USD (default: 100.00)",
    )
    parser.add_argument(
        "--offline-fixture",
        action="store_true",
        help="Run deterministic synthetic multi-regime dataset (no network required)",
    )
    parser.add_argument(
        "--cache-file",
        type=str,
        default=None,
        help="Optional local cache JSON file to reuse live dataset across diagnostics",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="Optional path to save JSON comparison report",
    )
    args = parser.parse_args()
    asyncio.run(
        run_backtest_cli(
            days=max(7, int(args.days)),
            coins_csv=args.coins,
            initial_equity=safe_decimal(args.equity, Decimal("100.00")),
            offline_fixture=bool(args.offline_fixture),
            out_path=args.out,
            cache_file=args.cache_file,
        )
    )


if __name__ == "__main__":
    main()
