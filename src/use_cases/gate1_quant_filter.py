import asyncio
import logging
import math
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple
import numpy as np

from src.domain.dtos import (
    BtcMacroRegimeDTO,
    CandleDTO,
    HyperliquidAssetContextDTO,
    MarketAnomalyDTO,
    PolymarketCandidateDTO,
    PolymarketSnapshotDTO,
)
from src.domain.enums import BtcRegimeState, SignalDirection, StrategyType, VenueType
from src.domain.interfaces import (
    HyperliquidVenueAdapter,
    PolymarketSnapshotRepositoryProtocol,
    PolymarketVenueAdapter,
    TelemetryEventBusProtocol,
)
from src.domain.precision import hyperliquid_size_quantum

logger = logging.getLogger(__name__)

_FIFTEEN_MIN_MS: int = 900_000
_MIN_FORMING_ELAPSED_MS: int = 180_000
_ONE_DAY_MS: int = 86_400_000
_HTF_LOOKBACK_MS: int = 100 * 3_600_000  # 100h = 400 closed 15m bars (100 1H + 25 4H bars for full 4H EMA20+slope)

_PM_SPORTS_NOISE_RE = re.compile(
    r"(?i)(?:"
    r"\bvs\."
    r"|\bcounter[- ]?strike\b"
    r"|\bcs2\b"
    r"|\bcsgo\b"
    r"|\bdota\b"
    r"|\bleague\s+of\s+legends\b"
    r"|\bvalorant\b"
    r"|\boverwatch\b"
    r"|\brocket\s+league\b"
    r"|\be-?sports?\b"
    r"|\bbo3\b"
    r"|\bbo5\b"
    r"|\bnba\b"
    r"|\bnfl\b"
    r"|\bnhl\b"
    r"|\bmlb\b"
    r"|\bncaa\b"
    r"|\bfifa\b"
    r"|\bworld\s+cup\b"
    r"|\bsuper\s+bowl\b"
    r"|\bpremier\s+league\b"
    r"|\bla\s+liga\b"
    r"|\bchampions\s+league\b"
    r"|\bserie\s+a\b"
    r"|\bbundesliga\b"
    r"|\bufc\b"
    r"|\bmma\b"
    r"|\bboxing\b"
    r"|\btennis\b"
    r"|\bgolf\b"
    r"|\bformula\s+1\b"
    r"|\bf1\b"
    r"|\bnascar\b"
    r"|\btweets?\b"
    r"|\bmentions?\b"
    r"|\belon\s+musk\b"
    r"|\bpost\s+\d+\b"
    r"|\bfollowers\b"
    r"|\byoutube\b"
    r"|\btiktok\b"
    r"|\bviews\b"
    r"|\bsubscribers\b"
    r"|\bbox\s+office\b"
    r"|\brotten\s+tomatoes\b"
    r"|\boscars?\b"
    r"|\bgrammys?\b"
    r"|\bemmys?\b"
    r"|\bgolden\s+globes?\b"
    r"|\bmrbeast\b"
    r"|\btaylor\s+swift\b"
    r")"
)


def _to_finite_float_array(values: Sequence[float | Decimal] | np.ndarray) -> np.ndarray:
    arr = np.asarray([float(v) for v in values], dtype=np.float64)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return np.array([], dtype=np.float64)
    return arr


def calculate_rvol(
    volumes_15m: Sequence[float | Decimal] | np.ndarray,
    window: int = 20,
) -> float:
    """
    Vectorized Relative Volume (RVOL) calculation:
    RVOL = Volume_current_15m / SMA(Volume_15m, 20)
    Guards against NaN/Inf and zero baselines.
    """
    arr = _to_finite_float_array(volumes_15m)
    if arr.size == 0:
        return 0.0
    if arr.size == 1:
        return 1.0 if arr[0] > 0.0 else 0.0

    current_vol = float(arr[-1])
    if current_vol < 0.0:
        return 0.0
    if arr.size >= window + 1:
        baseline = arr[-(window + 1) : -1]
    else:
        baseline = arr[:-1]

    sma_20 = float(np.mean(baseline))
    if not math.isfinite(sma_20) or sma_20 <= 0.0:
        return 0.0
    rvol = current_vol / sma_20
    return rvol if math.isfinite(rvol) else 0.0


def calculate_rvol_and_trigger_candle(
    candles_15m: Sequence[CandleDTO],
    window: int = 20,
    now_ms: Optional[int] = None,
) -> tuple[float, int, Optional[CandleDTO]]:
    """
    Computes RVOL without downward bias from an unclosed forming 15m candle and identifies
    the active trigger 15m candle:
    - Separates closed candles (`timestamp_close_ms <= now_ms`) from any forming bar.
    - Returns `(rvol, closed_candle_count, trigger_candle)`.
    - If a forming bar has elapsed >= 180s and its time-normalized RVOL exceeds the last
      closed bar's RVOL, uses the forming bar as the trigger candle.
    """
    if not candles_15m:
        return 0.0, 0, None

    if now_ms is None:
        closed_candles = list(candles_15m)
        forming_candle: Optional[CandleDTO] = None
    else:
        closed_candles = [
            c
            for c in candles_15m
            if c.timestamp_close_ms <= 0 or c.timestamp_close_ms <= now_ms
        ]
        forming_candidates = [
            c for c in candles_15m if c.timestamp_close_ms > now_ms
        ]
        forming_candle = forming_candidates[-1] if forming_candidates else None

    if len(closed_candles) < window + 1:
        return 0.0, len(closed_candles), None

    rvol_closed = calculate_rvol([c.volume for c in closed_candles], window=window)
    best_rvol = rvol_closed
    trigger_candle: CandleDTO = closed_candles[-1]

    if forming_candle is not None and now_ms is not None:
        elapsed_ms = now_ms - forming_candle.timestamp_open_ms
        if _MIN_FORMING_ELAPSED_MS <= elapsed_ms < _FIFTEEN_MIN_MS:
            baseline_arr = _to_finite_float_array(
                [c.volume for c in closed_candles[-window:]]
            )
            forming_vol = float(forming_candle.volume)
            if (
                baseline_arr.size == window
                and math.isfinite(forming_vol)
                and forming_vol > 0.0
            ):
                sma_baseline = float(np.mean(baseline_arr))
                if math.isfinite(sma_baseline) and sma_baseline > 0.0:
                    normalized_vol = forming_vol * (_FIFTEEN_MIN_MS / float(elapsed_ms))
                    rvol_live = normalized_vol / sma_baseline
                    if math.isfinite(rvol_live) and rvol_live > best_rvol:
                        best_rvol = rvol_live
                        trigger_candle = forming_candle

    return best_rvol, len(closed_candles), trigger_candle


def calculate_rvol_from_candles(
    candles_15m: Sequence[CandleDTO],
    window: int = 20,
    now_ms: Optional[int] = None,
) -> tuple[float, int]:
    """
    Computes RVOL without downward bias from an unclosed forming 15m candle.
    Returns `(rvol, closed_candle_count)`.
    """
    best_rvol, closed_count, _ = calculate_rvol_and_trigger_candle(
        candles_15m=candles_15m,
        window=window,
        now_ms=now_ms,
    )
    return best_rvol, closed_count


def select_daily_utc_candles(candles_15m: Sequence[CandleDTO]) -> Sequence[CandleDTO]:
    """
    Selects candles belonging to the current UTC session (since 00:00 UTC of the latest bar).
    Falls back to the trailing 96 bars (rolling 24h) right after 00:00 UTC when < 4 bars exist.
    """
    if not candles_15m:
        return []
    latest_open_ms = candles_15m[-1].timestamp_open_ms
    if latest_open_ms > 0:
        utc_midnight_ms = (latest_open_ms // _ONE_DAY_MS) * _ONE_DAY_MS
        session_bars = [c for c in candles_15m if c.timestamp_open_ms >= utc_midnight_ms]
        if len(session_bars) >= 4:
            return session_bars
    return candles_15m[-96:] if len(candles_15m) >= 96 else candles_15m


def count_active_utc_closed_candles(
    candles_15m: Sequence[CandleDTO],
    now_ms: Optional[int] = None,
) -> int:
    """
    Counts closed 15m candles in the active UTC session (since 00:00 UTC of the latest closed bar).
    Used to detect early-UTC-session (`00:00-02:00 UTC`, < 8 bars) VWAP StdDev compression.
    """
    if not candles_15m:
        return 0
    if now_ms is not None:
        closed = [
            c
            for c in candles_15m
            if c.timestamp_close_ms <= 0 or c.timestamp_close_ms <= now_ms
        ]
    else:
        closed = list(candles_15m)
    if not closed:
        return 0
    latest_open_ms = closed[-1].timestamp_open_ms
    if latest_open_ms <= 0:
        return len(closed)
    utc_midnight_ms = (latest_open_ms // _ONE_DAY_MS) * _ONE_DAY_MS
    return sum(1 for c in closed if c.timestamp_open_ms >= utc_midnight_ms)


def calculate_daily_vwap_with_std(
    candles: Sequence[CandleDTO],
    atr_14: Optional[Decimal] = None,
    active_session_closed_bars: Optional[int] = None,
    min_session_bars: int = 8,
) -> tuple[Decimal, Decimal]:
    """
    Vectorized Daily VWAP and volume-weighted price standard deviation (`vwap_std`)
    over active UTC session 15m candles using NumPy and Typical Price = (H + L + C) / 3.
    When fewer than `min_session_bars` (8) closed 15m bars exist in the active UTC session
    (`00:00-02:00 UTC`), applies a volatility dispersion floor:
    `effective_vwap_std = max(vwap_std, 0.5 * float(atr_14))`.
    Guards against NaN/Inf and zero volume.
    """
    if not candles:
        return Decimal("0"), Decimal("0")

    highs = _to_finite_float_array([c.high for c in candles])
    lows = _to_finite_float_array([c.low for c in candles])
    closes = _to_finite_float_array([c.close for c in candles])
    volumes = _to_finite_float_array([c.volume for c in candles])

    if (
        highs.size == 0
        or lows.size == 0
        or closes.size == 0
        or volumes.size == 0
    ):
        return Decimal("0"), Decimal("0")

    total_vol = float(np.sum(volumes))
    if not math.isfinite(total_vol) or total_vol <= 0.0:
        last_close = candles[-1].close
        vwap_fallback = (
            last_close
            if last_close.is_finite() and last_close > Decimal("0")
            else Decimal("0")
        )
        return vwap_fallback, Decimal("0")

    typical_price = (highs + lows + closes) / 3.0
    vwap_val = float(np.sum(typical_price * volumes) / total_vol)
    if not math.isfinite(vwap_val) or vwap_val <= 0.0:
        return Decimal("0"), Decimal("0")

    variance = float(np.sum(volumes * np.square(typical_price - vwap_val)) / total_vol)
    std_val = math.sqrt(max(0.0, variance)) if math.isfinite(variance) else 0.0
    if not math.isfinite(std_val) or std_val < 0.0:
        std_val = 0.0

    session_bar_count = (
        active_session_closed_bars
        if active_session_closed_bars is not None
        else len(candles)
    )
    if session_bar_count < min_session_bars:
        atr_ref = (
            atr_14
            if (atr_14 is not None and atr_14.is_finite() and atr_14 > Decimal("0"))
            else calculate_atr_14(candles, period=14)
        )
        if atr_ref.is_finite() and atr_ref > Decimal("0"):
            std_val = max(std_val, 0.5 * float(atr_ref))

    return Decimal(f"{vwap_val:.8f}"), Decimal(f"{std_val:.8f}")


def calculate_daily_vwap(candles: Sequence[CandleDTO]) -> Decimal:
    """
    Vectorized Daily VWAP calculation over 15m candles using NumPy (no pandas overhead)
    and Typical Price = (H + L + C) / 3. Guards against NaN/Inf.
    """
    vwap_dec, _ = calculate_daily_vwap_with_std(candles)
    return vwap_dec


def calculate_raw_clv(candle: CandleDTO) -> Optional[float]:
    """
    Computes uninverted Raw Close Location Value (CLV) on a 15m candle (`high > low`):
    `(close - low) / (high - low)` in `[0.0, 1.0]`.
    - Near 1.0: bar closed near its high (bullish close).
    - Near 0.0: bar closed near its low (bearish close).
    """
    if not (
        candle.open.is_finite()
        and candle.high.is_finite()
        and candle.low.is_finite()
        and candle.close.is_finite()
    ):
        return None
    rng = candle.high - candle.low
    if rng <= Decimal("0"):
        return None
    raw = float((candle.close - candle.low) / rng)
    return max(0.0, min(1.0, raw)) if math.isfinite(raw) else None


def calculate_directional_clv(
    candle: CandleDTO,
    direction: SignalDirection,
) -> Optional[float]:
    """
    Computes Directional Close Location Value (CLV) on a 15m candle (`high > low`):
    - LONG:  (close - low) / (high - low)
    - SHORT: (high - close) / (high - low) = 1.0 - raw_clv
    Returns None if high <= low, non-finite OHLC, or unsupported direction.
    """
    raw = calculate_raw_clv(candle)
    if raw is None:
        return None
    if direction == SignalDirection.LONG:
        clv = raw
    elif direction == SignalDirection.SHORT:
        clv = 1.0 - raw
    else:
        return None
    return max(0.0, min(1.0, clv)) if math.isfinite(clv) else None


def passes_directional_clv_filter(
    candle: CandleDTO,
    direction: SignalDirection,
    min_clv: float = 0.60,
) -> tuple[bool, Optional[float]]:
    """
    Anti-Wick-Rejection Filter on trigger 15m candle (`high > low`):
    - LONG:  requires `close > open` AND `(close - low) / (high - low) >= min_clv`
    - SHORT: requires `open > close` AND `(high - close) / (high - low) >= min_clv`
    """
    clv = calculate_directional_clv(candle, direction)
    if clv is None:
        return False, None
    if direction == SignalDirection.LONG:
        return (candle.close > candle.open and clv >= min_clv), clv
    if direction == SignalDirection.SHORT:
        return (candle.open > candle.close and clv >= min_clv), clv
    return False, None


def calculate_spot_perp_basis_pct(
    mark_px: Decimal | float,
    oracle_px: Decimal | float,
) -> Optional[float]:
    """
    Computes spot-perp basis in percentage points:
    `((mark_px - oracle_px) / oracle_px) * 100.0` when `oracle_px > 0`.
    """
    try:
        mark_dec = mark_px if isinstance(mark_px, Decimal) else Decimal(str(mark_px))
        oracle_dec = oracle_px if isinstance(oracle_px, Decimal) else Decimal(str(oracle_px))
    except Exception:
        return None
    if not (mark_dec.is_finite() and oracle_dec.is_finite()) or oracle_dec <= Decimal("0"):
        return None
    basis = float(((mark_dec - oracle_dec) / oracle_dec) * Decimal("100"))
    return basis if math.isfinite(basis) else None


def calculate_vwap_distance_pct(
    current_price: Decimal | float,
    daily_vwap: Decimal | float,
) -> float:
    """
    Returns fractional distance from Daily VWAP:
    (Price - VWAP) / VWAP.
    Example: +0.04 means +4.0% above Daily VWAP; -0.02 means -2.0% below Daily VWAP.
    """
    vwap_f = float(daily_vwap)
    px_f = float(current_price)
    if not (math.isfinite(vwap_f) and math.isfinite(px_f)) or vwap_f <= 0.0 or px_f <= 0.0:
        return 0.0
    dist = (px_f - vwap_f) / vwap_f
    return dist if math.isfinite(dist) else 0.0


def calculate_atr_14(
    candles: Sequence[CandleDTO],
    period: int = 14,
) -> Decimal:
    """
    Vectorized 14-period Average True Range (ATR-14) using NumPy with NaN/Inf guards.
    TR_t = max(H_t - L_t, |H_t - C_{t-1}|, |L_t - C_{t-1}|)
    """
    if not candles:
        return Decimal("0")
    if len(candles) == 1:
        diff = candles[0].high - candles[0].low
        return diff if (diff.is_finite() and diff > Decimal("0")) else Decimal("0")

    highs = _to_finite_float_array([c.high for c in candles])
    lows = _to_finite_float_array([c.low for c in candles])
    closes = _to_finite_float_array([c.close for c in candles])
    if highs.size == 0 or lows.size == 0 or closes.size == 0:
        return Decimal("0")

    prev_closes = np.roll(closes, 1)
    prev_closes[0] = closes[0]

    tr1 = highs - lows
    tr2 = np.abs(highs - prev_closes)
    tr3 = np.abs(lows - prev_closes)
    true_range = np.maximum(tr1, np.maximum(tr2, tr3))

    window = min(period, len(true_range))
    atr_val = float(np.mean(true_range[-window:]))
    if not math.isfinite(atr_val) or atr_val <= 0.0:
        return Decimal("0")
    return Decimal(f"{atr_val:.8f}")


def calculate_ema_series(
    values: Sequence[float | Decimal] | np.ndarray,
    period: int,
) -> np.ndarray:
    """
    Pure NumPy Exponential Moving Average (EMA) series (`alpha = 2 / (period + 1)`):
    - When `len(values) >= period`, seeds `ema[period - 1]` with `SMA(period)` for
      standard textbook EMA convergence.
    - When `len(values) < period` (short fixtures / newly listed coins), seeds at
      `values[0]` and smooths progressively with `alpha = 2 / (period + 1)`.
    Returns an empty float64 array on empty/non-finite inputs or invalid period.
    """
    if period <= 0:
        return np.array([], dtype=np.float64)
    arr = _to_finite_float_array(values)
    n = arr.size
    if n == 0:
        return np.array([], dtype=np.float64)

    alpha = 2.0 / float(period + 1)
    ema = np.empty(n, dtype=np.float64)
    if n >= period:
        seed = float(np.mean(arr[:period]))
        ema[:period] = seed
        prev = seed
        for i in range(period, n):
            prev = alpha * float(arr[i]) + (1.0 - alpha) * prev
            ema[i] = prev
    else:
        prev = float(arr[0])
        ema[0] = prev
        for i in range(1, n):
            prev = alpha * float(arr[i]) + (1.0 - alpha) * prev
            ema[i] = prev
    return ema


def calculate_rsi_14(
    candles: Sequence[CandleDTO],
    period: int = 14,
) -> Optional[float]:
    """
    Pure NumPy Wilder's Relative Strength Index (RSI-14) on closed candle closes.
    Requires at least `period + 1` candles (`period` price changes). Returns a finite
    float in `[0.0, 100.0]`, or `None` when insufficient/non-finite data is provided.
    """
    if period <= 0 or len(candles) < period + 1:
        return None
    closes = _to_finite_float_array([c.close for c in candles])
    if closes.size < period + 1:
        return None

    deltas = np.diff(closes)
    gains = np.where(deltas > 0.0, deltas, 0.0)
    losses = np.where(deltas < 0.0, -deltas, 0.0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    for i in range(period, deltas.size):
        avg_gain = (avg_gain * float(period - 1) + float(gains[i])) / float(period)
        avg_loss = (avg_loss * float(period - 1) + float(losses[i])) / float(period)

    if not (math.isfinite(avg_gain) and math.isfinite(avg_loss)):
        return None
    if avg_gain == 0.0 and avg_loss == 0.0:
        return 50.0
    if avg_loss == 0.0:
        return 100.0
    if avg_gain == 0.0:
        return 0.0
    rs = avg_gain / avg_loss
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return max(0.0, min(100.0, rsi)) if math.isfinite(rsi) else None


def calculate_1h_return_pct(candles_15m: Sequence[CandleDTO]) -> float:
    """
    Computes 1-hour return fraction from 15-minute candles:
    (Close_now - Close_1h_ago) / Close_1h_ago.
    With 15m candles, 1 hour ago is 4 bars back (index -5 vs -1).
    """
    if len(candles_15m) < 2:
        return 0.0
    idx_1h_ago = -5 if len(candles_15m) >= 5 else 0
    close_prev = float(candles_15m[idx_1h_ago].close)
    close_now = float(candles_15m[-1].close)
    if (
        not (math.isfinite(close_prev) and math.isfinite(close_now))
        or close_prev <= 0.0
        or close_now <= 0.0
    ):
        return 0.0
    ret = (close_now - close_prev) / close_prev
    return ret if math.isfinite(ret) else 0.0


def evaluate_btc_macro_regime(
    btc_1h_return_pct: float,
    asset_1h_return_pct: float,
    proposed_direction: SignalDirection,
) -> bool:
    """
    BTC Macro Regime Filter (Anti-Knife-Catch Guard) from Section 6.1:
    If BTC 1-hour return is <= -2.0% (-0.02), block all altcoin LONG signals
    unless the candidate asset's 1-hour return is > +1.5% (+0.015).
    """
    if not (math.isfinite(btc_1h_return_pct) and math.isfinite(asset_1h_return_pct)):
        return False
    if proposed_direction != SignalDirection.LONG:
        return True
    if btc_1h_return_pct <= -0.02:
        return asset_1h_return_pct > 0.015
    return True


_ONE_HOUR_MS: int = 3_600_000
_FOUR_HOUR_MS: int = 4 * 3_600_000


def calculate_adx_14(candles: Sequence[CandleDTO], period: int = 14) -> Optional[float]:
    """
    Computes closed-candle Wilder ADX-14 trend strength indicator (`0.0 - 100.0`).
    Returns `None` when fewer than `2 * period + 1` (29) candles are provided.
    """
    if len(candles) < (2 * period + 1):
        return None
    ordered = sorted(candles, key=lambda c: c.timestamp_open_ms)
    highs = np.asarray([float(c.high) for c in ordered], dtype=np.float64)
    lows = np.asarray([float(c.low) for c in ordered], dtype=np.float64)
    closes = np.asarray([float(c.close) for c in ordered], dtype=np.float64)
    if not (
        np.all(np.isfinite(highs))
        and np.all(np.isfinite(lows))
        and np.all(np.isfinite(closes))
    ):
        return None

    prev_c = np.roll(closes, 1)
    prev_c[0] = closes[0]
    tr = np.maximum(highs - lows, np.maximum(np.abs(highs - prev_c), np.abs(lows - prev_c)))
    up_move = np.diff(highs)
    down_move = -np.diff(lows)
    plus_dm = np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0)
    tr_d = tr[1:]
    if len(tr_d) < 2 * period:
        return None

    sm_tr = float(np.sum(tr_d[:period]))
    sm_pdm = float(np.sum(plus_dm[:period]))
    sm_mdm = float(np.sum(minus_dm[:period]))
    dx_vals: List[float] = []
    adx_cur: Optional[float] = None
    for i in range(period, len(tr_d)):
        if i > period:
            sm_tr = sm_tr - (sm_tr / float(period)) + float(tr_d[i])
            sm_pdm = sm_pdm - (sm_pdm / float(period)) + float(plus_dm[i])
            sm_mdm = sm_mdm - (sm_mdm / float(period)) + float(minus_dm[i])
        pdi = (100.0 * sm_pdm / sm_tr) if sm_tr > 1e-12 else 0.0
        mdi = (100.0 * sm_mdm / sm_tr) if sm_tr > 1e-12 else 0.0
        denom = pdi + mdi
        dx = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0
        dx_vals.append(dx)
        if len(dx_vals) == period:
            adx_cur = float(np.mean(dx_vals))
        elif len(dx_vals) > period and adx_cur is not None:
            adx_cur = ((adx_cur * float(period - 1)) + dx) / float(period)
    return round(adx_cur, 2) if (adx_cur is not None and math.isfinite(adx_cur)) else None


def aggregate_15m_to_1h_candles(candles_15m: Sequence[CandleDTO]) -> List[CandleDTO]:
    """
    Aggregates ordered 15m candles into UTC-aligned 1h candles without any extra REST calls.
    """
    if not candles_15m:
        return []
    ordered = sorted(candles_15m, key=lambda c: c.timestamp_open_ms)
    buckets: Dict[int, List[CandleDTO]] = {}
    for c in ordered:
        b_open = (c.timestamp_open_ms // _ONE_HOUR_MS) * _ONE_HOUR_MS
        buckets.setdefault(b_open, []).append(c)
    out: List[CandleDTO] = []
    for b_open in sorted(buckets.keys()):
        grp = buckets[b_open]
        out.append(
            CandleDTO(
                timestamp_open_ms=b_open,
                timestamp_close_ms=b_open + _ONE_HOUR_MS,
                symbol=grp[0].symbol,
                interval="1h",
                open=grp[0].open,
                high=max(c.high for c in grp),
                low=min(c.low for c in grp),
                close=grp[-1].close,
                volume=sum((c.volume for c in grp), Decimal("0")),
                num_trades=sum(c.num_trades for c in grp),
            )
        )
    return out


def check_htf_1h_4h_trend_alignment(
    closed_candles_15m: Sequence[CandleDTO],
) -> Tuple[bool, bool, bool]:
    """
    Checks higher-timeframe 1H EMA20/EMA50 alignment plus 4H EMA20 3-bar slope guard
    purely from closed 15m candles (zero extra REST calls).
    Returns `(ready, long_ok, short_ok)`.
    """
    bars_1h = aggregate_15m_to_1h_candles(closed_candles_15m)
    if len(bars_1h) < 51:
        return False, False, False
    closes_1h = [c.close for c in bars_1h]
    ema20_1h = calculate_ema_series(closes_1h, 20)
    ema50_1h = calculate_ema_series(closes_1h, 50)
    if ema20_1h.size == 0 or ema50_1h.size == 0:
        return False, False, False
    e20 = float(ema20_1h[-1])
    e50 = float(ema50_1h[-1])
    if not (math.isfinite(e20) and math.isfinite(e50)):
        return False, False, False
    long_ok = e20 > e50
    short_ok = e20 < e50

    bars_4h = aggregate_1h_to_4h_candles(bars_1h)
    if len(bars_4h) >= 4:
        ema20_4h = calculate_ema_series([c.close for c in bars_4h], 20)
        if ema20_4h.size >= 4:
            e4_now = float(ema20_4h[-1])
            e4_prev = float(ema20_4h[-4])
            if math.isfinite(e4_now) and math.isfinite(e4_prev) and e4_prev > 0.0:
                slope_4h = (e4_now - e4_prev) / e4_prev
                if slope_4h < -0.010:
                    long_ok = False
                if slope_4h > 0.010:
                    short_ok = False
    return True, long_ok, short_ok


def check_donchian_breakout(
    closed_candles: Sequence[CandleDTO],
    direction: SignalDirection,
    lookback: int = 20,
) -> bool:
    """
    Confirms the closed trigger candle breaks outside the prior `lookback`-bar Donchian channel
    (`close > max(high[-lookback-1:-1])` for LONG; `close < min(low[-lookback-1:-1])` for SHORT).
    """
    if lookback <= 0 or len(closed_candles) <= lookback:
        return True
    ordered = sorted(closed_candles, key=lambda c: c.timestamp_open_ms)
    trigger = ordered[-1]
    prior = ordered[-(lookback + 1) : -1]
    if direction == SignalDirection.LONG:
        return trigger.close > max(c.high for c in prior)
    if direction == SignalDirection.SHORT:
        return trigger.close < min(c.low for c in prior)
    return False


def aggregate_1h_to_4h_candles(candles_1h: Sequence[CandleDTO]) -> List[CandleDTO]:
    """
    Deterministically aggregates ordered 1h candles into UTC-aligned 4h candles
    so BTC 6h/24h changes and 4h EMA20/EMA50 can be computed from a single 1h API call.
    """
    if not candles_1h:
        return []
    ordered = sorted(candles_1h, key=lambda c: c.timestamp_open_ms)
    buckets: Dict[int, List[CandleDTO]] = {}
    for c in ordered:
        b_open = (c.timestamp_open_ms // _FOUR_HOUR_MS) * _FOUR_HOUR_MS
        buckets.setdefault(b_open, []).append(c)

    out: List[CandleDTO] = []
    for b_open in sorted(buckets.keys()):
        grp = buckets[b_open]
        out.append(
            CandleDTO(
                timestamp_open_ms=b_open,
                timestamp_close_ms=b_open + _FOUR_HOUR_MS,
                symbol=grp[0].symbol,
                interval="4h",
                open=grp[0].open,
                high=max(c.high for c in grp),
                low=min(c.low for c in grp),
                close=grp[-1].close,
                volume=sum((c.volume for c in grp), Decimal("0")),
                num_trades=sum(c.num_trades for c in grp),
            )
        )
    return out


def compute_btc_macro_regime(
    candles_1h: Optional[Sequence[CandleDTO]] = None,
    candles_4h: Optional[Sequence[CandleDTO]] = None,
    now_utc: Optional[datetime] = None,
) -> BtcMacroRegimeDTO:
    """
    BOLT v2.2 Adaptive BTC Higher-Timeframe Regime Classifier:
    - Computes BTC EMA20_4H, EMA50_4H, 6H change (%), and 24H change (%).
    - SEVERE_BEAR: BTC < EMA20_4H AND (btc_6h_chg <= -3.0% OR btc_24h_chg <= -5.0%)
    - SEVERE_BULL: BTC > EMA20_4H AND (btc_6h_chg >= +3.0% OR btc_24h_chg >= +5.0%)
    - NEUTRAL: all other conditions.
    """
    ref_now = now_utc or datetime.now(timezone.utc)
    bars_1h = sorted(candles_1h, key=lambda c: c.timestamp_open_ms) if candles_1h else []
    bars_4h = (
        sorted(candles_4h, key=lambda c: c.timestamp_open_ms)
        if candles_4h
        else aggregate_1h_to_4h_candles(bars_1h)
    )

    if not bars_4h and not bars_1h:
        return BtcMacroRegimeDTO(state=BtcRegimeState.NEUTRAL, updated_at_utc=ref_now)

    btc_px = bars_1h[-1].close if bars_1h else bars_4h[-1].close
    if not btc_px.is_finite() or btc_px <= Decimal("0"):
        return BtcMacroRegimeDTO(state=BtcRegimeState.NEUTRAL, updated_at_utc=ref_now)

    closes_4h = [c.close for c in bars_4h] if bars_4h else [c.close for c in bars_1h]
    ema20_arr = calculate_ema_series(closes_4h, 20)
    ema50_arr = calculate_ema_series(closes_4h, 50)
    ema20_val = float(ema20_arr[-1]) if ema20_arr.size > 0 else float(btc_px)
    ema50_val = float(ema50_arr[-1]) if ema50_arr.size > 0 else float(btc_px)

    btc_6h_chg_pct: Optional[float] = None
    btc_24h_chg_pct: Optional[float] = None
    if len(bars_1h) >= 7:
        p6 = float(bars_1h[-7].close)
        if p6 > 0.0:
            btc_6h_chg_pct = round(((float(btc_px) - p6) / p6) * 100.0, 3)
    elif len(bars_4h) >= 3:
        p8 = float(bars_4h[-3].close)
        if p8 > 0.0:
            btc_6h_chg_pct = round(((float(btc_px) - p8) / p8) * 100.0, 3)

    if len(bars_1h) >= 25:
        p24 = float(bars_1h[-25].close)
        if p24 > 0.0:
            btc_24h_chg_pct = round(((float(btc_px) - p24) / p24) * 100.0, 3)
    elif len(bars_4h) >= 7:
        p24 = float(bars_4h[-7].close)
        if p24 > 0.0:
            btc_24h_chg_pct = round(((float(btc_px) - p24) / p24) * 100.0, 3)

    btc_px_f = float(btc_px)
    bear_move = (
        (btc_6h_chg_pct is not None and btc_6h_chg_pct <= -3.0)
        or (btc_24h_chg_pct is not None and btc_24h_chg_pct <= -5.0)
    )
    bull_move = (
        (btc_6h_chg_pct is not None and btc_6h_chg_pct >= 3.0)
        or (btc_24h_chg_pct is not None and btc_24h_chg_pct >= 5.0)
    )

    if btc_px_f < ema20_val and bear_move:
        state = BtcRegimeState.SEVERE_BEAR
    elif btc_px_f > ema20_val and bull_move:
        state = BtcRegimeState.SEVERE_BULL
    else:
        state = BtcRegimeState.NEUTRAL

    return BtcMacroRegimeDTO(
        state=state,
        btc_price=btc_px,
        ema20_4h=Decimal(f"{ema20_val:.4f}"),
        ema50_4h=Decimal(f"{ema50_val:.4f}"),
        btc_6h_chg_pct=btc_6h_chg_pct,
        btc_24h_chg_pct=btc_24h_chg_pct,
        updated_at_utc=ref_now,
    )


class Gate1QuantFilter:
    """
    Gate 1 Deterministic Multi-Regime Quant & Microstructure Filter (BOLT v2.0):
    - Hyperliquid Engine A (`MOMENTUM_BREAKOUT`): HTF EMA-50/EMA-200 trend-aligned
      Composite Quant Score (0-100, pass >= 76) over RVOL >= 2.2x, OI_1h >= +1.8%,
      directional CLV >= 0.65, basis <= 0.45%, |VWAP_z| <= 2.4, BTC macro regime,
      and opposing squeeze funding bonus.
    - Hyperliquid Engine B (`MEAN_REVERSION_SQUEEZE`): Exhaustion blow-off reversal on
      Vol >= $3M, RVOL >= 1.4x, |VWAP_z| >= 2.0, Wilder RSI-14 <= 24.0 (LONG) or
      >= 76.0 (SHORT), reversal candle directional CLV >= 0.58, and crowded funding
      or stalling/declining OI (<= +2.0%).
    - Polymarket Mode 1 (`POLY_STRUCTURAL_ARB`): Zero-AI CLOB ask arbitrage
      (`best_ask_yes + best_ask_no < 0.985`, top-of-book depth >= $50).
    - Polymarket Mode 2 (`POLY_EVENT_SNIPER`): Non-sports/non-vanity liquid short-horizon
      markets with confirmed 1h odds movement + cumulative volume.
    """

    MIN_HL_24H_VOLUME_USD: Decimal = Decimal("2000000")
    MIN_RVOL_RATIO: float = 2.2
    MIN_OI_DELTA_1H_PCT: float = 0.018
    MIN_OI_DELTA_1H_STRUCTURE_FLOOR_PCT: float = -0.015
    MIN_PREFILTER_OI_DELTA_1H_PCT: float = 0.012
    DEFAULT_PREFILTER_TOP_LIQUID_COINS: int = 30
    MIN_OI_DELTA_15M_EXHAUSTION_PCT: float = -0.03
    MIN_CLOSED_CANDLES: int = 21
    EARLY_UTC_SESSION_MIN_BARS: int = 8

    MIN_CLV_RATIO: float = 0.65
    MAX_ABS_SPOT_PERP_BASIS_PCT: float = 0.45
    MAX_VWAP_ZSCORE: float = 2.4
    MAX_VWAP_HARD_CEILING_PCT: float = 0.10
    MIN_VWAP_STD_REL_EPS: float = 1e-4
    MIN_MOMENTUM_COMPOSITE_SCORE: Decimal = Decimal("76")

    HTF_EMA_FAST_PERIOD: int = 50
    HTF_EMA_SLOW_PERIOD: int = 200
    HTF_EMA_SLOPE_LOOKBACK_BARS: int = 4

    MAX_LONG_VWAP_DIST_PCT: float = 0.10
    MAX_LONG_FUNDING_HOURLY: float = 0.00005

    MIN_SHORT_VWAP_DIST_PCT: float = -0.10
    MIN_SHORT_FUNDING_HOURLY: float = -0.00005

    # Engine B: Mean Reversion / Exhaustion Squeeze constants (RSI-14 confirmed)
    MIN_MEAN_REV_24H_VOLUME_USD: Decimal = Decimal("3000000")
    MIN_MEAN_REV_RVOL_RATIO: float = 1.4
    MIN_MEAN_REV_ABS_VWAP_ZSCORE: float = 2.0
    MIN_MEAN_REV_CLV_RATIO: float = 0.65
    MIN_MEAN_REV_CROWDED_FUNDING_HOURLY: float = 0.000010
    MAX_MEAN_REV_OI_DELTA_1H_PCT: float = 0.02
    MEAN_REV_LONG_MAX_RSI: float = 24.0
    MEAN_REV_SHORT_MIN_RSI: float = 76.0
    MIN_HL_SL_DISTANCE_PCT: Decimal = Decimal("0.005")
    MAX_HL_SL_DISTANCE_PCT: Decimal = Decimal("0.040")
    DEFAULT_HL_SL_ATR_MULTIPLIER: Decimal = Decimal("2.4")

    MIN_PM_HOURS: float = 6.0
    MAX_PM_HOURS: float = 72.0
    MIN_PM_VOLUME_USD: Decimal = Decimal("50000")
    MAX_PM_SPREAD: Decimal = Decimal("0.03")
    MIN_PM_PROB: Decimal = Decimal("0.15")
    MAX_PM_PROB: Decimal = Decimal("0.85")
    MIN_PM_PRICE_SHIFT_1H: Decimal = Decimal("0.025")
    MIN_PM_MAJOR_PRICE_SHIFT_1H: Decimal = Decimal("0.050")
    MIN_PM_VOLUME_DELTA_1H_USD: Decimal = Decimal("5000")
    MIN_PM_MAJOR_SHIFT_VOLUME_DELTA_1H_USD: Decimal = Decimal("2000")
    MIN_PM_TURNOVER_RATIO: Decimal = Decimal("1.5")
    MAX_PM_ARB_COMBINED_ASK: Decimal = Decimal("0.985")
    MIN_PM_ARB_DEPTH_USD: Decimal = Decimal("50")

    @staticmethod
    def is_polymarket_sports_noise(question: str) -> bool:
        """
        Returns True when a Polymarket question matches filtered sports/esports fixtures
        or social-media vanity/pop-culture noise (tweets, Elon Musk, YouTube/TikTok, awards).
        """
        if not question:
            return False
        return bool(_PM_SPORTS_NOISE_RE.search(question))

    is_polymarket_noise = is_polymarket_sports_noise

    @classmethod
    def compute_momentum_composite_score(
        cls,
        rvol_ratio: float,
        oi_delta_1h_pct: Optional[float],
        directional_clv: float,
        vwap_zscore: Optional[float],
        funding_hourly: float,
        direction: SignalDirection,
        btc_regime: Optional[BtcMacroRegimeDTO] = None,
    ) -> Decimal:
        """
        Engine A (`MOMENTUM_BREAKOUT`) deterministic 0-100 composite quant score:
        - RVOL strength (0-35 pts): 1.6x -> 18 pts, 4.0x+ -> 35 pts
        - 1h OI expansion (0-30 pts): 0.0% / None -> 17 pts (exact backtest parity),
          0.0%..+1.8% -> 17..19 pts, +1.8%..+8.0%+ -> 19..30 pts extra conviction bonus,
          -1.5%..0.0% -> 15..17 pts, < -1.5% tapers toward 0 pts.
        - Directional close strength (0-25 pts): 0.58 -> 14 pts, 0.95+ -> 25 pts
        - VWAP positioning (0-10 pts): rewards early breakouts closer to VWAP within |z| <= 2.4
        - Squeeze funding bonus (0-15 pts): rewards opposing funding (negative funding on LONG,
          positive funding on SHORT) signaling trapped counter-trend positioning.
        - BTC 4H Macro Regime alignment bonus/penalty (+5 pts aligned, -12 pts counter-trend).
        """
        rvol_pts = min(35.0, max(0.0, 18.0 + ((rvol_ratio - 1.6) / 2.4) * 17.0))
        if oi_delta_1h_pct is None or not math.isfinite(oi_delta_1h_pct):
            oi_pts = 17.0
        elif oi_delta_1h_pct >= 0.018:
            oi_pts = min(30.0, 19.0 + ((oi_delta_1h_pct - 0.018) / 0.062) * 11.0)
        elif oi_delta_1h_pct >= 0.0:
            oi_pts = 17.0 + (oi_delta_1h_pct / 0.018) * 2.0
        elif oi_delta_1h_pct >= cls.MIN_OI_DELTA_1H_STRUCTURE_FLOOR_PCT:
            oi_pts = 17.0 + (oi_delta_1h_pct / abs(cls.MIN_OI_DELTA_1H_STRUCTURE_FLOOR_PCT)) * 2.0
        else:
            oi_pts = max(
                0.0,
                15.0 + ((oi_delta_1h_pct - cls.MIN_OI_DELTA_1H_STRUCTURE_FLOOR_PCT) / 0.035) * 15.0,
            )
        clv_pts = min(25.0, max(0.0, 14.0 + ((directional_clv - 0.58) / 0.37) * 11.0))

        if vwap_zscore is not None and math.isfinite(vwap_zscore):
            vwap_pts = 10.0 * max(0.0, 1.0 - (abs(vwap_zscore) / cls.MAX_VWAP_ZSCORE))
        else:
            vwap_pts = 6.0

        opposing_funding = (
            -funding_hourly if direction == SignalDirection.LONG else funding_hourly
        )
        if opposing_funding > 0.0:
            squeeze_pts = min(15.0, 6.0 + (opposing_funding / 0.00005) * 9.0)
        else:
            squeeze_pts = max(0.0, 5.0 * (1.0 - (abs(funding_hourly) / 0.00005)))

        regime_adj = 0.0
        if btc_regime is not None:
            if (
                btc_regime.state == BtcRegimeState.SEVERE_BULL
                and direction == SignalDirection.LONG
            ) or (
                btc_regime.state == BtcRegimeState.SEVERE_BEAR
                and direction == SignalDirection.SHORT
            ):
                regime_adj = 5.0
            elif (
                btc_regime.state == BtcRegimeState.SEVERE_BEAR
                and direction == SignalDirection.LONG
            ) or (
                btc_regime.state == BtcRegimeState.SEVERE_BULL
                and direction == SignalDirection.SHORT
            ):
                regime_adj = -12.0

        total = min(
            100.0,
            max(0.0, rvol_pts + oi_pts + clv_pts + vwap_pts + squeeze_pts + regime_adj),
        )
        return Decimal(f"{total:.2f}")

    @classmethod
    def compute_mean_reversion_composite_score(
        cls,
        rvol_ratio: float,
        abs_vwap_zscore: float,
        directional_clv: float,
        funding_hourly: float,
        oi_delta_1h_pct: Optional[float],
        reversal_direction: SignalDirection,
        rsi_14: Optional[float] = None,
    ) -> Decimal:
        """
        Engine B (`MEAN_REVERSION_SQUEEZE`) deterministic 0-100 composite quant score
        weighting VWAP blow-off stretch, RSI-14 exhaustion extremity, exhaustion volume,
        opposing reversal close strength, and crowded funding / stalling OI confirmation.
        """
        z_pts = min(30.0, max(0.0, 18.0 + ((abs_vwap_zscore - cls.MIN_MEAN_REV_ABS_VWAP_ZSCORE) / 1.4) * 12.0))
        rvol_pts = min(20.0, max(0.0, 12.0 + ((rvol_ratio - 1.4) / 2.0) * 8.0))
        clv_pts = min(20.0, max(0.0, 12.0 + ((directional_clv - 0.58) / 0.35) * 8.0))

        rsi_pts = 0.0
        if rsi_14 is not None and math.isfinite(rsi_14):
            if reversal_direction == SignalDirection.LONG:
                rsi_depth = max(0.0, cls.MEAN_REV_LONG_MAX_RSI - rsi_14)
            else:
                rsi_depth = max(0.0, rsi_14 - cls.MEAN_REV_SHORT_MIN_RSI)
            rsi_pts = min(15.0, 8.0 + (rsi_depth / 12.0) * 7.0)

        crowded_val = (
            funding_hourly
            if reversal_direction == SignalDirection.SHORT
            else -funding_hourly
        )
        exhaust_pts = 0.0
        if crowded_val >= cls.MIN_MEAN_REV_CROWDED_FUNDING_HOURLY:
            exhaust_pts += min(10.0, 6.0 + ((crowded_val - 0.00003) / 0.00005) * 4.0)
        if oi_delta_1h_pct is not None and math.isfinite(oi_delta_1h_pct) and oi_delta_1h_pct <= cls.MAX_MEAN_REV_OI_DELTA_1H_PCT:
            exhaust_pts += min(10.0, 6.0 + max(0.0, (cls.MAX_MEAN_REV_OI_DELTA_1H_PCT - oi_delta_1h_pct) / 0.03) * 4.0)

        total = min(100.0, max(0.0, z_pts + rvol_pts + clv_pts + rsi_pts + exhaust_pts))
        return Decimal(f"{total:.2f}")

    def __init__(
        self,
        hyperliquid_client: Optional[HyperliquidVenueAdapter] = None,
        polymarket_client: Optional[PolymarketVenueAdapter] = None,
        pm_snapshot_repo: Optional[PolymarketSnapshotRepositoryProtocol] = None,
        max_concurrent_candles: int = 3,
        hl_min_rvol: Optional[float | Decimal] = None,
        hl_min_oi_delta_1h: Optional[float | Decimal] = None,
        hl_min_clv: Optional[float] = None,
        hl_min_momentum_score: Optional[Decimal | float] = None,
        hl_require_htf_trend: bool = True,
        hl_enable_engine_a: bool = True,
        hl_enable_engine_b: bool = True,
        hl_mean_rev_min_rvol: Optional[float] = None,
        hl_mean_rev_min_vwap_z: Optional[float] = None,
        hl_mean_rev_min_clv: Optional[float] = None,
        hl_mean_rev_long_max_rsi: Optional[float] = None,
        hl_mean_rev_short_min_rsi: Optional[float] = None,
        hl_sl_atr_multiplier: Optional[Decimal] = None,
        hl_min_sl_distance_pct: Optional[Decimal] = None,
        hl_max_sl_distance_pct: Optional[Decimal] = None,
        hl_min_adx_15m: float = 0.0,
        hl_require_1h_ema_trend: bool = False,
        hl_donchian_breakout_bars: int = 0,
        hl_max_climax_rvol: Optional[float] = None,
        hl_unconditional_climax_rvol: Optional[float] = None,
        hl_prefilter_top_liquid_coins: int = DEFAULT_PREFILTER_TOP_LIQUID_COINS,
        telemetry_bus: Optional[TelemetryEventBusProtocol] = None,
    ) -> None:
        self._hl_client = hyperliquid_client
        self._pm_client = polymarket_client
        self._pm_snapshot_repo = pm_snapshot_repo
        self._telemetry_bus = telemetry_bus
        self._candle_semaphore = asyncio.Semaphore(max_concurrent_candles)
        self._min_rvol_ratio = (
            float(hl_min_rvol) if hl_min_rvol is not None else self.MIN_RVOL_RATIO
        )
        self._min_oi_delta_1h_pct = (
            float(hl_min_oi_delta_1h)
            if hl_min_oi_delta_1h is not None
            else self.MIN_OI_DELTA_1H_PCT
        )
        self._min_clv_ratio = (
            float(hl_min_clv) if hl_min_clv is not None else self.MIN_CLV_RATIO
        )
        self._min_momentum_score = (
            Decimal(str(hl_min_momentum_score))
            if hl_min_momentum_score is not None
            else self.MIN_MOMENTUM_COMPOSITE_SCORE
        )
        self._require_htf_trend = bool(hl_require_htf_trend)
        self._enable_engine_a = bool(hl_enable_engine_a)
        self._enable_engine_b = bool(hl_enable_engine_b)
        self._mean_rev_min_rvol = (
            float(hl_mean_rev_min_rvol)
            if hl_mean_rev_min_rvol is not None
            else self.MIN_MEAN_REV_RVOL_RATIO
        )
        self._mean_rev_min_vwap_z = (
            float(hl_mean_rev_min_vwap_z)
            if hl_mean_rev_min_vwap_z is not None
            else self.MIN_MEAN_REV_ABS_VWAP_ZSCORE
        )
        self._mean_rev_min_clv = (
            float(hl_mean_rev_min_clv)
            if hl_mean_rev_min_clv is not None
            else self.MIN_MEAN_REV_CLV_RATIO
        )
        self._mean_rev_long_max_rsi = (
            float(hl_mean_rev_long_max_rsi)
            if hl_mean_rev_long_max_rsi is not None
            else self.MEAN_REV_LONG_MAX_RSI
        )
        self._mean_rev_short_min_rsi = (
            float(hl_mean_rev_short_min_rsi)
            if hl_mean_rev_short_min_rsi is not None
            else self.MEAN_REV_SHORT_MIN_RSI
        )
        self._hl_sl_atr_multiplier = (
            hl_sl_atr_multiplier
            if hl_sl_atr_multiplier is not None
            else self.DEFAULT_HL_SL_ATR_MULTIPLIER
        )
        self._hl_min_sl_distance_pct = (
            hl_min_sl_distance_pct
            if hl_min_sl_distance_pct is not None
            else self.MIN_HL_SL_DISTANCE_PCT
        )
        self._hl_max_sl_distance_pct = (
            hl_max_sl_distance_pct
            if hl_max_sl_distance_pct is not None
            else self.MAX_HL_SL_DISTANCE_PCT
        )
        self._hl_min_adx_15m = max(0.0, float(hl_min_adx_15m))
        self._hl_require_1h_ema_trend = bool(hl_require_1h_ema_trend)
        self._hl_donchian_breakout_bars = max(0, int(hl_donchian_breakout_bars))
        self._hl_max_climax_rvol = (
            float(hl_max_climax_rvol) if hl_max_climax_rvol is not None else 8.0
        )
        self._hl_unconditional_climax_rvol = (
            float(hl_unconditional_climax_rvol)
            if hl_unconditional_climax_rvol is not None
            else 10.0
        )
        self._hl_prefilter_top_liquid_coins = max(0, int(hl_prefilter_top_liquid_coins))
        self._last_drop_reasons: Dict[str, str] = {}
        self.last_hl_scanned_count: int = 0
        self.last_pm_scanned_count: int = 0
        self.latest_btc_regime: BtcMacroRegimeDTO = BtcMacroRegimeDTO()
        self._btc_regime_cached_mono: float = 0.0
        self._btc_regime_cache_ttl_sec: float = 240.0

    async def fetch_btc_macro_regime(
        self,
        now_ms: Optional[int] = None,
        force: bool = False,
    ) -> BtcMacroRegimeDTO:
        """
        Fetches BTC 1h candles (1 cached API call per 5-minute scan cycle), derives
        4h EMA20/EMA50 + 6h/24h returns, classifies SEVERE_BEAR / NEUTRAL / SEVERE_BULL,
        and emits a `REGIME_STATUS` telemetry event.
        """
        now_mono = time.monotonic()
        if (
            not force
            and self._btc_regime_cached_mono > 0.0
            and (now_mono - self._btc_regime_cached_mono) < self._btc_regime_cache_ttl_sec
        ):
            return self.latest_btc_regime

        if self._hl_client is None:
            return self.latest_btc_regime

        ref_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        try:
            async with self._candle_semaphore:
                btc_1h_candles = await self._hl_client.fetch_candles(
                    coin="BTC",
                    interval="1h",
                    start_time_ms=ref_ms - 220 * 3_600_000,
                    end_time_ms=ref_ms,
                )
        except Exception as exc:
            logger.warning(
                "[WARN] BTC HTF macro regime 1h fetch failed (keeping %s): %s",
                self.latest_btc_regime.state.value,
                exc,
            )
            return self.latest_btc_regime

        if not btc_1h_candles:
            return self.latest_btc_regime

        regime = compute_btc_macro_regime(
            candles_1h=btc_1h_candles,
            now_utc=datetime.fromtimestamp(ref_ms / 1000.0, tz=timezone.utc),
        )
        self.latest_btc_regime = regime
        self._btc_regime_cached_mono = now_mono

        if self._telemetry_bus is not None:
            c6 = regime.btc_6h_chg_pct
            c24 = regime.btc_24h_chg_pct
            c6_str = f"{c6:+.2f}%" if c6 is not None else "NA"
            c24_str = f"{c24:+.2f}%" if c24 is not None else "NA"
            self._telemetry_bus.emit(
                venue=VenueType.HYPERLIQUID.value,
                symbol="BTC",
                strategy="MACRO_REGIME",
                stage="REGIME_STATUS",
                outcome="PASS",
                direction="NONE",
                reason=f"BTC regime={regime.state.value} 6h={c6_str} 24h={c24_str}",
                metrics={
                    "state": regime.state.value,
                    "btc_price": regime.btc_price,
                    "ema20_4h": regime.ema20_4h,
                    "ema50_4h": regime.ema50_4h,
                    "btc_6h_chg_pct": c6,
                    "btc_24h_chg_pct": c24,
                },
                ts_utc=regime.updated_at_utc,
            )
        return regime

    def compute_asset_microstructure_metrics(
        self,
        asset: HyperliquidAssetContextDTO,
        candles_15m: Sequence[CandleDTO],
        oi_delta_1h_pct: Optional[float] = None,
        btc_1h_return_pct: float = 0.0,
        now_ms: Optional[int] = None,
        oi_delta_15m_pct: Optional[float] = None,
        funding_rate_1h_delta: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Computes exact Gate 1 v1.1.1 microstructure metrics (RVOL, Daily VWAP, VWAP StdDev,
        VWAP Z-Score, Spot-Perp Basis %, Directional CLV, ATR-14, 1h Return %) for a
        Hyperliquid asset and its 15m candle series.
        """
        rvol, closed_count, trigger_candle = calculate_rvol_and_trigger_candle(
            candles_15m, window=20, now_ms=now_ms
        )
        closed_candles = (
            [
                c
                for c in candles_15m
                if c.timestamp_close_ms <= 0 or c.timestamp_close_ms <= now_ms
            ]
            if now_ms is not None
            else list(candles_15m)
        )
        if closed_count < self.MIN_CLOSED_CANDLES:
            rvol = calculate_rvol([c.volume for c in candles_15m], window=20)
            trigger_candle = candles_15m[-1] if candles_15m else None
        atr_source = closed_candles if len(closed_candles) >= 14 else candles_15m
        atr_14 = calculate_atr_14(atr_source, period=14)
        daily_candles = select_daily_utc_candles(candles_15m)
        utc_closed_bars = count_active_utc_closed_candles(candles_15m, now_ms=now_ms)
        daily_vwap, vwap_std = calculate_daily_vwap_with_std(
            daily_candles,
            atr_14=atr_14,
            active_session_closed_bars=utc_closed_bars,
            min_session_bars=self.EARLY_UTC_SESSION_MIN_BARS,
        )
        current_px = asset.mid_px if asset.mid_px > Decimal("0") else asset.mark_px
        vwap_dist = calculate_vwap_distance_pct(current_px, daily_vwap)
        asset_1h_ret = calculate_1h_return_pct(candles_15m)
        basis_pct = calculate_spot_perp_basis_pct(asset.mark_px, asset.oracle_px)

        vwap_zscore: Optional[float] = None
        if daily_vwap > Decimal("0") and vwap_std > Decimal("0"):
            if float(vwap_std) / float(daily_vwap) >= self.MIN_VWAP_STD_REL_EPS:
                z_val = float(current_px - daily_vwap) / float(vwap_std)
                if math.isfinite(z_val):
                    vwap_zscore = round(z_val, 4)

        clv_dir = SignalDirection.LONG if vwap_dist >= 0.0 else SignalDirection.SHORT
        raw_clv = (
            calculate_raw_clv(trigger_candle) if trigger_candle is not None else None
        )
        clv_ratio = (
            calculate_directional_clv(trigger_candle, clv_dir)
            if trigger_candle is not None
            else None
        )
        closed_closes = [c.close for c in closed_candles] if closed_candles else [c.close for c in candles_15m]
        ema50_arr = calculate_ema_series(closed_closes, self.HTF_EMA_FAST_PERIOD)
        ema200_arr = calculate_ema_series(closed_closes, self.HTF_EMA_SLOW_PERIOD)
        rsi_14 = calculate_rsi_14(closed_candles if len(closed_candles) >= 15 else candles_15m, period=14)

        return {
            "coin": asset.coin,
            "current_price": current_px,
            "day_ntl_vlm": asset.day_ntl_vlm,
            "rvol_ratio": round(rvol, 4),
            "daily_vwap": daily_vwap,
            "daily_vwap_std": vwap_std,
            "vwap_distance_pct": round(vwap_dist, 6),
            "vwap_zscore": vwap_zscore,
            "spot_perp_basis_pct": round(basis_pct, 4) if basis_pct is not None else None,
            "clv_ratio": round(clv_ratio, 4) if clv_ratio is not None else None,
            "raw_clv_ratio": round(raw_clv, 4) if raw_clv is not None else None,
            "atr_14": atr_14,
            "ema_50": round(float(ema50_arr[-1]), 6) if ema50_arr.size > 0 else None,
            "ema_200": round(float(ema200_arr[-1]), 6) if ema200_arr.size > 0 else None,
            "rsi_14": round(rsi_14, 2) if rsi_14 is not None else None,
            "asset_1h_return_pct": round(asset_1h_ret, 6),
            "btc_1h_return_pct": round(btc_1h_return_pct, 6),
            "oi_delta_1h_pct": (
                round(oi_delta_1h_pct, 6)
                if oi_delta_1h_pct is not None and math.isfinite(oi_delta_1h_pct)
                else None
            ),
            "oi_delta_15m_pct": (
                round(oi_delta_15m_pct, 6)
                if oi_delta_15m_pct is not None and math.isfinite(oi_delta_15m_pct)
                else None
            ),
            "funding_rate_1h_delta": (
                round(funding_rate_1h_delta, 8)
                if funding_rate_1h_delta is not None and math.isfinite(funding_rate_1h_delta)
                else None
            ),
            "funding_hourly": asset.funding_hourly,
        }

    def evaluate_hyperliquid_asset(
        self,
        asset: HyperliquidAssetContextDTO,
        candles_15m: Sequence[CandleDTO],
        oi_delta_1h_pct: Optional[float],
        btc_1h_return_pct: float,
        now_utc: Optional[datetime] = None,
        allow_cold_start_oi: bool = False,
        now_ms: Optional[int] = None,
        oi_delta_15m_pct: Optional[float] = None,
        funding_rate_1h_delta: Optional[float] = None,
    ) -> Optional[MarketAnomalyDTO]:
        """
        Evaluates a single Hyperliquid asset across BOLT v2.0 Multi-Regime Gate 1 engines:
        - Engine A (`MOMENTUM_BREAKOUT`): HTF EMA-50/EMA-200 trend-aligned (`close > ema50 > ema200`
          and rising 4-bar `ema50` slope for LONG; mirror for SHORT), Vol >= $2M, RVOL >= 2.2x,
          OI_1h >= +1.8%, 15m liquidation guard > -3%, directional CLV >= 0.65 (color-aligned),
          |spot-perp basis| <= 0.45%, |VWAP_z| <= 2.4, BTC macro alignment, and composite quant
          score >= 76 (including squeeze funding bonus).
        - Engine B (`MEAN_REVERSION_SQUEEZE`): Exhaustion blow-off reversal with Vol >= $3M,
          RVOL >= 1.4x, |VWAP_z| >= 2.0, closed-candle Wilder RSI-14 <= 24.0 (LONG) or >= 76.0 (SHORT),
          reversal directional CLV >= 0.58, and crowded funding in the exhausted direction OR
          stalling/declining OI (<= +2.0%).
        """
        def _drop(reason: str) -> None:
            self._last_drop_reasons[asset.coin] = reason

        if not asset.day_ntl_vlm.is_finite() or asset.day_ntl_vlm < self.MIN_HL_24H_VOLUME_USD:
            _drop(f"vol=${float(asset.day_ntl_vlm) / 1e6:.2f}M<$2.0M" if asset.day_ntl_vlm.is_finite() else "vol=NaN")
            return None
        if not math.isfinite(asset.funding_hourly) or not math.isfinite(btc_1h_return_pct):
            _drop("non_finite_funding_or_btc")
            return None

        current_px = asset.mid_px if asset.mid_px > Decimal("0") else asset.mark_px
        if not current_px.is_finite() or current_px <= Decimal("0"):
            _drop("invalid_price")
            return None

        ref_now_ms = (
            now_ms
            if now_ms is not None
            else (int(now_utc.timestamp() * 1000) if now_utc is not None else None)
        )
        rvol, closed_count, trigger_candle = calculate_rvol_and_trigger_candle(
            candles_15m, window=20, now_ms=ref_now_ms
        )
        if closed_count < self.MIN_CLOSED_CANDLES or trigger_candle is None:
            _drop(f"closed_bars={closed_count}<{self.MIN_CLOSED_CANDLES}")
            return None
        min_any_rvol = min(self._min_rvol_ratio, self._mean_rev_min_rvol)
        if not math.isfinite(rvol) or rvol < min_any_rvol:
            _drop(f"RVOL={rvol:.2f}x<{self._min_rvol_ratio:.1f}x")
            return None

        closed_candles = (
            [
                c
                for c in candles_15m
                if c.timestamp_close_ms <= 0 or c.timestamp_close_ms <= ref_now_ms
            ]
            if ref_now_ms is not None
            else list(candles_15m)
        )
        atr_14 = calculate_atr_14(closed_candles, period=14)
        if atr_14 <= Decimal("0"):
            _drop("atr14<=0")
            return None
        daily_candles = select_daily_utc_candles(closed_candles)
        utc_closed_bars = count_active_utc_closed_candles(closed_candles, now_ms=ref_now_ms)
        daily_vwap, vwap_std = calculate_daily_vwap_with_std(
            daily_candles,
            atr_14=atr_14,
            active_session_closed_bars=utc_closed_bars,
            min_session_bars=self.EARLY_UTC_SESSION_MIN_BARS,
        )
        if daily_vwap <= Decimal("0"):
            _drop("daily_vwap<=0")
            return None
        vwap_dist = calculate_vwap_distance_pct(current_px, daily_vwap)
        asset_1h_ret = calculate_1h_return_pct(closed_candles)
        spot_perp_basis_pct = calculate_spot_perp_basis_pct(asset.mark_px, asset.oracle_px)
        raw_clv_val = calculate_raw_clv(trigger_candle)

        closed_closes = [c.close for c in closed_candles]
        ema50_arr = calculate_ema_series(closed_closes, self.HTF_EMA_FAST_PERIOD)
        ema200_arr = calculate_ema_series(closed_closes, self.HTF_EMA_SLOW_PERIOD)
        slope_offset = self.HTF_EMA_SLOPE_LOOKBACK_BARS + 1
        htf_ready = (
            ema50_arr.size >= slope_offset
            and ema200_arr.size >= 1
            and math.isfinite(float(ema50_arr[-1]))
            and math.isfinite(float(ema50_arr[-slope_offset]))
            and math.isfinite(float(ema200_arr[-1]))
        )
        trigger_close_f = float(trigger_candle.close)
        current_px_f = float(current_px)
        if htf_ready:
            ema50_now = float(ema50_arr[-1])
            ema50_prev = float(ema50_arr[-slope_offset])
            ema200_now = float(ema200_arr[-1])
            htf_long_ok = (
                trigger_close_f > ema50_now > ema200_now
                and current_px_f > ema50_now
                and ema50_now > ema50_prev
            )
            htf_short_ok = (
                trigger_close_f < ema50_now < ema200_now
                and current_px_f < ema50_now
                and ema50_now < ema50_prev
            )
        else:
            htf_long_ok = False
            htf_short_ok = False
        if not self._require_htf_trend:
            htf_long_ok = True
            htf_short_ok = True

        vwap_f = float(daily_vwap)
        vwap_std_f = float(vwap_std)
        vwap_std_near_zero = (
            not math.isfinite(vwap_std_f)
            or vwap_std_f <= 0.0
            or (vwap_std_f / vwap_f) < self.MIN_VWAP_STD_REL_EPS
        )
        vwap_zscore: Optional[float] = None
        if not vwap_std_near_zero:
            z_raw = float(current_px - daily_vwap) / vwap_std_f
            if math.isfinite(z_raw):
                vwap_zscore = z_raw

        max_band_dec = Decimal(str(self.MAX_VWAP_ZSCORE)) * vwap_std
        hard_ceiling_dec = Decimal(str(self.MAX_VWAP_HARD_CEILING_PCT)) * daily_vwap

        direction: Optional[SignalDirection] = None
        clv_ratio: Optional[float] = None
        strategy_type: StrategyType = StrategyType.MOMENTUM_BREAKOUT
        composite_score: Decimal = Decimal("0")

        # ------------------------------------------------------------------
        # ENGINE A: MOMENTUM_BREAKOUT (HTF EMA-50/200 + 1H/4H + ADX + Donchian)
        # ------------------------------------------------------------------
        oi_1h_finite = oi_delta_1h_pct is not None and math.isfinite(oi_delta_1h_pct)
        use_structure_oi_parity = (
            self._hl_require_1h_ema_trend and self._hl_donchian_breakout_bars > 0
        )
        if use_structure_oi_parity:
            # v3.0.2 Backtest-to-Live Parity: structure/trend/Donchian/ADX guards replace the
            # rigid +1.8% OI choke; retain -1.5% OI-collapse floor + -3.0% 15m liquidation guard.
            engine_a_oi_ok = (oi_delta_1h_pct is None) or (
                oi_1h_finite
                and float(oi_delta_1h_pct) >= self.MIN_OI_DELTA_1H_STRUCTURE_FLOOR_PCT  # type: ignore[arg-type]
            )
        else:
            engine_a_oi_ok = (
                (oi_1h_finite and float(oi_delta_1h_pct) >= self._min_oi_delta_1h_pct)  # type: ignore[arg-type]
                or (oi_delta_1h_pct is None and allow_cold_start_oi)
            )
        engine_a_liq_ok = (
            oi_delta_15m_pct is None
            or (
                math.isfinite(oi_delta_15m_pct)
                and oi_delta_15m_pct > self.MIN_OI_DELTA_15M_EXHAUSTION_PCT
            )
        )

        adx_14 = calculate_adx_14(closed_candles, period=14)
        engine_a_adx_ok = (
            self._hl_min_adx_15m <= 0.0
            or (adx_14 is not None and adx_14 >= self._hl_min_adx_15m)
        )
        htf_1h_ready = True
        htf_1h_long_ok = True
        htf_1h_short_ok = True
        if self._hl_require_1h_ema_trend:
            htf_1h_ready, htf_1h_long_ok, htf_1h_short_ok = check_htf_1h_4h_trend_alignment(
                closed_candles
            )
            if not htf_1h_ready:
                htf_1h_long_ok = False
                htf_1h_short_ok = False

        engine_a_drop_reason: Optional[str] = None
        if not self._enable_engine_a:
            engine_a_drop_reason = "engine_a_disabled"
        elif rvol < self._min_rvol_ratio:
            engine_a_drop_reason = f"RVOL={rvol:.2f}x<{self._min_rvol_ratio:.1f}x"
        elif not engine_a_liq_ok:
            oi15_pct = (oi_delta_15m_pct or 0.0) * 100.0
            engine_a_drop_reason = f"oi_15m={oi15_pct:+.1f}%<=-3.0%"
        elif not engine_a_oi_ok:
            oi_pct = (oi_delta_1h_pct or 0.0) * 100.0 if oi_1h_finite else 0.0
            floor_pct = (
                self.MIN_OI_DELTA_1H_STRUCTURE_FLOOR_PCT * 100.0
                if use_structure_oi_parity
                else self._min_oi_delta_1h_pct * 100.0
            )
            engine_a_drop_reason = f"OI_1h={oi_pct:+.1f}%<{floor_pct:+.1f}%"
        elif not engine_a_adx_ok:
            adx_s = f"{adx_14:.1f}" if adx_14 is not None else "NA"
            engine_a_drop_reason = f"ADX={adx_s}<{self._hl_min_adx_15m:.0f}"
        else:
            # Check LONG Momentum Breakout (requires HTF close > EMA50 > EMA200, optional 1H/4H EMA & Donchian)
            long_diff_dec = current_px - daily_vwap
            long_vwap_ok = (
                long_diff_dec > Decimal("0")
                and long_diff_dec <= hard_ceiling_dec
                and (vwap_std_near_zero or long_diff_dec <= max_band_dec)
            )
            long_basis_ok = (
                spot_perp_basis_pct is None
                or spot_perp_basis_pct <= self.MAX_ABS_SPOT_PERP_BASIS_PCT
            )
            long_donch_ok = check_donchian_breakout(
                closed_candles,
                SignalDirection.LONG,
                lookback=self._hl_donchian_breakout_bars,
            )
            long_score_fail: Optional[Decimal] = None
            long_clv_fail: Optional[float] = None
            long_climax_fail: Optional[tuple[float, float]] = None
            long_btc_fail = False
            if (
                htf_long_ok
                and htf_1h_long_ok
                and long_donch_ok
                and long_vwap_ok
                and long_basis_ok
                and asset_1h_ret > 0.0
                and asset.funding_hourly <= self.MAX_LONG_FUNDING_HOURLY
            ):
                clv_ok, clv_val = passes_directional_clv_filter(
                    trigger_candle,
                    SignalDirection.LONG,
                    min_clv=self._min_clv_ratio,
                )
                if not clv_ok or clv_val is None:
                    long_clv_fail = clv_val
                elif (
                    rvol > self._hl_unconditional_climax_rvol
                    or (rvol > self._hl_max_climax_rvol and clv_val < 0.80)
                ):
                    long_climax_fail = (rvol, clv_val)
                elif not evaluate_btc_macro_regime(
                    btc_1h_return_pct=btc_1h_return_pct,
                    asset_1h_return_pct=asset_1h_ret,
                    proposed_direction=SignalDirection.LONG,
                ):
                    long_btc_fail = True
                else:
                    score_a = self.compute_momentum_composite_score(
                        rvol_ratio=rvol,
                        oi_delta_1h_pct=oi_delta_1h_pct,
                        directional_clv=clv_val,
                        vwap_zscore=vwap_zscore,
                        funding_hourly=asset.funding_hourly,
                        direction=SignalDirection.LONG,
                        btc_regime=self.latest_btc_regime,
                    )
                    if score_a >= self._min_momentum_score:
                        direction = SignalDirection.LONG
                        clv_ratio = clv_val
                        strategy_type = StrategyType.MOMENTUM_BREAKOUT
                        composite_score = score_a
                    else:
                        long_score_fail = score_a

            # Check SHORT Momentum Breakout if not LONG (requires HTF close < EMA50 < EMA200 & falling EMA50)
            short_score_fail: Optional[Decimal] = None
            short_clv_fail: Optional[float] = None
            short_climax_fail: Optional[tuple[float, float]] = None
            short_vwap_ok = False
            short_basis_ok = False
            short_donch_ok = False
            if direction is None:
                short_diff_dec = daily_vwap - current_px
                short_vwap_ok = (
                    short_diff_dec > Decimal("0")
                    and short_diff_dec <= hard_ceiling_dec
                    and (vwap_std_near_zero or short_diff_dec <= max_band_dec)
                )
                short_basis_ok = (
                    spot_perp_basis_pct is None
                    or spot_perp_basis_pct >= -self.MAX_ABS_SPOT_PERP_BASIS_PCT
                )
                short_donch_ok = check_donchian_breakout(
                    closed_candles,
                    SignalDirection.SHORT,
                    lookback=self._hl_donchian_breakout_bars,
                )
                if (
                    htf_short_ok
                    and htf_1h_short_ok
                    and short_donch_ok
                    and short_vwap_ok
                    and short_basis_ok
                    and asset_1h_ret < 0.0
                    and asset.funding_hourly >= self.MIN_SHORT_FUNDING_HOURLY
                ):
                    clv_ok, clv_val = passes_directional_clv_filter(
                        trigger_candle,
                        SignalDirection.SHORT,
                        min_clv=self._min_clv_ratio,
                    )
                    if not clv_ok or clv_val is None:
                        short_clv_fail = clv_val
                    elif (
                        rvol > self._hl_unconditional_climax_rvol
                        or (rvol > self._hl_max_climax_rvol and clv_val < 0.80)
                    ):
                        short_climax_fail = (rvol, clv_val)
                    else:
                        score_a = self.compute_momentum_composite_score(
                            rvol_ratio=rvol,
                            oi_delta_1h_pct=oi_delta_1h_pct,
                            directional_clv=clv_val,
                            vwap_zscore=vwap_zscore,
                            funding_hourly=asset.funding_hourly,
                            direction=SignalDirection.SHORT,
                            btc_regime=self.latest_btc_regime,
                        )
                        if score_a >= self._min_momentum_score:
                            direction = SignalDirection.SHORT
                            clv_ratio = clv_val
                            strategy_type = StrategyType.MOMENTUM_BREAKOUT
                            composite_score = score_a
                        else:
                            short_score_fail = score_a

            if direction is None:
                # Identify exact first failing Engine A gate along the active trend side
                if long_climax_fail is not None or short_climax_fail is not None:
                    cx_rvol, cx_clv = long_climax_fail or short_climax_fail  # type: ignore[misc]
                    engine_a_drop_reason = f"climax_blowoff(RVOL={cx_rvol:.2f}x,CLV={cx_clv:.2f})"
                elif long_score_fail is not None:
                    engine_a_drop_reason = f"score={float(long_score_fail):.1f}<{float(self._min_momentum_score):.0f}"
                elif short_score_fail is not None:
                    engine_a_drop_reason = f"score={float(short_score_fail):.1f}<{float(self._min_momentum_score):.0f}"
                elif long_btc_fail:
                    engine_a_drop_reason = f"btc_macro_1h={btc_1h_return_pct * 100.0:+.1f}%"
                elif long_clv_fail is not None or short_clv_fail is not None:
                    bad_clv = long_clv_fail if long_clv_fail is not None else short_clv_fail
                    engine_a_drop_reason = f"CLV={bad_clv:.2f}<{self._min_clv_ratio:.2f}"
                elif not htf_long_ok and not htf_short_ok:
                    engine_a_drop_reason = "htf_15m_misaligned"
                elif self._hl_require_1h_ema_trend and not htf_1h_ready:
                    engine_a_drop_reason = "htf_1h_not_ready"
                elif (htf_long_ok and not htf_1h_long_ok) or (htf_short_ok and not htf_1h_short_ok):
                    engine_a_drop_reason = "htf_1h_misaligned"
                elif (htf_long_ok and not long_donch_ok) or (htf_short_ok and not short_donch_ok):
                    engine_a_drop_reason = f"no_donchian_{self._hl_donchian_breakout_bars}"
                elif (htf_long_ok and not long_vwap_ok) or (htf_short_ok and not short_vwap_ok):
                    z_s = f"{vwap_zscore:+.2f}" if vwap_zscore is not None else "NA"
                    engine_a_drop_reason = f"vwap_band(z={z_s})"
                elif (htf_long_ok and not long_basis_ok) or (htf_short_ok and not short_basis_ok):
                    b_s = f"{spot_perp_basis_pct:+.2f}%" if spot_perp_basis_pct is not None else "NA"
                    engine_a_drop_reason = f"basis={b_s}>0.45%"
                elif (htf_long_ok and asset_1h_ret <= 0.0) or (htf_short_ok and asset_1h_ret >= 0.0):
                    engine_a_drop_reason = f"ret_1h={asset_1h_ret * 100.0:+.2f}%"
                elif (htf_long_ok and asset.funding_hourly > self.MAX_LONG_FUNDING_HOURLY) or (
                    htf_short_ok and asset.funding_hourly < self.MIN_SHORT_FUNDING_HOURLY
                ):
                    engine_a_drop_reason = f"funding={asset.funding_hourly * 10000.0:+.2f}bps"
                else:
                    engine_a_drop_reason = f"CLV_or_bar_color(RVOL={rvol:.1f}x)"

        # ------------------------------------------------------------------
        # ENGINE B: MEAN_REVERSION_SQUEEZE (Closed-Candle RSI-14 Exhaustion)
        # ------------------------------------------------------------------
        if (
            self._enable_engine_b
            and direction is None
            and asset.day_ntl_vlm >= self.MIN_MEAN_REV_24H_VOLUME_USD
            and rvol >= self._mean_rev_min_rvol
            and vwap_zscore is not None
            and abs(vwap_zscore) >= self._mean_rev_min_vwap_z
        ):
            rsi_14 = calculate_rsi_14(closed_candles, period=14)
            reversal_dir = (
                SignalDirection.SHORT
                if vwap_zscore >= self._mean_rev_min_vwap_z
                else SignalDirection.LONG
            )
            rsi_exhaustion_ok = (
                rsi_14 is not None
                and (
                    (reversal_dir == SignalDirection.LONG and rsi_14 <= self._mean_rev_long_max_rsi)
                    or (reversal_dir == SignalDirection.SHORT and rsi_14 >= self._mean_rev_short_min_rsi)
                )
            )
            rev_clv = calculate_directional_clv(trigger_candle, reversal_dir)
            # BOLT v3.1 strict directional funding alignment (never allow stalling OI to bypass
            # negative funding on SHORT or positive funding on LONG):
            # - SHORT mean-reversion requires crowded longs (funding >= +MIN_MEAN_REV_CROWDED_FUNDING_HOURLY)
            # - LONG mean-reversion requires crowded shorts (funding <= -MIN_MEAN_REV_CROWDED_FUNDING_HOURLY)
            crowded_funding = (
                asset.funding_hourly >= self.MIN_MEAN_REV_CROWDED_FUNDING_HOURLY
                if reversal_dir == SignalDirection.SHORT
                else asset.funding_hourly <= -self.MIN_MEAN_REV_CROWDED_FUNDING_HOURLY
            )
            active_short_squeeze_unwind = (
                reversal_dir == SignalDirection.SHORT
                and asset.funding_hourly < 0.0
                and funding_rate_1h_delta is not None
                and math.isfinite(funding_rate_1h_delta)
                and funding_rate_1h_delta > 0.0
            )
            btc_ok = evaluate_btc_macro_regime(
                btc_1h_return_pct=btc_1h_return_pct,
                asset_1h_return_pct=asset_1h_ret,
                proposed_direction=reversal_dir,
            )
            if (
                rsi_exhaustion_ok
                and rev_clv is not None
                and rev_clv >= self._mean_rev_min_clv
                and crowded_funding
                and not active_short_squeeze_unwind
                and btc_ok
            ):
                direction = reversal_dir
                clv_ratio = rev_clv
                strategy_type = StrategyType.MEAN_REVERSION_SQUEEZE
                composite_score = self.compute_mean_reversion_composite_score(
                    rvol_ratio=rvol,
                    abs_vwap_zscore=abs(vwap_zscore),
                    directional_clv=rev_clv,
                    funding_hourly=asset.funding_hourly,
                    oi_delta_1h_pct=oi_delta_1h_pct,
                    reversal_direction=reversal_dir,
                    rsi_14=rsi_14,
                )
            elif (
                rsi_exhaustion_ok
                and rev_clv is not None
                and rev_clv >= self._mean_rev_min_clv
                and (not crowded_funding or active_short_squeeze_unwind)
            ):
                engine_a_drop_reason = (
                    f"mr_funding_misaligned({reversal_dir.value},fund={asset.funding_hourly * 10000.0:+.3f}bps)"
                )

        if direction is None:
            _drop(engine_a_drop_reason or f"RVOL={rvol:.2f}x")
            return None
        self._last_drop_reasons.pop(asset.coin, None)

        if (
            asset.impact_bid_px is not None
            and asset.impact_ask_px is not None
            and asset.impact_bid_px.is_finite()
            and asset.impact_ask_px.is_finite()
        ):
            spread = abs(asset.impact_ask_px - asset.impact_bid_px)
        else:
            spread = Decimal("0.0")

        sz_step = hyperliquid_size_quantum(sz_decimals=asset.sz_decimals)
        effective_oi_delta = (
            float(oi_delta_1h_pct) if oi_1h_finite else 0.0  # type: ignore[arg-type]
        )

        anomaly = MarketAnomalyDTO(
            anomaly_id=f"hl-{asset.coin.lower()}-{uuid.uuid4().hex[:10]}",
            timestamp_utc=now_utc or datetime.now(timezone.utc),
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id=asset.coin,
            asset_name_or_question=f"{asset.coin} Hyperliquid Perpetuals",
            target_token_id=None,
            no_token_id=None,
            sz_decimals=asset.sz_decimals,
            tick_size=sz_step,
            sz_decimals_or_tick=sz_step,
            current_price=current_px,
            rvol_ratio=round(rvol, 4),
            oi_delta_1h_pct=round(effective_oi_delta, 6) if oi_1h_finite else None,
            funding_rate_hourly=asset.funding_hourly,
            vwap_distance_pct=round(vwap_dist, 6),
            btc_1h_return_pct=round(btc_1h_return_pct, 6),
            atr_14=atr_14,
            hours_to_resolution=None,
            market_volume_usd=asset.day_ntl_vlm,
            neg_risk=False,
            bid_ask_spread=spread,
            proposed_direction=direction,
            spot_perp_basis_pct=(
                round(spot_perp_basis_pct, 4) if spot_perp_basis_pct is not None else None
            ),
            funding_rate_1h_delta=(
                round(funding_rate_1h_delta, 8)
                if funding_rate_1h_delta is not None and math.isfinite(funding_rate_1h_delta)
                else None
            ),
            vwap_zscore=round(vwap_zscore, 4) if vwap_zscore is not None else None,
            clv_ratio=round(clv_ratio, 4) if clv_ratio is not None else None,
            raw_clv_ratio=(
                Decimal(f"{raw_clv_val:.4f}") if raw_clv_val is not None else None
            ),
            pm_price_delta_1h=None,
            strategy_type=strategy_type,
            quant_composite_score=composite_score,
            trigger_candle_close_ts_ms=(
                trigger_candle.timestamp_close_ms
                if trigger_candle.timestamp_close_ms > 0
                else None
            ),
            daily_vwap_price=daily_vwap,
        )
        logger.info(
            "[ANOMALY] Gate 1 HYPERLIQUID match: %s strategy=%s dir=%s score=%s RVOL=%.2f OI_1h=%.2f%% "
            "VWAP_dist=%.2f%% VWAP_z=%s basis=%s%% raw_CLV=%s dir_CLV=%s",
            asset.coin,
            strategy_type.value,
            direction.value,
            composite_score,
            rvol,
            effective_oi_delta * 100.0,
            vwap_dist * 100.0,
            f"{anomaly.vwap_zscore:.2f}" if anomaly.vwap_zscore is not None else "NA",
            f"{anomaly.spot_perp_basis_pct:+.3f}" if anomaly.spot_perp_basis_pct is not None else "NA",
            f"{anomaly.raw_clv_ratio:.2f}" if anomaly.raw_clv_ratio is not None else "NA",
            f"{anomaly.clv_ratio:.2f}" if anomaly.clv_ratio is not None else "NA",
        )
        return anomaly

    def evaluate_polymarket_structural_arb(
        self,
        candidate: PolymarketCandidateDTO,
        now_utc: Optional[datetime] = None,
    ) -> Optional[MarketAnomalyDTO]:
        """
        Mode 1 (`POLY_STRUCTURAL_ARB` — $0 AI Cost):
        Detects deterministic CLOB ask arbitrage on binary Polymarket markets where
        `best_ask_yes + best_ask_no < 0.985` with top-of-book depth >= $50 on both legs.
        Bypasses Gate 2 AI completely for zero AI spend.
        """
        if self.is_polymarket_noise(candidate.question):
            return None
        if not candidate.yes_token_id or not candidate.no_token_id:
            return None
        if not math.isfinite(candidate.hours_to_resolution) or candidate.hours_to_resolution <= 0.0:
            return None
        if candidate.best_ask_yes is None or candidate.best_ask_no is None:
            return None
        if not (candidate.best_ask_yes.is_finite() and candidate.best_ask_no.is_finite()):
            return None
        if candidate.best_ask_yes <= Decimal("0") or candidate.best_ask_no <= Decimal("0"):
            return None

        combined_ask = candidate.best_ask_yes + candidate.best_ask_no
        if combined_ask >= self.MAX_PM_ARB_COMBINED_ASK:
            return None

        depth_yes = candidate.ask_depth_yes_usd or Decimal("0")
        depth_no = candidate.ask_depth_no_usd or Decimal("0")
        if not (depth_yes.is_finite() and depth_no.is_finite()):
            return None
        min_depth = min(depth_yes, depth_no)
        if min_depth < self.MIN_PM_ARB_DEPTH_USD:
            return None

        arb_edge_pct = float((Decimal("1.0") - combined_ask) * Decimal("100"))
        anomaly = MarketAnomalyDTO(
            anomaly_id=f"pm-arb-{candidate.market_id}-{uuid.uuid4().hex[:8]}",
            timestamp_utc=now_utc or datetime.now(timezone.utc),
            venue=VenueType.POLYMARKET,
            symbol_or_market_id=candidate.market_id,
            asset_name_or_question=candidate.question,
            target_token_id=candidate.yes_token_id,
            no_token_id=candidate.no_token_id,
            sz_decimals=None,
            tick_size=candidate.minimum_tick_size,
            sz_decimals_or_tick=candidate.minimum_tick_size,
            current_price=candidate.best_ask_yes,
            rvol_ratio=3.0,
            oi_delta_1h_pct=None,
            funding_rate_hourly=None,
            vwap_distance_pct=None,
            btc_1h_return_pct=None,
            atr_14=None,
            hours_to_resolution=round(candidate.hours_to_resolution, 2),
            market_volume_usd=candidate.volume_usd,
            neg_risk=candidate.neg_risk,
            bid_ask_spread=candidate.spread_yes,
            proposed_direction=SignalDirection.BUY_YES,
            pm_price_delta_1h=None,
            strategy_type=StrategyType.POLY_STRUCTURAL_ARB,
            quant_composite_score=Decimal("99.00"),
            best_ask_yes=candidate.best_ask_yes,
            best_ask_no=candidate.best_ask_no,
            arb_top_book_depth_usd=min_depth.quantize(Decimal("0.01")),
        )
        logger.info(
            "[ANOMALY] Gate 1 POLY_STRUCTURAL_ARB match: id=%s ask_yes=%s ask_no=%s sum=%s edge=%.2f%% min_depth=$%s",
            candidate.market_id,
            candidate.best_ask_yes,
            candidate.best_ask_no,
            combined_ask,
            arb_edge_pct,
            anomaly.arb_top_book_depth_usd,
        )
        return anomaly

    def evaluate_polymarket_market(
        self,
        candidate: PolymarketCandidateDTO,
        rvol_ratio: float = 2.5,
        now_utc: Optional[datetime] = None,
        pm_price_delta_1h: Optional[float] = None,
        yes_midpoint_1h_ago: Optional[float] = None,
        volume_24h_1h_ago: Optional[float] = None,
        volume_total_1h_ago: Optional[float] = None,
        volume_1h_delta: Optional[float | Decimal] = None,
        is_warmup: Optional[bool] = None,
    ) -> Optional[MarketAnomalyDTO]:
        """
        Evaluates a Polymarket market against Gate 1 Short-Horizon criteria:
        - 6 <= Hours to Resolution <= 72
        - Exclude low-signal sports/esports match markets (`vs.`, `CS2`, `Dota`, `NBA`, `NFL`, etc.)
        - Total Market Volume >= $50,000 AND Best Bid-Ask Spread <= $0.03
        - Current Implied Probability (P_market) between $0.15 and $0.85
        - Cold-start warmup (`is_warmup == True` or no 1h midpoint baseline): do NOT emit anomalies;
          store baseline snapshots and wait for 1h history just like Hyperliquid.
        - Post-Warmup Genuine 1h Odds Movement Detector:
          require (`abs(pm_price_delta_1h) >= 0.025` AND `volume_1h_delta >= $5,000`)
          OR a major odds shift `abs(pm_price_delta_1h) >= 0.050`.
        """
        if is_warmup is True:
            return None
        if self.is_polymarket_sports_noise(candidate.question):
            return None
        if not math.isfinite(candidate.hours_to_resolution):
            return None
        if not (self.MIN_PM_HOURS <= candidate.hours_to_resolution <= self.MAX_PM_HOURS):
            return None
        if not candidate.volume_usd.is_finite() or candidate.volume_usd < self.MIN_PM_VOLUME_USD:
            return None
        if not candidate.spread_yes.is_finite() or candidate.spread_yes > self.MAX_PM_SPREAD:
            return None
        if not candidate.midpoint_yes.is_finite() or not (
            self.MIN_PM_PROB <= candidate.midpoint_yes <= self.MAX_PM_PROB
        ):
            return None

        effective_price_delta_1h: Optional[float] = pm_price_delta_1h
        if effective_price_delta_1h is None and yes_midpoint_1h_ago is not None:
            if not math.isfinite(yes_midpoint_1h_ago):
                return None
            effective_price_delta_1h = round(
                float(candidate.midpoint_yes) - yes_midpoint_1h_ago, 6
            )

        # Warmup: wait for 1h history before emitting any Polymarket anomaly
        if effective_price_delta_1h is None or not math.isfinite(effective_price_delta_1h):
            return None

        abs_price_delta = abs(Decimal(str(round(effective_price_delta_1h, 6))))

        resolved_vol_1h_delta: Optional[Decimal] = None
        if volume_1h_delta is not None:
            if isinstance(volume_1h_delta, Decimal):
                if volume_1h_delta.is_finite():
                    resolved_vol_1h_delta = volume_1h_delta
            elif math.isfinite(float(volume_1h_delta)):
                resolved_vol_1h_delta = Decimal(str(round(float(volume_1h_delta), 6)))
        elif volume_total_1h_ago is not None:
            if math.isfinite(volume_total_1h_ago) and candidate.volume_usd.is_finite():
                resolved_vol_1h_delta = candidate.volume_usd - Decimal(
                    str(round(volume_total_1h_ago, 6))
                )
        elif volume_24h_1h_ago is not None:
            if math.isfinite(volume_24h_1h_ago) and candidate.volume_24h_usd.is_finite():
                resolved_vol_1h_delta = candidate.volume_24h_usd - Decimal(
                    str(round(volume_24h_1h_ago, 6))
                )

        has_major_odds_shift = (
            abs_price_delta >= self.MIN_PM_MAJOR_PRICE_SHIFT_1H
            and resolved_vol_1h_delta is not None
            and resolved_vol_1h_delta >= self.MIN_PM_MAJOR_SHIFT_VOLUME_DELTA_1H_USD
        )
        has_confirmed_odds_and_volume = (
            abs_price_delta >= self.MIN_PM_PRICE_SHIFT_1H
            and resolved_vol_1h_delta is not None
            and resolved_vol_1h_delta >= self.MIN_PM_VOLUME_DELTA_1H_USD
        )
        if not (has_major_odds_shift or has_confirmed_odds_and_volume):
            return None

        pm_score = min(
            100.0,
            55.0
            + float(abs_price_delta) * 400.0
            + min(25.0, float(resolved_vol_1h_delta or Decimal("0")) / 1000.0),
        )
        anomaly = MarketAnomalyDTO(
            anomaly_id=f"pm-{candidate.market_id}-{uuid.uuid4().hex[:10]}",
            timestamp_utc=now_utc or datetime.now(timezone.utc),
            venue=VenueType.POLYMARKET,
            symbol_or_market_id=candidate.market_id,
            asset_name_or_question=candidate.question,
            target_token_id=candidate.yes_token_id,
            no_token_id=candidate.no_token_id,
            sz_decimals=None,
            tick_size=candidate.minimum_tick_size,
            sz_decimals_or_tick=candidate.minimum_tick_size,
            current_price=candidate.midpoint_yes,
            rvol_ratio=max(rvol_ratio, 2.5),
            oi_delta_1h_pct=None,
            funding_rate_hourly=None,
            vwap_distance_pct=None,
            btc_1h_return_pct=None,
            atr_14=None,
            hours_to_resolution=round(candidate.hours_to_resolution, 2),
            market_volume_usd=candidate.volume_usd,
            neg_risk=candidate.neg_risk,
            bid_ask_spread=candidate.spread_yes,
            proposed_direction=SignalDirection.BUY_YES,
            pm_price_delta_1h=round(effective_price_delta_1h, 4),
            strategy_type=StrategyType.POLY_EVENT_SNIPER,
            quant_composite_score=Decimal(f"{pm_score:.2f}"),
        )
        logger.info(
            "[ANOMALY] Gate 1 POLYMARKET match: id=%s mid=%s spread=%s hrs=%.1f delta_1h=%+.4f vol_1h=%s",
            candidate.market_id,
            candidate.midpoint_yes,
            candidate.spread_yes,
            candidate.hours_to_resolution,
            anomaly.pm_price_delta_1h or 0.0,
            f"${resolved_vol_1h_delta:.0f}" if resolved_vol_1h_delta is not None else "NA",
        )
        return anomaly

    def evaluate_polymarket_markets(
        self,
        candidates: Sequence[PolymarketCandidateDTO],
        activity_by_mkt: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
        *,
        is_warmup: bool = False,
        now_utc: Optional[datetime] = None,
    ) -> List[MarketAnomalyDTO]:
        """Batch-evaluates Polymarket candidates, returning [] during cold-start warmup."""
        if is_warmup or not candidates:
            return []
        metrics_map = activity_by_mkt or {}
        anomalies: List[MarketAnomalyDTO] = []
        for cand in candidates:
            m = metrics_map.get(cand.market_id, {})
            anomaly = self.evaluate_polymarket_market(
                cand,
                now_utc=now_utc,
                pm_price_delta_1h=m.get("pm_price_delta_1h"),
                yes_midpoint_1h_ago=m.get("yes_midpoint_1h_ago"),
                volume_24h_1h_ago=m.get("volume_24h_1h_ago"),
                volume_total_1h_ago=m.get("volume_total_1h_ago"),
                volume_1h_delta=m.get("pm_volume_delta_1h"),
                is_warmup=False,
            )
            if anomaly is not None:
                anomalies.append(anomaly)
        return anomalies

    async def scan_hyperliquid(
        self,
        oi_deltas: Optional[Dict[str, Optional[float]]] = None,
        allow_cold_start_oi: bool = False,
        oi_metrics: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
    ) -> List[MarketAnomalyDTO]:
        self.last_hl_scanned_count = 0
        if self._hl_client is None:
            return []

        assets = await self._hl_client.fetch_meta_and_asset_ctxs()
        self.last_hl_scanned_count = len(assets)
        now_ms = int(time.time() * 1000)
        start_htf_ms = now_ms - _HTF_LOOKBACK_MS

        if oi_metrics is None:
            if oi_deltas is None:
                oi_metrics = await self._hl_client.record_oi_snapshots_and_get_metrics(
                    assets, current_epoch_ms=now_ms
                )
            else:
                oi_metrics = {
                    coin: {
                        "oi_delta_1h_pct": delta,
                        "oi_delta_15m_pct": None,
                        "funding_rate_1h_delta": None,
                    }
                    for coin, delta in oi_deltas.items()
                }

        available_deltas = [
            m.get("oi_delta_1h_pct")
            for m in oi_metrics.values()
            if m.get("oi_delta_1h_pct") is not None
        ]
        if not available_deltas and not allow_cold_start_oi:
            logger.info(
                "[INFO] Gate 1 Hyperliquid cold-start warmup: stored %d OI snapshots; waiting for 1h history.",
                len(assets),
            )
            return []

        try:
            async with self._candle_semaphore:
                btc_candles = await self._hl_client.fetch_candles(
                    coin="BTC",
                    interval="15m",
                    start_time_ms=now_ms - 2 * 3_600_000,
                    end_time_ms=now_ms,
                )
        except Exception as exc:
            logger.warning(
                "[WARN] Gate 1 Hyperliquid BTC macro candle fetch failed (aborting cycle fail-closed): %s",
                exc,
            )
            return []

        if not btc_candles:
            logger.warning(
                "[WARN] Gate 1 Hyperliquid BTC candles empty (aborting cycle fail-closed)."
            )
            return []
        btc_1h_ret = calculate_1h_return_pct(btc_candles)
        await self.fetch_btc_macro_regime(now_ms=now_ms, force=True)

        liquid_assets = sorted(
            [a for a in assets if a.day_ntl_vlm >= self.MIN_HL_24H_VOLUME_USD],
            key=lambda a: a.day_ntl_vlm,
            reverse=True,
        )
        top_liquid_coins = {
            a.coin for a in liquid_assets[: self._hl_prefilter_top_liquid_coins]
        }
        use_structure_oi_parity = (
            self._hl_require_1h_ema_trend and self._hl_donchian_breakout_bars > 0
        )
        prefilter_oi_floor = (
            min(self._min_oi_delta_1h_pct, self.MIN_PREFILTER_OI_DELTA_1H_PCT)
            if use_structure_oi_parity
            else self._min_oi_delta_1h_pct
        )

        self._last_drop_reasons.clear()
        candidates_to_fetch: List[
            tuple[HyperliquidAssetContextDTO, Optional[float], Optional[float], Optional[float]]
        ] = []
        for asset in liquid_assets:
            coin_metrics = oi_metrics.get(asset.coin, {})
            oi_delta = coin_metrics.get("oi_delta_1h_pct")
            oi_delta_15m = coin_metrics.get("oi_delta_15m_pct")
            funding_1h_delta = coin_metrics.get("funding_rate_1h_delta")
            is_top_liquid = asset.coin in top_liquid_coins
            engine_a_pre = (
                (oi_delta is not None and math.isfinite(oi_delta) and oi_delta >= prefilter_oi_floor)
                or (oi_delta is None and allow_cold_start_oi)
            ) and not (
                oi_delta_15m is not None
                and (
                    not math.isfinite(oi_delta_15m)
                    or oi_delta_15m <= self.MIN_OI_DELTA_15M_EXHAUSTION_PCT
                )
            )
            px_now = asset.mid_px if asset.mid_px > Decimal("0") else asset.mark_px
            day_move = (
                abs(float((px_now - asset.prev_day_px) / asset.prev_day_px))
                if asset.prev_day_px > Decimal("0") and px_now > Decimal("0")
                else 0.0
            )
            engine_b_pre = asset.day_ntl_vlm >= self.MIN_MEAN_REV_24H_VOLUME_USD and (
                abs(asset.funding_hourly) >= self.MIN_MEAN_REV_CROWDED_FUNDING_HOURLY
                or (
                    oi_delta is not None
                    and math.isfinite(oi_delta)
                    and oi_delta <= self.MAX_MEAN_REV_OI_DELTA_1H_PCT
                    and day_move >= 0.012
                )
            )
            if not (is_top_liquid or engine_a_pre or engine_b_pre):
                continue
            candidates_to_fetch.append((asset, oi_delta, oi_delta_15m, funding_1h_delta))

        async def _evaluate_with_semaphore(
            asset: HyperliquidAssetContextDTO,
            oi_delta: Optional[float],
            oi_delta_15m: Optional[float],
            funding_1h_delta: Optional[float],
        ) -> Optional[MarketAnomalyDTO]:
            assert self._hl_client is not None
            async with self._candle_semaphore:
                candles = await self._hl_client.fetch_candles(
                    coin=asset.coin,
                    interval="15m",
                    start_time_ms=start_htf_ms,
                    end_time_ms=now_ms,
                )
            return self.evaluate_hyperliquid_asset(
                asset=asset,
                candles_15m=candles,
                oi_delta_1h_pct=oi_delta,
                btc_1h_return_pct=btc_1h_ret,
                allow_cold_start_oi=allow_cold_start_oi,
                now_ms=now_ms,
                oi_delta_15m_pct=oi_delta_15m,
                funding_rate_1h_delta=funding_1h_delta,
            )

        raw_results = await asyncio.gather(
            *[
                _evaluate_with_semaphore(a, d1h, d15m, fd1h)
                for a, d1h, d15m, fd1h in candidates_to_fetch
            ],
            return_exceptions=True,
        )

        anomalies: List[MarketAnomalyDTO] = []
        dropped_samples: List[Dict[str, str]] = []
        for (asset, oi_d, _, _), res in zip(candidates_to_fetch, raw_results):
            if isinstance(res, BaseException):
                logger.warning(
                    "[WARN] Gate 1 candle evaluation failed for %s (continuing scan): %s",
                    asset.coin,
                    res,
                )
                if len(dropped_samples) < 3:
                    dropped_samples.append(
                        {"symbol": asset.coin, "reason": f"candle error: {type(res).__name__}"}
                    )
                continue
            if res is not None:
                anomalies.append(res)
            elif len(dropped_samples) < 3:
                specific_reason = self._last_drop_reasons.get(asset.coin)
                if specific_reason:
                    dropped_samples.append({"symbol": asset.coin, "reason": specific_reason})
                else:
                    oi_pct = (oi_d * 100.0) if (oi_d is not None and math.isfinite(oi_d)) else 0.0
                    dropped_samples.append(
                        {"symbol": asset.coin, "reason": f"quant_drop(OI_1h={oi_pct:+.1f}%)"}
                    )

        if len(dropped_samples) < 3:
            fetched_coins = {a.coin for a, _, _, _ in candidates_to_fetch}
            for asset in assets:
                if asset.coin in fetched_coins:
                    continue
                if asset.day_ntl_vlm < self.MIN_HL_24H_VOLUME_USD:
                    reason_str = f"24h vol ${float(asset.day_ntl_vlm) / 1e6:.2f}M < $2.0M"
                else:
                    reason_str = "flat OI/funding pre-filter"
                dropped_samples.append({"symbol": asset.coin, "reason": reason_str})
                if len(dropped_samples) >= 3:
                    break

        if self._telemetry_bus is not None:
            eval_cnt = len(assets)
            pass_cnt = len(anomalies)
            drop_cnt = max(0, eval_cnt - pass_cnt)
            sample_summary = "; ".join(
                f"{s['symbol']} ({s['reason']})" for s in dropped_samples[:3]
            )
            self._telemetry_bus.emit(
                venue=VenueType.HYPERLIQUID.value,
                symbol="HL_UNIVERSE",
                strategy="MULTI_REGIME",
                stage="GATE1_SCAN",
                outcome="PASS" if pass_cnt > 0 else "DROP",
                direction="NONE",
                reason=(
                    f"Scanned {eval_cnt} perps: {pass_cnt} passed, {drop_cnt} dropped"
                    + (f" | {sample_summary}" if sample_summary else "")
                ),
                metrics={
                    "evaluated_count": eval_cnt,
                    "passed_count": pass_cnt,
                    "dropped_count": drop_cnt,
                    "btc_1h_ret_pct": round(btc_1h_ret * 100.0, 3),
                    "dropped_samples": dropped_samples[:3],
                },
            )
            for anom in anomalies:
                self._telemetry_bus.emit(
                    venue=VenueType.HYPERLIQUID.value,
                    symbol=anom.symbol_or_market_id,
                    strategy=anom.strategy_type.value,
                    stage="GATE1_FILTER",
                    outcome="PASS",
                    direction=anom.proposed_direction.value,
                    reason=(
                        f"{anom.strategy_type.value} score={float(anom.quant_composite_score):.1f} "
                        f"RVOL={anom.rvol_ratio:.2f}x CLV={anom.clv_ratio or 0.0:.2f}"
                    ),
                    metrics={
                        "rvol": anom.rvol_ratio,
                        "oi_1h_pct": (
                            round(anom.oi_delta_1h_pct * 100.0, 2)
                            if anom.oi_delta_1h_pct is not None
                            else None
                        ),
                        "vwap_z": anom.vwap_zscore,
                        "clv": anom.clv_ratio,
                        "score": anom.quant_composite_score,
                    },
                    ts_utc=anom.timestamp_utc,
                )
        return anomalies

    async def scan_polymarket(
        self,
        now_ms: Optional[int] = None,
    ) -> List[MarketAnomalyDTO]:
        self.last_pm_scanned_count = 0
        if self._pm_client is None:
            return []
        candidates = await self._pm_client.discover_short_horizon_markets()
        self.last_pm_scanned_count = len(candidates)
        if not candidates:
            return []

        # Mode 1: Enrich promising non-noise candidates with CLOB top-of-book YES/NO asks for $0-AI structural arb
        if hasattr(self._pm_client, "enrich_candidates_with_arb_books"):
            try:
                non_noise_cands = [
                    c for c in candidates if not self.is_polymarket_noise(c.question)
                ]
                enriched_non_noise = await self._pm_client.enrich_candidates_with_arb_books(  # type: ignore[attr-defined]
                    non_noise_cands
                )
                enriched_by_id = {c.market_id: c for c in enriched_non_noise}
                candidates = [
                    enriched_by_id.get(c.market_id, c) for c in candidates
                ]
            except Exception as arb_exc:
                logger.debug(
                    "[INFO] Polymarket structural arb book enrichment skipped: %s",
                    arb_exc,
                )

        arb_anomalies: List[MarketAnomalyDTO] = []
        arb_market_ids: set[str] = set()
        for cand in candidates:
            arb = self.evaluate_polymarket_structural_arb(cand)
            if arb is not None:
                arb_anomalies.append(arb)
                arb_market_ids.add(cand.market_id)

        ref_now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        activity_by_mkt: Dict[str, Dict[str, Optional[float]]] = {}
        if self._pm_snapshot_repo is not None:
            snapshots = [
                PolymarketSnapshotDTO(
                    market_id=c.market_id,
                    timestamp_epoch_ms=ref_now_ms,
                    yes_midpoint=float(c.midpoint_yes),
                    volume_24h=float(c.volume_24h_usd),
                    volume_total=float(c.volume_usd),
                )
                for c in candidates
            ]
            await self._pm_snapshot_repo.insert_snapshots_bulk(snapshots)
            await self._pm_snapshot_repo.retain_recent_window(ref_now_ms)
            if hasattr(self._pm_snapshot_repo, "get_activity_metrics_1h_bulk"):
                activity_by_mkt = await self._pm_snapshot_repo.get_activity_metrics_1h_bulk(  # type: ignore[attr-defined]
                    market_states={
                        c.market_id: (
                            float(c.midpoint_yes),
                            float(c.volume_24h_usd),
                            float(c.volume_usd),
                        )
                        for c in candidates
                    },
                    current_epoch_ms=ref_now_ms,
                )
            elif hasattr(self._pm_snapshot_repo, "get_activity_metrics_1h"):
                for c in candidates:
                    activity_by_mkt[c.market_id] = (
                        await self._pm_snapshot_repo.get_activity_metrics_1h(
                            market_id=c.market_id,
                            current_yes_midpoint=float(c.midpoint_yes),
                            current_volume_24h=float(c.volume_24h_usd),
                            current_epoch_ms=ref_now_ms,
                            current_volume_total=float(c.volume_usd),
                        )
                    )
            else:
                for c in candidates:
                    snap = await self._pm_snapshot_repo.get_snapshot_1h_ago(
                        market_id=c.market_id,
                        current_epoch_ms=ref_now_ms,
                    )
                    activity_by_mkt[c.market_id] = (
                        {
                            "yes_midpoint_1h_ago": snap.yes_midpoint,
                            "volume_24h_1h_ago": snap.volume_24h,
                            "volume_total_1h_ago": snap.volume_total,
                            "pm_price_delta_1h": round(
                                float(c.midpoint_yes) - snap.yes_midpoint, 6
                            ),
                            "pm_volume_delta_1h": (
                                round(float(c.volume_usd) - snap.volume_total, 6)
                                if snap.volume_total is not None
                                else round(float(c.volume_24h_usd) - snap.volume_24h, 6)
                            ),
                        }
                        if snap is not None
                        else {
                            "yes_midpoint_1h_ago": None,
                            "volume_24h_1h_ago": None,
                            "volume_total_1h_ago": None,
                            "pm_price_delta_1h": None,
                            "pm_volume_delta_1h": None,
                        }
                    )

        has_1h_history = any(
            m.get("pm_price_delta_1h") is not None or m.get("yes_midpoint_1h_ago") is not None
            for m in activity_by_mkt.values()
        )
        if not has_1h_history:
            logger.info(
                "[INFO] Gate 1 Polymarket cold-start warmup: stored %d market snapshots; waiting for 1h history (structural arbs=%d).",
                len(candidates),
                len(arb_anomalies),
            )
            if self._telemetry_bus is not None:
                eval_cnt = len(candidates)
                pass_cnt = len(arb_anomalies)
                drop_cnt = max(0, eval_cnt - pass_cnt)
                self._telemetry_bus.emit(
                    venue=VenueType.POLYMARKET.value,
                    symbol="PM_UNIVERSE",
                    strategy="MULTI_REGIME",
                    stage="GATE1_SCAN",
                    outcome="PASS" if pass_cnt > 0 else "DROP",
                    direction="NONE",
                    reason=f"PM 1h warmup: {eval_cnt} markets snapshotted, {pass_cnt} structural arbs",
                    metrics={
                        "evaluated_count": eval_cnt,
                        "passed_count": pass_cnt,
                        "dropped_count": drop_cnt,
                        "warmup": True,
                    },
                )
                for anom in arb_anomalies:
                    self._telemetry_bus.emit(
                        venue=VenueType.POLYMARKET.value,
                        symbol=anom.symbol_or_market_id,
                        strategy=anom.strategy_type.value,
                        stage="GATE1_FILTER",
                        outcome="PASS",
                        direction=anom.proposed_direction.value,
                        reason=f"Structural arb ask_yes={anom.best_ask_yes} ask_no={anom.best_ask_no}",
                        metrics={
                            "score": anom.quant_composite_score,
                            "hours_to_res": anom.hours_to_resolution,
                        },
                        ts_utc=anom.timestamp_utc,
                    )
            return arb_anomalies

        event_candidates = [c for c in candidates if c.market_id not in arb_market_ids]
        event_anomalies = self.evaluate_polymarket_markets(
            candidates=event_candidates,
            activity_by_mkt=activity_by_mkt,
            is_warmup=False,
        )
        matched = arb_anomalies + event_anomalies
        if self._telemetry_bus is not None:
            matched_ids = {a.symbol_or_market_id for a in matched}
            pm_dropped_samples: List[Dict[str, str]] = []
            for cand in candidates:
                if cand.market_id in matched_ids:
                    continue
                if self.is_polymarket_noise(cand.question):
                    r_txt = "sports/vanity filter"
                elif cand.spread_yes > self.MAX_PM_SPREAD:
                    r_txt = f"wide spread {cand.spread_yes}"
                else:
                    r_txt = "below 1h odds/volume delta"
                pm_dropped_samples.append({"symbol": cand.market_id[:24], "reason": r_txt})
                if len(pm_dropped_samples) >= 3:
                    break
            eval_cnt = len(candidates)
            pass_cnt = len(matched)
            drop_cnt = max(0, eval_cnt - pass_cnt)
            self._telemetry_bus.emit(
                venue=VenueType.POLYMARKET.value,
                symbol="PM_UNIVERSE",
                strategy="MULTI_REGIME",
                stage="GATE1_SCAN",
                outcome="PASS" if pass_cnt > 0 else "DROP",
                direction="NONE",
                reason=f"Scanned {eval_cnt} PM markets: {pass_cnt} passed, {drop_cnt} dropped",
                metrics={
                    "evaluated_count": eval_cnt,
                    "passed_count": pass_cnt,
                    "dropped_count": drop_cnt,
                    "dropped_samples": pm_dropped_samples[:3],
                },
            )
            for anom in matched:
                self._telemetry_bus.emit(
                    venue=VenueType.POLYMARKET.value,
                    symbol=anom.symbol_or_market_id,
                    strategy=anom.strategy_type.value,
                    stage="GATE1_FILTER",
                    outcome="PASS",
                    direction=anom.proposed_direction.value,
                    reason=(
                        f"{anom.strategy_type.value} score={float(anom.quant_composite_score):.1f} "
                        f"1h_shift={anom.pm_price_delta_1h or 0.0:+.3f}"
                    ),
                    metrics={
                        "pm_price_delta_1h": anom.pm_price_delta_1h,
                        "hours_to_res": anom.hours_to_resolution,
                        "score": anom.quant_composite_score,
                    },
                    ts_utc=anom.timestamp_utc,
                )
        return matched
