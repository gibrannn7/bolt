"""
BOLT v2.0 Built-In 30-Day Historical Hyperliquid Backtester ($0 Cost).

Fetches real historical 15-minute candles (`candleSnapshot`) and historical hourly
funding rates (`fundingHistory`) from the public Hyperliquid Info API, then replays
the exact production Gate 1 Engine A (`MOMENTUM_BREAKOUT`) and Engine B
(`MEAN_REVERSION_SQUEEZE`) filters alongside Gate 3 ATR-14 SL/TP, Trailing Breakeven,
18-hour Stagnation Time-Stop, 3.5 bps taker fees, and 4 bps slippage on $100.00 equity.

Usage:
    python scripts/backtest.py --days 30
    python scripts/backtest.py --days 14 --coins BTC,ETH,SOL,NEAR,kPEPE
    python scripts/backtest.py --days 30 --csv reports/backtest_v2_results.csv
"""

import argparse
import asyncio
import bisect
import csv
import math
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import httpx

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.config.settings import Settings
from src.domain.dtos import (
    AIVerificationResultDTO,
    CandleDTO,
    HyperliquidAssetContextDTO,
)
from src.domain.enums import SignalDirection, StrategyType
from src.domain.precision import safe_decimal
from src.infrastructure.venues.hyperliquid_client import HyperliquidClient
from src.use_cases.gate1_quant_filter import (
    Gate1QuantFilter,
    calculate_1h_return_pct,
    calculate_raw_clv,
    calculate_rvol,
)
from src.use_cases.gate3_risk_engine import Gate3RiskEngine

DEFAULT_COINS = "BTC,ETH,SOL,HYPE,NEAR,kPEPE,kBONK,XRP,SUI,DOGE"
FIFTEEN_MIN_MS = 900_000
ONE_DAY_MS = 86_400_000
CHUNK_DAYS = 15
TAKER_FEE_RATE = Decimal("0.00035")  # 3.5 bps per side
SLIPPAGE_RATE = Decimal("0.0004")    # 4.0 bps half-spread / market slippage
WARMUP_BARS = 220                    # 55h of 15m candles for converged EMA-200 warmup
DAY_BARS_15M = 96                    # Rolling 24h window for 24h notional volume


@dataclass
class OpenSimPosition:
    coin: str
    strategy: StrategyType
    direction: SignalDirection
    opened_ms: int
    entry_price: Decimal
    initial_stop_price: Decimal
    stop_price: Decimal
    take_profit_price: Decimal
    units: Decimal
    notional_usd: Decimal
    margin_locked_usd: Decimal
    entry_fee_usd: Decimal
    initial_atr_14: Decimal
    sz_decimals: int
    sl_atr_mult: Decimal
    trailing_be_mult: Decimal
    trailing_be_activated: bool = False
    quant_score: Decimal = Decimal("0")
    rvol_ratio: float = 0.0
    vwap_zscore: Optional[float] = None


@dataclass
class ClosedSimTrade:
    coin: str
    strategy: str
    direction: str
    opened_utc: str
    closed_utc: str
    hold_hours: float
    entry_price: Decimal
    exit_price: Decimal
    units: Decimal
    notional_usd: Decimal
    gross_pnl_usd: Decimal
    fees_usd: Decimal
    slippage_usd: Decimal
    net_pnl_usd: Decimal
    r_multiple: float
    close_reason: str
    quant_score: float
    rvol_ratio: float


async def fetch_coin_candles_chunked(
    hl_client: HyperliquidClient,
    coin: str,
    start_ms: int,
    end_ms: int,
    semaphore: asyncio.Semaphore,
) -> List[CandleDTO]:
    """Fetches 15m candles over multi-week windows in polite 15-day slices."""
    collected: Dict[int, CandleDTO] = {}
    chunk_ms = CHUNK_DAYS * ONE_DAY_MS
    cursor = start_ms
    while cursor < end_ms:
        chunk_end = min(end_ms, cursor + chunk_ms)
        async with semaphore:
            batch = await hl_client.fetch_candles(
                coin=coin,
                interval="15m",
                start_time_ms=cursor,
                end_time_ms=chunk_end,
            )
            await asyncio.sleep(0.15)
        for c in batch:
            collected[c.timestamp_open_ms] = c
        cursor = chunk_end + 1
    return [collected[ts] for ts in sorted(collected.keys())]


async def fetch_funding_history(
    http_client: httpx.AsyncClient,
    info_url: str,
    coin: str,
    start_ms: int,
    end_ms: int,
    semaphore: asyncio.Semaphore,
) -> List[Tuple[int, float]]:
    """
    Fetches historical hourly funding rates from Hyperliquid public Info API
    (`{"type": "fundingHistory"}`). Returns sorted `(time_ms, funding_rate)` pairs.
    """
    entries: Dict[int, float] = {}
    cursor = start_ms
    for _ in range(4):
        if cursor >= end_ms:
            break
        try:
            async with semaphore:
                resp = await http_client.post(
                    info_url,
                    json={
                        "type": "fundingHistory",
                        "coin": coin,
                        "startTime": cursor,
                        "endTime": end_ms,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                await asyncio.sleep(0.12)
        except Exception:
            break
        if not isinstance(data, list) or not data:
            break
        max_t = cursor
        for item in data:
            if not isinstance(item, dict):
                continue
            t_ms = int(item.get("time") or 0)
            rate = float(safe_decimal(item.get("fundingRate"), Decimal("0")))
            if t_ms > 0 and math.isfinite(rate):
                entries[t_ms] = rate
                if t_ms > max_t:
                    max_t = t_ms
        if len(data) < 480 or max_t <= cursor:
            break
        cursor = max_t + 1
    return sorted(entries.items(), key=lambda x: x[0])


def lookup_funding_at(
    funding_series: Sequence[Tuple[int, float]],
    ts_ms: int,
    fallback_rate: float,
) -> float:
    if not funding_series:
        return fallback_rate
    times = [x[0] for x in funding_series]
    idx = bisect.bisect_right(times, ts_ms) - 1
    if idx < 0:
        return funding_series[0][1]
    return funding_series[idx][1]


def estimate_historical_oi_delta_proxy(
    window_candles: Sequence[CandleDTO],
) -> float:
    """
    Deterministic zero-lookahead 1h OI-expansion proxy for historical replay when
    exchange historical 15m OI snapshots are unavailable:
    - Reversal/absorption bar opposing the prior 1h impulse (liquidation flush or
      blow-off wick rejection) -> unwinding/flat OI proxy (-1.2% to +0.5%).
    - Shrinking/stalling volume on last 2 bars vs prior 4 bars -> declining OI proxy (-0.5%).
    - Continuation bar aligned with 1h direction & elevated RVOL -> fresh OI entry (+1.8% to +6.5%).
    """
    if len(window_candles) < 22:
        return 0.0
    rvol = calculate_rvol([c.volume for c in window_candles], window=20)
    signed_ret_1h = calculate_1h_return_pct(window_candles)
    ret_1h = abs(signed_ret_1h)
    cur = window_candles[-1]
    raw_clv = calculate_raw_clv(cur)
    recent_2_vol = sum(float(c.volume) for c in window_candles[-2:]) / 2.0
    prior_4_vol = sum(float(c.volume) for c in window_candles[-6:-2]) / 4.0

    # Opposing absorption/rejection bar against the 1h move approximates liquidation unwind (stalling/falling OI)
    if signed_ret_1h <= -0.004 and raw_clv is not None and raw_clv >= 0.58:
        return -0.008
    if signed_ret_1h >= 0.004 and raw_clv is not None and raw_clv <= 0.42:
        return -0.008

    # Stalling volume relative to prior 1h burst
    if prior_4_vol > 0.0 and recent_2_vol < prior_4_vol * 0.90:
        return -0.005

    # Continuation directional impulse backed by elevated volume approximates fresh OI expansion
    bull_cont = signed_ret_1h >= 0.004 and cur.close > cur.open and (raw_clv is None or raw_clv >= 0.58)
    bear_cont = signed_ret_1h <= -0.004 and cur.close < cur.open and (raw_clv is None or raw_clv <= 0.42)
    if rvol >= 1.6 and (bull_cont or bear_cont):
        return round(min(0.065, 0.018 + max(0.0, (rvol - 1.6) * 0.015) + ret_1h * 0.6), 6)
    return 0.004


def compute_summary_metrics(
    trades: Sequence[ClosedSimTrade],
    initial_equity: Decimal,
    final_equity: Decimal,
    max_drawdown_pct: float,
    days: int,
) -> Dict[str, Any]:
    total = len(trades)
    wins = [t for t in trades if t.net_pnl_usd > Decimal("0")]
    losses = [t for t in trades if t.net_pnl_usd < Decimal("0")]
    gross_profit = sum((t.net_pnl_usd for t in wins), Decimal("0"))
    gross_loss = abs(sum((t.net_pnl_usd for t in losses), Decimal("0")))
    if gross_loss > Decimal("0"):
        profit_factor = float(gross_profit / gross_loss)
    elif gross_profit > Decimal("0"):
        profit_factor = 99.99
    else:
        profit_factor = 0.0

    net_pnl = final_equity - initial_equity
    net_pnl_pct = float((net_pnl / initial_equity) * Decimal("100")) if initial_equity > 0 else 0.0
    win_rate_pct = (len(wins) / total * 100.0) if total > 0 else 0.0
    expectancy_r = (sum(t.r_multiple for t in trades) / total) if total > 0 else 0.0
    total_fees = sum((t.fees_usd for t in trades), Decimal("0"))
    total_slippage = sum((t.slippage_usd for t in trades), Decimal("0"))
    trades_per_day = total / max(1, days)

    return {
        "total_trades": total,
        "trades_per_day": trades_per_day,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": win_rate_pct,
        "profit_factor": profit_factor,
        "net_pnl_usd": net_pnl,
        "net_pnl_pct": net_pnl_pct,
        "final_equity_usd": final_equity,
        "max_drawdown_pct": max_drawdown_pct,
        "expectancy_r": expectancy_r,
        "total_fees_usd": total_fees,
        "total_slippage_usd": total_slippage,
    }


def replay_historical_backtest(
    candles_by_coin: Dict[str, List[CandleDTO]],
    meta_by_coin: Dict[str, HyperliquidAssetContextDTO],
    funding_by_coin: Dict[str, List[Tuple[int, float]]],
    days: int = 30,
    initial_equity_usd: Decimal = Decimal("100.00"),
    max_hold_hours: int = 18,
    routine_cooldown_minutes: int = 240,
    extreme_cooldown_minutes: int = 240,
    max_concurrent_positions: int = 3,
    trade_coins: Optional[Sequence[str]] = None,
    gate1_kwargs: Optional[Dict[str, Any]] = None,
    sl_atr_multiplier: Optional[Decimal] = None,
    tp_sl_ratio: Decimal = Decimal("2.0"),
    tp_sl_ratio_mean_rev: Decimal = Decimal("1.6"),
    trailing_be_multiplier: Optional[Decimal] = None,
    trailing_be_multiplier_mean_rev: Optional[Decimal] = None,
    warmup_bars: int = WARMUP_BARS,
) -> Tuple[List[ClosedSimTrade], Dict[str, Any]]:
    """
    Pure deterministic replay engine operating directly on BOLT v2.0 production
    `Gate1QuantFilter` and `Gate3RiskEngine` with zero lookahead bias.
    """
    eff_sl_mult = (
        sl_atr_multiplier
        if sl_atr_multiplier is not None
        else Gate3RiskEngine.ATR_STOP_MULTIPLIER
    )
    eff_be_mult = (
        trailing_be_multiplier
        if trailing_be_multiplier is not None
        else Gate3RiskEngine.TRAILING_BE_MULTIPLIER
    )
    eff_be_mult_mr = (
        trailing_be_multiplier_mean_rev
        if trailing_be_multiplier_mean_rev is not None
        else Gate3RiskEngine.TRAILING_BE_MULTIPLIER_MEAN_REV
    )
    gate1 = Gate1QuantFilter(**(gate1_kwargs or {}))
    gate3 = Gate3RiskEngine(
        starting_daily_equity_usd=initial_equity_usd,
        hl_min_order_usd=Decimal("10.00"),
        max_concurrent_open_positions=max_concurrent_positions,
        hl_sl_atr_multiplier=eff_sl_mult,
        tp_sl_ratio=tp_sl_ratio,
        tp_sl_ratio_mean_rev=tp_sl_ratio_mean_rev,
        trailing_be_multiplier=eff_be_mult,
        trailing_be_multiplier_mean_rev=eff_be_mult_mr,
    )

    # Index candles by timestamp_open_ms per coin for O(1) chronological replay
    active_coins = [
        c
        for c in (trade_coins if trade_coins is not None else list(candles_by_coin.keys()))
        if candles_by_coin.get(c)
    ]
    idx_by_coin: Dict[str, Dict[int, int]] = {
        coin: {c.timestamp_open_ms: i for i, c in enumerate(series)}
        for coin, series in candles_by_coin.items()
    }
    funding_times_by_coin: Dict[str, List[int]] = {
        coin: [x[0] for x in funding_by_coin.get(coin, [])]
        for coin in active_coins
    }

    all_ts = sorted(
        {c.timestamp_open_ms for series in candles_by_coin.values() for c in series}
    )
    if len(all_ts) <= warmup_bars:
        empty_metrics = compute_summary_metrics(
            [], initial_equity_usd, initial_equity_usd, 0.0, days
        )
        return [], empty_metrics

    btc_series = candles_by_coin.get("BTC", [])
    btc_idx_map = idx_by_coin.get("BTC", {})

    equity = initial_equity_usd
    available_margin = initial_equity_usd
    peak_equity = initial_equity_usd
    max_drawdown_pct = 0.0

    open_positions: Dict[str, OpenSimPosition] = {}
    closed_trades: List[ClosedSimTrade] = []
    last_signal_ms_by_coin: Dict[str, int] = {}
    cb_until_ms: int = 0
    recent_loss_streak_ms: int = 0
    daily_anchor_date: str = ""
    daily_anchor_equity: Decimal = initial_equity_usd
    roundtrip_fee_rate = TAKER_FEE_RATE * Decimal("2")

    def _close_position(
        pos: OpenSimPosition,
        exit_px: Decimal,
        close_ms: int,
        reason: str,
        apply_exit_slippage: bool,
    ) -> ClosedSimTrade:
        nonlocal equity, available_margin, peak_equity, max_drawdown_pct, cb_until_ms, recent_loss_streak_ms
        if apply_exit_slippage:
            adj_exit = (
                exit_px * (Decimal("1") - SLIPPAGE_RATE)
                if pos.direction == SignalDirection.LONG
                else exit_px * (Decimal("1") + SLIPPAGE_RATE)
            )
            exit_slip_usd = abs(exit_px - adj_exit) * pos.units
        else:
            adj_exit = exit_px
            exit_slip_usd = Decimal("0")

        entry_slip_usd = pos.notional_usd * SLIPPAGE_RATE
        exit_fee_usd = (adj_exit * pos.units * TAKER_FEE_RATE).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        )
        total_fees = pos.entry_fee_usd + exit_fee_usd
        total_slip = (entry_slip_usd + exit_slip_usd).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        )

        if pos.direction == SignalDirection.LONG:
            gross_pnl = (adj_exit - pos.entry_price) * pos.units
        else:
            gross_pnl = (pos.entry_price - adj_exit) * pos.units

        net_pnl = (gross_pnl - total_fees).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        )
        # Deduct exit fee & gross PnL (entry fee was already deducted on open)
        equity = (equity + gross_pnl - exit_fee_usd).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        )
        available_margin = (
            available_margin + pos.margin_locked_usd + gross_pnl - exit_fee_usd
        ).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)

        if equity > peak_equity:
            peak_equity = equity
        if peak_equity > Decimal("0"):
            dd_pct = float(((peak_equity - equity) / peak_equity) * Decimal("100"))
            if dd_pct > max_drawdown_pct:
                max_drawdown_pct = dd_pct

        r_dist_usd = abs(pos.entry_price - pos.initial_stop_price) * pos.units
        r_mult = float(net_pnl / r_dist_usd) if r_dist_usd > Decimal("0") else 0.0
        hold_h = max(0.0, (close_ms - pos.opened_ms) / 3_600_000.0)

        rec = ClosedSimTrade(
            coin=pos.coin,
            strategy=pos.strategy.value,
            direction=pos.direction.value,
            opened_utc=datetime.fromtimestamp(pos.opened_ms / 1000.0, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M"
            ),
            closed_utc=datetime.fromtimestamp(close_ms / 1000.0, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M"
            ),
            hold_hours=round(hold_h, 2),
            entry_price=pos.entry_price,
            exit_price=adj_exit.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
            units=pos.units,
            notional_usd=pos.notional_usd,
            gross_pnl_usd=gross_pnl.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
            fees_usd=total_fees,
            slippage_usd=total_slip,
            net_pnl_usd=net_pnl,
            r_multiple=round(r_mult, 4),
            close_reason=reason,
            quant_score=float(pos.quant_score),
            rvol_ratio=pos.rvol_ratio,
        )
        closed_trades.append(rec)

        # Evaluate 24h Circuit Breaker (Rule 1: 3 genuine losses; Rule 2: <= -5% 24h DD)
        scratch_lim = -(Decimal("0.002") * daily_anchor_equity)
        since_24h_ms = close_ms - ONE_DAY_MS
        recent_after_mark = [
            t
            for t in reversed(closed_trades)
            if datetime.strptime(t.closed_utc, "%Y-%m-%d %H:%M")
            .replace(tzinfo=timezone.utc)
            .timestamp()
            * 1000
            > max(since_24h_ms, recent_loss_streak_ms)
        ]
        loss_streak = 0
        for rt in recent_after_mark[:3]:
            if rt.net_pnl_usd < scratch_lim:
                loss_streak += 1
            else:
                break
        if loss_streak >= 3:
            cb_until_ms = close_ms + ONE_DAY_MS
            recent_loss_streak_ms = close_ms

        rolling_24h_pnl = sum(
            (
                t.net_pnl_usd
                for t in closed_trades
                if datetime.strptime(t.closed_utc, "%Y-%m-%d %H:%M")
                .replace(tzinfo=timezone.utc)
                .timestamp()
                * 1000
                >= since_24h_ms
            ),
            Decimal("0"),
        )
        if daily_anchor_equity > Decimal("0") and float(rolling_24h_pnl / daily_anchor_equity) <= -0.05:
            cb_until_ms = close_ms + ONE_DAY_MS

        return rec

    for ts_ms in all_ts[warmup_bars:]:
        bar_dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        day_key = bar_dt.strftime("%Y-%m-%d")
        if day_key != daily_anchor_date:
            daily_anchor_date = day_key
            daily_anchor_equity = equity

        # 1. Monitor & reconcile open positions on bar `ts_ms` (conservative intrabar ordering: SL before TP)
        for coin in list(open_positions.keys()):
            pos = open_positions[coin]
            bar_idx = idx_by_coin[coin].get(ts_ms)
            if bar_idx is None:
                continue
            bar = candles_by_coin[coin][bar_idx]
            close_ts = bar.timestamp_close_ms if bar.timestamp_close_ms > 0 else (ts_ms + FIFTEEN_MIN_MS)

            if pos.direction == SignalDirection.LONG:
                sl_hit = bar.low <= pos.stop_price
                tp_hit = bar.high >= pos.take_profit_price
            else:
                sl_hit = bar.high >= pos.stop_price
                tp_hit = bar.low <= pos.take_profit_price

            if sl_hit:
                reason = "BE_STOP_HIT" if pos.trailing_be_activated else "STOP_LOSS_HIT"
                _close_position(pos, pos.stop_price, close_ts, reason, apply_exit_slippage=True)
                del open_positions[coin]
                continue

            if tp_hit:
                _close_position(
                    pos, pos.take_profit_price, close_ts, "TAKE_PROFIT_HIT", apply_exit_slippage=False
                )
                del open_positions[coin]
                continue

            # 18h Stagnation Time-Stop
            held_hours = (close_ts - pos.opened_ms) / 3_600_000.0
            r_dist = abs(pos.entry_price - pos.initial_stop_price)
            if held_hours >= float(max_hold_hours) and r_dist > Decimal("0"):
                signed_move = (
                    (bar.close - pos.entry_price)
                    if pos.direction == SignalDirection.LONG
                    else (pos.entry_price - bar.close)
                )
                pnl_r = float(signed_move / r_dist)
                if -0.30 <= pnl_r <= 0.40:
                    _close_position(
                        pos, bar.close, close_ts, "TIME_STOP_STAGNANT", apply_exit_slippage=True
                    )
                    del open_positions[coin]
                    continue

            # Trailing Breakeven Stop (checked on bar favorable excursion before close)
            if not pos.trailing_be_activated:
                fav_px = bar.high if pos.direction == SignalDirection.LONG else bar.low
                new_sl = Gate3RiskEngine.compute_trailing_stop_breakeven(
                    entry_price=pos.entry_price,
                    current_price=fav_px,
                    current_stop_loss=pos.stop_price,
                    atr_14=pos.initial_atr_14,
                    direction=pos.direction,
                    fee_rate=roundtrip_fee_rate,
                    sz_decimals=pos.sz_decimals,
                    trailing_be_multiplier=pos.trailing_be_mult,
                    slippage_buffer=Gate3RiskEngine.TRAILING_BE_SLIPPAGE_BUFFER,
                    atr_stop_multiplier=pos.sl_atr_mult,
                )
                if new_sl is not None:
                    pos.stop_price = new_sl
                    pos.trailing_be_activated = True

        # 2. Scan Gate 1 Engine A & Engine B for new setups
        if ts_ms < cb_until_ms or len(open_positions) >= max_concurrent_positions:
            continue
        if available_margin < Decimal("10.00"):
            continue

        btc_bar_idx = btc_idx_map.get(ts_ms)
        if btc_bar_idx is not None and btc_bar_idx >= 5:
            btc_1h_ret = calculate_1h_return_pct(btc_series[btc_bar_idx - 5 : btc_bar_idx + 1])
        else:
            btc_1h_ret = 0.0

        candidates_this_bar: List[Any] = []
        for coin in active_coins:
            if coin in open_positions:
                continue
            bar_idx = idx_by_coin[coin].get(ts_ms)
            if bar_idx is None or bar_idx < warmup_bars:
                continue

            series = candles_by_coin[coin]
            window_htf = series[bar_idx - warmup_bars + 1 : bar_idx + 1]
            window_24h = window_htf[-DAY_BARS_15M:]
            cur_bar = window_htf[-1]
            close_ts = (
                cur_bar.timestamp_close_ms
                if cur_bar.timestamp_close_ms > 0
                else (ts_ms + FIFTEEN_MIN_MS)
            )
            last_sig_ms = last_signal_ms_by_coin.get(coin)
            if last_sig_ms is not None:
                age_min = (close_ts - last_sig_ms) / 60_000.0
                if age_min < extreme_cooldown_minutes:
                    continue

            day_vol_usd = sum((c.close * c.volume for c in window_24h), Decimal("0"))
            meta = meta_by_coin.get(coin)
            sz_dec = meta.sz_decimals if meta is not None else 2
            max_lev = meta.max_leverage if meta is not None else 20
            fallback_funding = meta.funding_hourly if meta is not None else 0.0

            f_series = funding_by_coin.get(coin, [])
            if f_series:
                f_idx = bisect.bisect_right(funding_times_by_coin[coin], close_ts) - 1
                funding_now = f_series[max(0, f_idx)][1]
            else:
                funding_now = fallback_funding

            asset_ctx = HyperliquidAssetContextDTO(
                coin=coin,
                asset_index=meta.asset_index if meta is not None else 0,
                sz_decimals=sz_dec,
                max_leverage=max_lev,
                day_ntl_vlm=day_vol_usd,
                funding_hourly=funding_now,
                open_interest=meta.open_interest if meta is not None else 1_000_000.0,
                mark_px=cur_bar.close,
                mid_px=cur_bar.close,
                oracle_px=cur_bar.close,
                prev_day_px=window_24h[0].close,
            )
            oi_proxy = estimate_historical_oi_delta_proxy(window_htf)
            anom = gate1.evaluate_hyperliquid_asset(
                asset=asset_ctx,
                candles_15m=window_htf,
                oi_delta_1h_pct=oi_proxy,
                btc_1h_return_pct=btc_1h_ret,
                now_utc=datetime.fromtimestamp(close_ts / 1000.0, tz=timezone.utc),
                now_ms=close_ts,
            )
            if anom is None:
                continue

            if last_sig_ms is not None:
                age_min = (close_ts - last_sig_ms) / 60_000.0
                is_extreme = anom.rvol_ratio >= 3.2 and abs(anom.oi_delta_1h_pct or 0.0) >= 0.05
                if age_min < routine_cooldown_minutes and not is_extreme:
                    continue

            candidates_this_bar.append((anom, close_ts))

        if not candidates_this_bar:
            continue

        candidates_this_bar.sort(
            key=lambda item: float(item[0].quant_composite_score),
            reverse=True,
        )

        for anom, close_ts in candidates_this_bar:
            if len(open_positions) >= max_concurrent_positions:
                break
            if available_margin < Decimal("10.00"):
                break

            # Deterministic Gate 2 conviction tier mapping from quant composite score
            q_score = float(anom.quant_composite_score)
            if q_score >= 82.0:
                p_win = 0.62
                tier, mult = "TIER_3_HIGH", Decimal("1.25")
            elif q_score >= 70.0:
                p_win = 0.56
                tier, mult = "TIER_2_FULL", Decimal("1.00")
            else:
                p_win = 0.50
                tier, mult = "TIER_1_HALF", Decimal("0.50")

            verif = AIVerificationResultDTO(
                anomaly_id=anom.anomaly_id,
                primary_catalyst_summary=f"[BACKTEST] {anom.strategy_type.value} score={q_score:.1f}",
                source_timestamps_verified=True,
                bull_thesis_score=min(95, int(round(q_score))),
                red_team_flaws_detected=[],
                red_team_veto=False,
                red_team_penalty=4,
                estimated_win_probability=p_win,
                final_confidence_score=max(55, min(91, int(round(q_score)) - 4)),
                ev_r=0.50,
                conviction_tier=tier,
                risk_multiplier=mult,
            )

            order = gate3.size_hyperliquid_order(
                anomaly=anom,
                verification=verif,
                account_equity_usd=equity,
                available_margin_usd=available_margin,
            )
            if order is None:
                continue

            # Apply entry slippage (4 bps adverse) and entry taker fee (3.5 bps)
            fill_px = (
                order.entry_price_limit * (Decimal("1") + SLIPPAGE_RATE)
                if order.direction == SignalDirection.LONG
                else order.entry_price_limit * (Decimal("1") - SLIPPAGE_RATE)
            )
            notional = (fill_px * order.position_size_units).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            margin_lock = (notional / Gate3RiskEngine.MAX_LEVERAGE_MULTIPLIER).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            )
            entry_fee = (notional * TAKER_FEE_RATE).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            )
            if available_margin < (margin_lock + entry_fee):
                continue

            equity = (equity - entry_fee).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            available_margin = (available_margin - margin_lock - entry_fee).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            )
            last_signal_ms_by_coin[anom.symbol_or_market_id] = close_ts

            open_positions[anom.symbol_or_market_id] = OpenSimPosition(
                coin=anom.symbol_or_market_id,
                strategy=anom.strategy_type,
                direction=order.direction,
                opened_ms=close_ts,
                entry_price=fill_px,
                initial_stop_price=order.stop_loss_price,
                stop_price=order.stop_loss_price,
                take_profit_price=order.take_profit_price,
                units=order.position_size_units,
                notional_usd=notional,
                margin_locked_usd=margin_lock,
                entry_fee_usd=entry_fee,
                initial_atr_14=anom.atr_14 or Decimal("0"),
                sz_decimals=order.sz_decimals if order.sz_decimals is not None else 2,
                sl_atr_mult=eff_sl_mult,
                trailing_be_mult=order.trailing_be_multiplier or eff_be_mult,
                quant_score=anom.quant_composite_score,
                rvol_ratio=anom.rvol_ratio,
                vwap_zscore=anom.vwap_zscore,
            )

    # Mark-to-market close any surviving positions at final bar
    final_ts = all_ts[-1] + FIFTEEN_MIN_MS
    for coin in list(open_positions.keys()):
        pos = open_positions[coin]
        last_bar = candles_by_coin[coin][-1]
        _close_position(pos, last_bar.close, final_ts, "END_OF_BACKTEST_MARK", apply_exit_slippage=True)
        del open_positions[coin]

    metrics = compute_summary_metrics(
        closed_trades, initial_equity_usd, equity, max_drawdown_pct, days
    )
    return closed_trades, metrics


def print_ascii_report(
    trades: Sequence[ClosedSimTrade],
    metrics: Dict[str, Any],
    coins: Sequence[str],
    days: int,
    initial_equity: Decimal,
) -> None:
    sep = "=" * 78
    sub = "-" * 78
    print(sep)
    print(f"BOLT v2.0 HYPERLIQUID HISTORICAL BACKTEST REPORT ({days} Days | ${initial_equity:.2f} Equity)")
    print(f"Coins: {', '.join(coins)}")
    print("Note: Uses real Hyperliquid 15m candleSnapshot + hourly fundingHistory; historical")
    print("      15m OI snapshots are approximated via zero-lookahead volume-momentum proxy.")
    print(sep)
    print(f"  Total Trades      : {metrics['total_trades']} ({metrics['trades_per_day']:.2f} / day)")
    print(f"  Wins / Losses     : {metrics['wins']} / {metrics['losses']} (Win Rate: {metrics['win_rate_pct']:.2f}%)")
    print(f"  Profit Factor     : {metrics['profit_factor']:.2f}")
    print(f"  Net PnL           : ${metrics['net_pnl_usd']:+.2f} ({metrics['net_pnl_pct']:+.2f}%)")
    print(f"  Final Equity      : ${metrics['final_equity_usd']:.2f}")
    print(f"  Max Drawdown      : {metrics['max_drawdown_pct']:.2f}%")
    print(f"  Expectancy (R)    : {metrics['expectancy_r']:+.3f}R")
    print(
        f"  Fees & Slippage   : Fees=${metrics['total_fees_usd']:.2f} | EstSlip=${metrics['total_slippage_usd']:.2f}"
    )
    print(sub)
    print(f"{'STRATEGY ENGINE':<26} {'TRADES':>7} {'WIN%':>8} {'PF':>7} {'NET_PNL':>11} {'EXP(R)':>9}")
    print(sub)
    for strat_name in (
        StrategyType.MOMENTUM_BREAKOUT.value,
        StrategyType.MEAN_REVERSION_SQUEEZE.value,
    ):
        s_trades = [t for t in trades if t.strategy == strat_name]
        s_count = len(s_trades)
        s_wins = [t for t in s_trades if t.net_pnl_usd > Decimal("0")]
        s_losses = [t for t in s_trades if t.net_pnl_usd < Decimal("0")]
        s_gp = sum((t.net_pnl_usd for t in s_wins), Decimal("0"))
        s_gl = abs(sum((t.net_pnl_usd for t in s_losses), Decimal("0")))
        s_pf = float(s_gp / s_gl) if s_gl > 0 else (99.99 if s_gp > 0 else 0.0)
        s_wr = (len(s_wins) / s_count * 100.0) if s_count > 0 else 0.0
        s_net = sum((t.net_pnl_usd for t in s_trades), Decimal("0"))
        s_exp = (sum(t.r_multiple for t in s_trades) / s_count) if s_count > 0 else 0.0
        print(
            f"{strat_name:<26} {s_count:>7d} {s_wr:>7.1f}% {s_pf:>7.2f} ${s_net:>+9.2f} {s_exp:>+8.3f}R"
        )
    print(sub)
    print(f"{'DIRECTION':<26} {'TRADES':>7} {'WIN%':>8} {'PF':>7} {'NET_PNL':>11} {'EXP(R)':>9}")
    print(sub)
    for dir_name in (SignalDirection.LONG.value, SignalDirection.SHORT.value):
        d_trades = [t for t in trades if t.direction == dir_name]
        d_count = len(d_trades)
        d_wins = [t for t in d_trades if t.net_pnl_usd > Decimal("0")]
        d_losses = [t for t in d_trades if t.net_pnl_usd < Decimal("0")]
        d_gp = sum((t.net_pnl_usd for t in d_wins), Decimal("0"))
        d_gl = abs(sum((t.net_pnl_usd for t in d_losses), Decimal("0")))
        d_pf = float(d_gp / d_gl) if d_gl > 0 else (99.99 if d_gp > 0 else 0.0)
        d_wr = (len(d_wins) / d_count * 100.0) if d_count > 0 else 0.0
        d_net = sum((t.net_pnl_usd for t in d_trades), Decimal("0"))
        d_exp = (sum(t.r_multiple for t in d_trades) / d_count) if d_count > 0 else 0.0
        print(
            f"{dir_name:<26} {d_count:>7d} {d_wr:>7.1f}% {d_pf:>7.2f} ${d_net:>+9.2f} {d_exp:>+8.3f}R"
        )
    print(sub)
    coin_parts: List[str] = []
    for coin in coins:
        c_trades = [t for t in trades if t.coin == coin]
        if c_trades:
            c_net = sum((t.net_pnl_usd for t in c_trades), Decimal("0"))
            coin_parts.append(f"{coin}:{len(c_trades)}(${c_net:+.2f})")
    print(f"  Per-Coin PnL      : {', '.join(coin_parts) if coin_parts else 'NONE'}")
    reason_counts: Dict[str, int] = {}
    for t in trades:
        reason_counts[t.close_reason] = reason_counts.get(t.close_reason, 0) + 1
    reasons_str = ", ".join(f"{k}={v}" for k, v in sorted(reason_counts.items())) or "NONE"
    print(f"  Close Reasons     : {reasons_str}")
    print(sep)


def run_sensitivity_diagnostics(
    candles_by_coin: Dict[str, List[CandleDTO]],
    meta_by_coin: Dict[str, HyperliquidAssetContextDTO],
    funding_by_coin: Dict[str, List[Tuple[int, float]]],
    coins: Sequence[str],
    days: int,
    initial_equity: Decimal,
    max_hold_hours: int,
    cooldown_minutes: int,
) -> None:
    """
    Universal parameter sensitivity diagnostic sweep across all coins in memory
    (no per-coin tuning; strictly universal strategy/bracket rules).
    """
    scenarios: List[Tuple[str, Dict[str, Any]]] = [
        ("CALIBRATED_PROD (SL=2.4 BE=1.80/1.25)", {}),
        ("ENGINE_A_ONLY (SL=2.4 BE=1.80)", {"gate1_kwargs": {"hl_enable_engine_b": False}}),
        ("ENGINE_B_ONLY (SL=2.4 BE=1.25)", {"gate1_kwargs": {"hl_enable_engine_a": False}}),
        ("SOFTER_SCORE (score>=74 RVOL>=2.0)", {"gate1_kwargs": {"hl_min_momentum_score": Decimal("74"), "hl_min_rvol": 2.0}}),
        ("EARLIER_BE (SL=2.4 BE=1.45/1.00)", {"trailing_be_multiplier": Decimal("1.45"), "trailing_be_multiplier_mean_rev": Decimal("1.00")}),
        ("WIDER_SL (SL=2.6 BE=1.80/1.25)", {"sl_atr_multiplier": Decimal("2.6")}),
        ("HIGHER_RR (SL=2.4 BE=1.80 TP=2.3/1.6)", {"tp_sl_ratio": Decimal("2.3")}),
        ("COOLDOWN_6H (360m per-symbol)", {"routine_cooldown_minutes": 360, "extreme_cooldown_minutes": 360}),
    ]
    print("\n" + "=" * 96)
    print("UNIVERSAL PARAMETER SENSITIVITY DIAGNOSTIC (ALL 10 COINS, ZERO PER-COIN TUNING)")
    print("-" * 96)
    print(f"{'SCENARIO':<40} {'TRD':>4} {'A/B':>7} {'WIN%':>6} {'PF':>5} {'NET$':>8} {'DD%':>6} {'EXP(R)':>8}")
    print("-" * 96)
    for label, overrides in scenarios:
        tr, m = replay_historical_backtest(
            candles_by_coin=candles_by_coin,
            meta_by_coin=meta_by_coin,
            funding_by_coin=funding_by_coin,
            days=days,
            initial_equity_usd=initial_equity,
            max_hold_hours=max_hold_hours,
            routine_cooldown_minutes=cooldown_minutes,
            extreme_cooldown_minutes=cooldown_minutes,
            trade_coins=coins,
            **overrides,
        )
        cnt_a = sum(1 for t in tr if t.strategy == StrategyType.MOMENTUM_BREAKOUT.value)
        cnt_b = sum(1 for t in tr if t.strategy == StrategyType.MEAN_REVERSION_SQUEEZE.value)
        print(
            f"{label:<40} {m['total_trades']:>4d} {f'{cnt_a}/{cnt_b}':>7} "
            f"{m['win_rate_pct']:>5.1f}% {m['profit_factor']:>5.2f} "
            f"${m['net_pnl_usd']:>+7.2f} {m['max_drawdown_pct']:>5.1f}% {m['expectancy_r']:>+7.3f}R"
        )
    print("=" * 96)


def export_trades_csv(trades: Sequence[ClosedSimTrade], csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "coin",
        "strategy",
        "direction",
        "opened_utc",
        "closed_utc",
        "hold_hours",
        "entry_price",
        "exit_price",
        "units",
        "notional_usd",
        "gross_pnl_usd",
        "fees_usd",
        "slippage_usd",
        "net_pnl_usd",
        "r_multiple",
        "close_reason",
        "quant_score",
        "rvol_ratio",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for t in trades:
            writer.writerow(
                {
                    "coin": t.coin,
                    "strategy": t.strategy,
                    "direction": t.direction,
                    "opened_utc": t.opened_utc,
                    "closed_utc": t.closed_utc,
                    "hold_hours": t.hold_hours,
                    "entry_price": str(t.entry_price),
                    "exit_price": str(t.exit_price),
                    "units": str(t.units),
                    "notional_usd": str(t.notional_usd),
                    "gross_pnl_usd": str(t.gross_pnl_usd),
                    "fees_usd": str(t.fees_usd),
                    "slippage_usd": str(t.slippage_usd),
                    "net_pnl_usd": str(t.net_pnl_usd),
                    "r_multiple": t.r_multiple,
                    "close_reason": t.close_reason,
                    "quant_score": t.quant_score,
                    "rvol_ratio": t.rvol_ratio,
                }
            )


async def run_live_backtest(args: argparse.Namespace) -> int:
    coins = [c.strip() for c in args.coins.split(",") if c.strip()]
    fetch_coins = list(dict.fromkeys(["BTC"] + coins))
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    now_ms = int(time.time() * 1000)
    # Include 3 extra warmup days (~288 15m bars > WARMUP_BARS=220) for converged EMA-200
    start_ms = now_ms - (args.days + 3) * ONE_DAY_MS

    semaphore = asyncio.Semaphore(3)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(20.0, connect=8.0),
        headers={"Content-Type": "application/json"},
    ) as http_client:
        hl_client = HyperliquidClient(settings=settings, http_client=http_client)
        all_ctxs = await hl_client.fetch_meta_and_asset_ctxs()
        meta_by_coin = {ctx.coin: ctx for ctx in all_ctxs}

        candles_by_coin: Dict[str, List[CandleDTO]] = {}
        funding_by_coin: Dict[str, List[Tuple[int, float]]] = {}

        async def _load_coin(coin: str) -> None:
            candles = await fetch_coin_candles_chunked(
                hl_client=hl_client,
                coin=coin,
                start_ms=start_ms,
                end_ms=now_ms,
                semaphore=semaphore,
            )
            funding = await fetch_funding_history(
                http_client=http_client,
                info_url=settings.hyperliquid_info_url,
                coin=coin,
                start_ms=start_ms,
                end_ms=now_ms,
                semaphore=semaphore,
            )
            candles_by_coin[coin] = candles
            funding_by_coin[coin] = funding

        await asyncio.gather(*[_load_coin(c) for c in fetch_coins])

    trades, metrics = replay_historical_backtest(
        candles_by_coin=candles_by_coin,
        meta_by_coin=meta_by_coin,
        funding_by_coin=funding_by_coin,
        days=args.days,
        initial_equity_usd=Decimal(str(args.equity)),
        max_hold_hours=args.max_hold_hours,
        routine_cooldown_minutes=args.cooldown_minutes,
        extreme_cooldown_minutes=args.cooldown_minutes,
        trade_coins=coins,
        sl_atr_multiplier=settings.hl_sl_atr_multiplier,
        trailing_be_multiplier=settings.trailing_be_multiplier,
        trailing_be_multiplier_mean_rev=settings.trailing_be_multiplier_mean_rev,
    )

    print_ascii_report(
        trades=trades,
        metrics=metrics,
        coins=coins,
        days=args.days,
        initial_equity=Decimal(str(args.equity)),
    )

    if args.sensitivity:
        run_sensitivity_diagnostics(
            candles_by_coin=candles_by_coin,
            meta_by_coin=meta_by_coin,
            funding_by_coin=funding_by_coin,
            coins=coins,
            days=args.days,
            initial_equity=Decimal(str(args.equity)),
            max_hold_hours=args.max_hold_hours,
            cooldown_minutes=args.cooldown_minutes,
        )

    if args.csv:
        out_path = Path(args.csv)
        if not out_path.is_absolute():
            out_path = ROOT_DIR / out_path
        export_trades_csv(trades, out_path)
        print(f"[INFO] Exported {len(trades)} backtest trades to {out_path}")

    return 0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="BOLT v2.0 30-Day Historical Hyperliquid Backtester ($0 cost)"
    )
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Number of trailing days of 15m candles to replay (default: 30)",
    )
    parser.add_argument(
        "--coins",
        type=str,
        default=DEFAULT_COINS,
        help=f"Comma-separated Hyperliquid coin tickers (default: {DEFAULT_COINS})",
    )
    parser.add_argument(
        "--equity",
        type=float,
        default=100.0,
        help="Starting paper equity in USD (default: 100.00)",
    )
    parser.add_argument(
        "--max-hold-hours",
        type=int,
        default=18,
        help="Hyperliquid stagnation time-stop hours (default: 18)",
    )
    parser.add_argument(
        "--cooldown-minutes",
        type=int,
        default=240,
        help="Minimum per-symbol signal cooldown in minutes (default: 240 = 4h)",
    )
    parser.add_argument(
        "--sensitivity",
        action="store_true",
        help="Run universal parameter sensitivity diagnostic grid on fetched data",
    )
    parser.add_argument(
        "--csv",
        type=str,
        default="",
        help="Optional CSV export path (e.g. reports/backtest_v2_results.csv)",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    return asyncio.run(run_live_backtest(args))


if __name__ == "__main__":
    raise SystemExit(main())
