import json
import logging
import math
import time
import urllib.request
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from dashboard.api.schemas import CandlePoint, PositionCandlesResponse

logger = logging.getLogger("bolt.dashboard.candles")

ALLOWED_INTERVAL_MS: Dict[str, int] = {
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
}

# Matches BOLT v3.1 Calibrated Early-Lock Stage 1 / Stage 2 Ratchet & Partial-TP1
_ENGINE_A_STEP1_R = 0.95
_ENGINE_A_STEP2_R = 1.60
_ENGINE_B_STEP1_R = 0.95
_ENGINE_B_STEP2_R = 1.35
_PARTIAL_TP1_TRIGGER_R = 1.00
_DEFAULT_ATR_SL_MULT = 2.4


def _safe_f(val: Any, default: float = 0.0) -> float:
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


def fetch_hl_candle_snapshot_http(
    hl_info_url: str,
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    timeout_sec: float = 6.0,
) -> List[Dict[str, Any]]:
    """
    On-demand read-only POST to Hyperliquid public Info API (`candleSnapshot`) using
    Python stdlib `urllib.request` so the 192m dashboard sidecar needs zero extra deps.
    """
    payload = json.dumps(
        {
            "type": "candleSnapshot",
            "req": {
                "coin": symbol,
                "interval": interval,
                "startTime": int(start_ms),
                "endTime": int(end_ms),
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        hl_info_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "BOLT-Telemetry-Dashboard/2.2",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def parse_hl_candles(raw_rows: List[Dict[str, Any]], limit: int) -> List[CandlePoint]:
    points: List[CandlePoint] = []
    for row in raw_rows:
        t_val = int(_safe_f(row.get("t") or row.get("T"), 0))
        o_val = _safe_f(row.get("o"), 0.0)
        h_val = _safe_f(row.get("h"), 0.0)
        l_val = _safe_f(row.get("l"), 0.0)
        c_val = _safe_f(row.get("c"), 0.0)
        v_val = _safe_f(row.get("v"), 0.0)
        if t_val > 0 and o_val > 0.0 and h_val > 0.0 and l_val > 0.0 and c_val > 0.0:
            points.append(
                CandlePoint(
                    t=t_val,
                    o=o_val,
                    h=h_val,
                    l=l_val,
                    c=c_val,
                    v=max(0.0, v_val),
                )
            )
    points.sort(key=lambda p: p.t)
    return points[-max(1, limit) :]


def compute_ratchet_levels(
    *,
    venue: str,
    direction: str,
    strategy: str,
    entry_price: float,
    stop_loss_price: float,
    initial_stop_loss_price: Optional[float],
    initial_atr_14: Optional[float],
) -> Tuple[float, Optional[float], Optional[float], Optional[float], Optional[float]]:
    """
    Computes `(resolved_initial_sl, ratchet_step1_price, ratchet_step2_price, step1_r, step2_r)`
    representing the exact +1.25R/+1.60R (Engine A) or +1.00R/+1.35R (Engine B) trigger
    prices overlaid on the on-demand position chart.
    """
    if venue != "HYPERLIQUID" or entry_price <= 0.0:
        init_sl = initial_stop_loss_price if (initial_stop_loss_price and initial_stop_loss_price > 0) else stop_loss_price
        return init_sl, None, None, None, None

    is_long = direction.upper() == "LONG"
    init_sl: float
    if initial_stop_loss_price is not None and initial_stop_loss_price > 0.0:
        init_sl = initial_stop_loss_price
    elif initial_atr_14 is not None and initial_atr_14 > 0.0:
        delta = _DEFAULT_ATR_SL_MULT * initial_atr_14
        init_sl = (entry_price - delta) if is_long else (entry_price + delta)
    else:
        init_sl = stop_loss_price

    r_dist = abs(entry_price - init_sl)
    if r_dist <= 1e-12:
        return init_sl, None, None, None, None

    is_mr = strategy.upper() == "MEAN_REVERSION_SQUEEZE"
    step1_r = _ENGINE_B_STEP1_R if is_mr else _ENGINE_A_STEP1_R
    step2_r = _ENGINE_B_STEP2_R if is_mr else _ENGINE_A_STEP2_R

    if is_long:
        step1_px = entry_price + (step1_r * r_dist)
        step2_px = entry_price + (step2_r * r_dist)
    else:
        step1_px = max(0.0, entry_price - (step1_r * r_dist))
        step2_px = max(0.0, entry_price - (step2_r * r_dist))

    return init_sl, round(step1_px, 8), round(step2_px, 8), step1_r, step2_r


class PositionCandleCache:
    """
    Bounded in-memory TTL LRU cache (30s TTL, max 10 entries) for on-demand
    Hyperliquid position candle snapshots. Zero disk writes, zero background polling.
    """

    def __init__(
        self,
        hl_info_url: str,
        *,
        ttl_sec: float = 30.0,
        max_entries: int = 10,
        fetch_fn: Optional[Callable[[str, str, int, int], List[Dict[str, Any]]]] = None,
    ) -> None:
        self._hl_info_url = hl_info_url
        self._ttl_sec = max(1.0, float(ttl_sec))
        self._max_entries = max(1, int(max_entries))
        self._fetch_fn = fetch_fn
        self._cache: OrderedDict[Tuple[str, str, int], Tuple[float, List[CandlePoint]]] = OrderedDict()

    def clear(self) -> None:
        self._cache.clear()

    def build_position_candles(
        self,
        pos: Dict[str, Any],
        pm_points: Optional[List[CandlePoint]] = None,
        *,
        interval: str = "15m",
        limit: int = 60,
        now_mono: Optional[float] = None,
    ) -> PositionCandlesResponse:
        if interval not in ALLOWED_INTERVAL_MS:
            raise ValueError(f"Unsupported interval '{interval}'. Allowed: 5m, 15m, 1h")
        clamped_limit = max(10, min(120, int(limit)))

        venue = str(pos["venue"])
        symbol = str(pos["symbol"])
        direction = str(pos["direction"])
        strategy = str(pos["strategy"])
        entry_px = _safe_f(pos["entry_price"])
        sl_px = _safe_f(pos["stop_loss_price"])
        tp_px = _safe_f(pos["take_profit_price"])
        init_sl_opt = pos.get("initial_stop_loss_price")
        init_atr_opt = pos.get("initial_atr_14")
        ratchet_stage = int(pos.get("ratchet_stage") or 0)
        partial_tp_taken = bool(pos.get("partial_tp_taken", False))
        partial_tp_eligible = bool(pos.get("partial_tp_eligible", False))
        realized_partial_pnl = _safe_f(pos.get("realized_partial_pnl_usd"), 0.0)
        runner_peak_opt = pos.get("runner_peak_price")
        runner_peak_px = float(runner_peak_opt) if runner_peak_opt is not None else None
        exec_order_type = str(pos.get("execution_order_type") or "TAKER_FALLBACK")

        init_sl, step1_px, step2_px, step1_r, step2_r = compute_ratchet_levels(
            venue=venue,
            direction=direction,
            strategy=strategy,
            entry_price=entry_px,
            stop_loss_price=sl_px,
            initial_stop_loss_price=float(init_sl_opt) if init_sl_opt is not None else None,
            initial_atr_14=float(init_atr_opt) if init_atr_opt is not None else None,
        )
        r_dist = abs(entry_px - init_sl)
        tp1_partial_px: Optional[float] = None
        if venue == "HYPERLIQUID" and r_dist > 1e-12 and (partial_tp_eligible or partial_tp_taken):
            is_long = direction.upper() == "LONG"
            tp1_partial_px = round(
                (entry_px + _PARTIAL_TP1_TRIGGER_R * r_dist)
                if is_long
                else max(0.0, entry_px - _PARTIAL_TP1_TRIGGER_R * r_dist),
                8,
            )

        if venue != "HYPERLIQUID":
            return PositionCandlesResponse(
                order_id=str(pos["order_id"]),
                venue=venue,
                symbol=symbol,
                direction=direction,
                strategy=strategy,
                chart_mode="BINARY_BRACKET",
                interval=interval,
                cached=False,
                entry_price=entry_px,
                stop_loss_price=sl_px,
                initial_stop_loss_price=init_sl,
                take_profit_price=tp_px,
                ratchet_step1_price=None,
                ratchet_step2_price=None,
                ratchet_step1_trigger_r=None,
                ratchet_step2_trigger_r=None,
                ratchet_stage=ratchet_stage,
                opened_at_utc=str(pos.get("opened_at_utc") or ""),
                candles=(pm_points or [])[-clamped_limit:],
            )

        t_mono = now_mono if now_mono is not None else time.monotonic()
        cache_key = (symbol, interval, clamped_limit)
        cached_entry = self._cache.get(cache_key)
        if cached_entry is not None:
            expires_at, cached_candles = cached_entry
            if t_mono < expires_at:
                self._cache.move_to_end(cache_key)
                return PositionCandlesResponse(
                    order_id=str(pos["order_id"]),
                    venue=venue,
                    symbol=symbol,
                    direction=direction,
                    strategy=strategy,
                    chart_mode="CANDLES",
                    interval=interval,
                    cached=True,
                    entry_price=entry_px,
                    stop_loss_price=sl_px,
                    initial_stop_loss_price=init_sl,
                    take_profit_price=tp_px,
                    ratchet_step1_price=step1_px,
                    ratchet_step2_price=step2_px,
                    ratchet_step1_trigger_r=step1_r,
                    ratchet_step2_trigger_r=step2_r,
                    ratchet_stage=ratchet_stage,
                    partial_tp_taken=partial_tp_taken,
                    partial_tp_eligible=partial_tp_eligible,
                    realized_partial_pnl_usd=round(realized_partial_pnl, 4),
                    runner_peak_price=runner_peak_px,
                    tp1_partial_price=tp1_partial_px,
                    execution_order_type=exec_order_type,
                    opened_at_utc=str(pos.get("opened_at_utc") or ""),
                    candles=cached_candles,
                )
            self._cache.pop(cache_key, None)

        end_ms = int(time.time() * 1000)
        bar_ms = ALLOWED_INTERVAL_MS[interval]
        start_ms = max(0, end_ms - (clamped_limit + 4) * bar_ms)
        candles: List[CandlePoint] = []
        try:
            if self._fetch_fn is not None:
                raw_rows = self._fetch_fn(symbol, interval, start_ms, end_ms)
            else:
                raw_rows = fetch_hl_candle_snapshot_http(
                    self._hl_info_url, symbol, interval, start_ms, end_ms
                )
            candles = parse_hl_candles(raw_rows, clamped_limit)
            if candles:
                self._cache[cache_key] = (t_mono + self._ttl_sec, candles)
                self._cache.move_to_end(cache_key)
                while len(self._cache) > self._max_entries:
                    self._cache.popitem(last=False)
        except Exception as exc:
            logger.warning(
                "[WARN] On-demand HL candleSnapshot failed for %s (%s): %s",
                symbol,
                interval,
                exc,
            )

        return PositionCandlesResponse(
            order_id=str(pos["order_id"]),
            venue=venue,
            symbol=symbol,
            direction=direction,
            strategy=strategy,
            chart_mode="CANDLES",
            interval=interval,
            cached=False,
            entry_price=entry_px,
            stop_loss_price=sl_px,
            initial_stop_loss_price=init_sl,
            take_profit_price=tp_px,
            ratchet_step1_price=step1_px,
            ratchet_step2_price=step2_px,
            ratchet_step1_trigger_r=step1_r,
            ratchet_step2_trigger_r=step2_r,
            ratchet_stage=ratchet_stage,
            partial_tp_taken=partial_tp_taken,
            partial_tp_eligible=partial_tp_eligible,
            realized_partial_pnl_usd=round(realized_partial_pnl, 4),
            runner_peak_price=runner_peak_px,
            tp1_partial_price=tp1_partial_px,
            execution_order_type=exec_order_type,
            opened_at_utc=str(pos.get("opened_at_utc") or ""),
            candles=candles,
        )
