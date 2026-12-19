import logging
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Callable, Coroutine, Dict, List, Optional, Sequence

from src.config.settings import Settings
from src.domain.dtos import (
    AIVerificationResultDTO,
    AccountLedgerDTO,
    ApprovedOrderDTO,
    BrierTrackingDTO,
    MarketAnomalyDTO,
    TradeRecordDTO,
)
from src.domain.enums import (
    ExecutionMode,
    OrderStatus,
    SignalDirection,
    StrategyType,
    VenueType,
)
from src.domain.interfaces import (
    AIVerificationRepositoryProtocol,
    AccountLedgerRepositoryProtocol,
    AnomalyRepositoryProtocol,
    BrierRepositoryProtocol,
    HyperliquidVenueAdapter,
    PendingApprovalRepositoryProtocol,
    PolymarketVenueAdapter,
    TelemetryEventBusProtocol,
    TradeRepositoryProtocol,
)
from src.domain.precision import (
    round_hyperliquid_price,
    round_polymarket_price,
    safe_decimal,
)
from src.use_cases.gate1_quant_filter import Gate1QuantFilter
from src.use_cases.gate3_risk_engine import Gate3RiskEngine

logger = logging.getLogger(__name__)

_USD_PRECISION = Decimal("0.000001")
SEMI_AUTO_MAX_PRICE_DRIFT_PCT = Decimal("0.015")


class PortfolioManager:
    """
    Manages the 4-Layer Pre-Gate-2 Cost & Margin Shield, atomic trade lifecycle,
    6-decimal dynamic account_ledger updates, taker fee & round-trip slippage accounting,
    MFE/MAE excursion tracking, virtual & live exchange reconciliation, live emergency
    order cancellation & flattening, SEMI_AUTO re-validation, and Brier Score calibration.
    """

    def __init__(
        self,
        settings: Settings,
        trade_repo: TradeRepositoryProtocol,
        brier_repo: Optional[BrierRepositoryProtocol] = None,
        ledger_repo: Optional[AccountLedgerRepositoryProtocol] = None,
        anomaly_repo: Optional[AnomalyRepositoryProtocol] = None,
        verification_repo: Optional[AIVerificationRepositoryProtocol] = None,
        pending_approval_repo: Optional[PendingApprovalRepositoryProtocol] = None,
        hyperliquid_client: Optional[HyperliquidVenueAdapter] = None,
        polymarket_client: Optional[PolymarketVenueAdapter] = None,
        on_alert: Optional[Callable[[str], Coroutine[Any, Any, Any]]] = None,
        on_trade_opened: Optional[
            Callable[
                [
                    TradeRecordDTO,
                    Optional[MarketAnomalyDTO],
                    Optional[AIVerificationResultDTO],
                    Optional[AccountLedgerDTO],
                ],
                Coroutine[Any, Any, Any],
            ]
        ] = None,
        on_trade_closed: Optional[
            Callable[
                [TradeRecordDTO, Optional[AccountLedgerDTO], Optional[float]],
                Coroutine[Any, Any, Any],
            ]
        ] = None,
        telemetry_bus: Optional[TelemetryEventBusProtocol] = None,
    ) -> None:
        self._settings = settings
        self._trade_repo = trade_repo
        self._brier_repo = brier_repo
        self._ledger_repo = ledger_repo
        self._anomaly_repo = anomaly_repo
        self._verification_repo = verification_repo
        self._pending_approval_repo = pending_approval_repo
        self._hl_client = hyperliquid_client
        self._pm_client = polymarket_client
        self._on_alert = on_alert
        self._on_trade_opened = on_trade_opened
        self._on_trade_closed = on_trade_closed
        self._telemetry_bus = telemetry_bus

    def _emit_shield_event(
        self,
        anomaly: MarketAnomalyDTO,
        outcome: str,
        reason: str,
        ref_now: datetime,
        extra_metrics: Optional[Dict[str, Any]] = None,
    ) -> None:
        if self._telemetry_bus is None:
            return
        metrics: Dict[str, Any] = {
            "rvol": anomaly.rvol_ratio,
            "score": anomaly.quant_composite_score,
        }
        if extra_metrics:
            metrics.update(extra_metrics)
        self._telemetry_bus.emit(
            venue=anomaly.venue.value,
            symbol=anomaly.symbol_or_market_id,
            strategy=anomaly.strategy_type.value,
            stage="SHIELD",
            outcome=outcome,
            direction=anomaly.proposed_direction.value,
            reason=reason,
            metrics=metrics,
            ts_utc=ref_now,
        )

    def set_alert_handler(
        self,
        handler: Optional[Callable[[str], Coroutine[Any, Any, Any]]],
    ) -> None:
        self._on_alert = handler

    def set_trade_notification_handlers(
        self,
        on_trade_opened: Optional[
            Callable[
                [
                    TradeRecordDTO,
                    Optional[MarketAnomalyDTO],
                    Optional[AIVerificationResultDTO],
                    Optional[AccountLedgerDTO],
                ],
                Coroutine[Any, Any, Any],
            ]
        ] = None,
        on_trade_closed: Optional[
            Callable[
                [TradeRecordDTO, Optional[AccountLedgerDTO], Optional[float]],
                Coroutine[Any, Any, Any],
            ]
        ] = None,
    ) -> None:
        self._on_trade_opened = on_trade_opened
        self._on_trade_closed = on_trade_closed

    async def _emit_alert(self, message: str) -> None:
        if self._on_alert is None:
            return
        try:
            await self._on_alert(message)
        except Exception as exc:
            logger.warning("[WARN] Alert dispatch failed: %s", exc)

    async def _emit_trade_opened(
        self,
        trade: TradeRecordDTO,
        anomaly: Optional[MarketAnomalyDTO],
        verification: Optional[AIVerificationResultDTO],
        ledger: Optional[AccountLedgerDTO],
    ) -> None:
        if self._on_trade_opened is None:
            return
        try:
            await self._on_trade_opened(trade, anomaly, verification, ledger)
        except Exception as exc:
            logger.warning("[WARN] Trade-opened notification dispatch failed: %s", exc)

    async def _emit_trade_closed(
        self,
        trade: TradeRecordDTO,
        ledger: Optional[AccountLedgerDTO],
        mean_brier: Optional[float],
    ) -> None:
        if self._on_trade_closed is None:
            return
        try:
            await self._on_trade_closed(trade, ledger, mean_brier)
        except Exception as exc:
            logger.warning("[WARN] Trade-closed notification dispatch failed: %s", exc)

    def _get_shared_sqlite_client(self) -> Optional[Any]:
        trade_client = getattr(self._trade_repo, "client", None)
        ledger_client = getattr(self._ledger_repo, "client", None) if self._ledger_repo else None
        if trade_client is not None and (ledger_client is None or trade_client is ledger_client):
            return trade_client
        return None

    async def _persist_remaining_filled_units(
        self,
        trade: TradeRecordDTO,
        remaining_units: Decimal,
    ) -> None:
        if hasattr(self._trade_repo, "update_filled_units"):
            await self._trade_repo.update_filled_units(trade.order_id, remaining_units)
        else:
            await self._trade_repo.create_trade(
                trade.model_copy(update={"filled_units": remaining_units})
            )

    EXTREME_BREAKOUT_MIN_RVOL: Decimal = Decimal("3.2")
    EXTREME_BREAKOUT_MIN_ABS_OI_DELTA_1H: Decimal = Decimal("0.05")

    @classmethod
    def is_extreme_hyperliquid_breakout(cls, anomaly: MarketAnomalyDTO) -> bool:
        """
        Identifies high-conviction Hyperliquid breakouts eligible to bypass the routine
        per-symbol cooldown, hourly pacing cap, and access reserved daily AI slots:
        - venue == VenueType.HYPERLIQUID
        - rvol_ratio >= 3.2
        - abs(oi_delta_1h_pct) >= 0.05
        """
        if anomaly.venue != VenueType.HYPERLIQUID:
            return False
        if anomaly.oi_delta_1h_pct is None or not math.isfinite(anomaly.oi_delta_1h_pct):
            return False
        if not math.isfinite(anomaly.rvol_ratio):
            return False
        return (
            Decimal(str(anomaly.rvol_ratio)) >= cls.EXTREME_BREAKOUT_MIN_RVOL
            and abs(Decimal(str(anomaly.oi_delta_1h_pct)))
            >= cls.EXTREME_BREAKOUT_MIN_ABS_OI_DELTA_1H
        )

    @staticmethod
    def compute_candidate_priority_score(anomaly: MarketAnomalyDTO) -> float:
        """
        Normalized Layer 3 ranking score preventing Polymarket from starving Hyperliquid:
        - HYPERLIQUID: `rvol_ratio * (abs(oi_delta_1h_pct) * 100.0)` (or `rvol_ratio` if OI is None).
        - POLYMARKET: spread tightness * log10(volume_usd) * urgency (`sqrt(72 / hours_left)`).
        """
        if anomaly.venue == VenueType.POLYMARKET:
            spread_f = max(0.0, float(anomaly.bid_ask_spread))
            tightness = max(0.005, 0.04 - spread_f) / 0.04
            vol_f = float(anomaly.market_volume_usd or Decimal("25000"))
            vol_factor = math.log10(max(10.0, vol_f))
            hrs = max(6.0, float(anomaly.hours_to_resolution or 36.0))
            urgency = math.sqrt(72.0 / hrs)
            return tightness * vol_factor * urgency

        oi_pct_points = (
            abs(anomaly.oi_delta_1h_pct) * 100.0
            if anomaly.oi_delta_1h_pct is not None and anomaly.oi_delta_1h_pct != 0.0
            else 1.0
        )
        return float(anomaly.rvol_ratio) * float(oi_pct_points)

    async def filter_anomalies_pre_gate2(
        self,
        anomalies: Sequence[MarketAnomalyDTO],
        risk_engine: Optional[Gate3RiskEngine] = None,
        now_utc: Optional[datetime] = None,
    ) -> List[MarketAnomalyDTO]:
        """
        Enforces the 4-Layer Pre-Gate-2 Cost & Margin Shield in pure Python ($0 cost)
        before ANY Gate 1 anomaly is allowed to invoke Gate 2 AI models:
        1. Layer 1 — Circuit Breaker, Max Concurrent Slots, Duplicate Symbol, 70/30 Venue Cap & Margin Guard
        2. Layer 2 — Per-Symbol Cooldown (ANOMALY_COOLDOWN_MINUTES = 180)
        3. Layer 3 — Normalized Top-K Ranking per Scan Cycle (MAX_GATE2_CALLS_PER_SCAN = 2)
        4. Layer 4 — Hard Daily AI Budget Cap (MAX_DAILY_AI_CALLS = 12, counting failed attempts)
        """
        if not anomalies:
            return []

        ref_now = now_utc or datetime.now(timezone.utc)

        # Layer 1: Margin, Position Slots, Pending SEMI_AUTO Slots, Duplicate Symbol & Circuit Breaker
        open_trades = await self._trade_repo.list_open_trades()
        active_pending = (
            await self._pending_approval_repo.list_active_pending(now_utc=ref_now)
            if self._pending_approval_repo is not None
            else []
        )

        cb_active = False
        if risk_engine is not None:
            cb_state = await risk_engine.check_circuit_breaker(now_utc=ref_now)
            cb_active = cb_state.is_active

        if (
            cb_active
            or (len(open_trades) + len(active_pending))
            >= self._settings.max_concurrent_open_positions
        ):
            logger.info(
                "[INFO] Pre-Gate-2 Shield: Skipping AI call (position slots full or circuit breaker active)."
            )
            drop_reason = (
                "Circuit breaker active"
                if cb_active
                else f"Open slots full ({len(open_trades) + len(active_pending)}/{self._settings.max_concurrent_open_positions})"
            )
            for anom in anomalies:
                self._emit_shield_event(anom, "DROP", drop_reason, ref_now)
            return []

        avail_margin: Optional[Decimal] = None
        equity_usd: Optional[Decimal] = None
        if self._ledger_repo is not None:
            ledger = await self._ledger_repo.get_ledger(
                default_initial_equity_usd=self._settings.paper_initial_equity_usd
            )
            avail_margin = ledger.available_margin_usd
            equity_usd = ledger.equity_usd

        open_keys = {(t.venue, t.symbol_or_market_id) for t in open_trades}
        for p in active_pending:
            open_keys.add((p.order.venue, p.order.symbol_or_market_id))

        open_pm_themes: set[str] = set()
        for t in open_trades:
            if t.venue == VenueType.POLYMARKET:
                open_pm_themes.add(
                    t.macro_theme
                    or Gate3RiskEngine.extract_polymarket_macro_theme(
                        "", t.symbol_or_market_id
                    )
                )
        for p in active_pending:
            if p.order.venue == VenueType.POLYMARKET:
                open_pm_themes.add(
                    p.order.macro_theme
                    or Gate3RiskEngine.extract_polymarket_macro_theme(
                        p.anomaly.asset_name_or_question,
                        p.order.symbol_or_market_id,
                    )
                )

        margin_eligible: List[MarketAnomalyDTO] = []
        for anom in anomalies:
            if (
                anom.venue == VenueType.POLYMARKET
                and not self._settings.enable_polymarket
            ):
                self._emit_shield_event(
                    anom, "DROP", "Polymarket disabled via ENABLE_POLYMARKET=false", ref_now
                )
                continue
            if (anom.venue, anom.symbol_or_market_id) in open_keys:
                logger.info(
                    "[INFO] Pre-Gate-2 Shield: Skipping %s (position/approval already active on %s).",
                    anom.symbol_or_market_id,
                    anom.venue.value,
                )
                self._emit_shield_event(anom, "DROP", "Position or pending approval already open", ref_now)
                continue
            if (
                self._settings.symbol_sl_cooldown_hours > 0
                and hasattr(self._trade_repo, "get_last_stop_loss_closed_at")
            ):
                last_sl_dt = await self._trade_repo.get_last_stop_loss_closed_at(
                    anom.symbol_or_market_id
                )
                if last_sl_dt is not None:
                    elapsed_sl = ref_now - last_sl_dt
                    if elapsed_sl < timedelta(hours=self._settings.symbol_sl_cooldown_hours):
                        logger.info(
                            "[INFO] Pre-Gate-2 Shield: Skipping %s (SL_WHIPSAW_COOLDOWN: last CLOSED_SL %.1fh ago < %dh).",
                            anom.symbol_or_market_id,
                            elapsed_sl.total_seconds() / 3600.0,
                            self._settings.symbol_sl_cooldown_hours,
                        )
                        self._emit_shield_event(
                            anom,
                            "DROP",
                            f"SL_WHIPSAW_COOLDOWN ({elapsed_sl.total_seconds() / 3600.0:.1f}h < {self._settings.symbol_sl_cooldown_hours}h)",
                            ref_now,
                        )
                        continue
            if anom.venue == VenueType.HYPERLIQUID:
                if (
                    anom.atr_14 is not None
                    and anom.atr_14.is_finite()
                    and anom.atr_14 > Decimal("0")
                    and anom.current_price.is_finite()
                    and anom.current_price > Decimal("0")
                ):
                    est_sl_dist = self._settings.hl_sl_atr_multiplier * anom.atr_14
                    sl_ok, _sl_code, sl_reason = Gate3RiskEngine.check_hyperliquid_sl_distance_bounds(
                        entry_price=anom.current_price,
                        sl_distance=est_sl_dist,
                        min_sl_distance_pct=self._settings.hl_min_sl_distance_pct,
                        max_sl_distance_pct=self._settings.hl_max_sl_distance_pct,
                    )
                    if not sl_ok:
                        logger.info(
                            "[INFO] Pre-Gate-2 Shield: Skipping Hyperliquid %s (%s).",
                            anom.symbol_or_market_id,
                            sl_reason,
                        )
                        self._emit_shield_event(anom, "DROP", sl_reason, ref_now)
                        continue
            if anom.venue == VenueType.POLYMARKET:
                if Gate1QuantFilter.is_polymarket_noise(anom.asset_name_or_question):
                    logger.info(
                        "[INFO] Pre-Gate-2 Shield: Skipping Polymarket %s (entertainment/sports/vanity blacklist).",
                        anom.symbol_or_market_id,
                    )
                    self._emit_shield_event(
                        anom, "DROP", "Polymarket entertainment/sports/vanity blacklist", ref_now
                    )
                    continue
                if anom.strategy_type != StrategyType.POLY_STRUCTURAL_ARB:
                    pm_entry_px = (
                        (Decimal("1") - anom.current_price)
                        if anom.proposed_direction == SignalDirection.BUY_NO
                        else anom.current_price
                    )
                    ok_pm, pm_reason = Gate3RiskEngine.check_polymarket_entry_and_rr_sanity(
                        entry_price=pm_entry_px,
                        tick_size=anom.tick_size,
                        max_entry_price=self._settings.pm_max_entry_price,
                        min_rr_ratio=self._settings.pm_min_rr_ratio,
                    )
                    if not ok_pm:
                        logger.info(
                            "[INFO] Pre-Gate-2 Shield: Skipping Polymarket %s (%s).",
                            anom.symbol_or_market_id,
                            pm_reason,
                        )
                        self._emit_shield_event(anom, "DROP", pm_reason, ref_now)
                        continue
                pm_theme = Gate3RiskEngine.extract_polymarket_macro_theme(
                    anom.asset_name_or_question,
                    anom.symbol_or_market_id,
                )
                if pm_theme in open_pm_themes:
                    logger.info(
                        "[INFO] Pre-Gate-2 Shield: Skipping Polymarket %s (same-theme lock active: %s).",
                        anom.symbol_or_market_id,
                        pm_theme,
                    )
                    self._emit_shield_event(
                        anom,
                        "DROP",
                        f"Same-theme Polymarket lock active ({pm_theme})",
                        ref_now,
                    )
                    continue
            if avail_margin is not None:
                min_req = (
                    self._settings.hl_min_order_usd
                    if anom.venue == VenueType.HYPERLIQUID
                    else Gate3RiskEngine.POLYMARKET_MIN_ORDER_USD
                )
                if avail_margin < min_req:
                    self._emit_shield_event(
                        anom, "DROP", f"Insufficient margin (${avail_margin:.2f} < ${min_req:.2f})", ref_now
                    )
                    continue
            if equity_usd is not None and equity_usd > Decimal("0"):
                alloc_pct = (
                    risk_engine.get_venue_allocation_pct(anom.venue)
                    if risk_engine is not None
                    else Decimal(
                        str(
                            self._settings.effective_hyperliquid_allocation_pct
                            if anom.venue == VenueType.HYPERLIQUID
                            else self._settings.effective_polymarket_allocation_pct
                        )
                    )
                )
                venue_locked = Gate3RiskEngine.compute_venue_locked_margin_usd(
                    anom.venue, open_trades
                )
                for pending_item in active_pending:
                    if pending_item.order.venue == anom.venue:
                        venue_locked += self.compute_locked_margin_usd(
                            pending_item.order.venue,
                            pending_item.order.position_size_usd,
                        )
                venue_remaining = (equity_usd * alloc_pct) - venue_locked
                min_venue_margin = (
                    (self._settings.hl_min_order_usd / Gate3RiskEngine.MAX_LEVERAGE_MULTIPLIER)
                    if anom.venue == VenueType.HYPERLIQUID
                    else Gate3RiskEngine.POLYMARKET_MIN_ORDER_USD
                )
                if venue_remaining < min_venue_margin:
                    self._emit_shield_event(
                        anom, "DROP", f"Venue allocation cap reached (rem=${venue_remaining:.2f})", ref_now
                    )
                    continue
            margin_eligible.append(anom)

        if not margin_eligible:
            logger.info(
                "[INFO] Pre-Gate-2 Shield: Skipping AI call (insufficient margin, venue cap, or duplicate open symbols)."
            )
            return []

        # Layer 2: Per-Symbol Cooldown (90m routine; hard 30m + same-candle lock even on extreme breakouts!)
        routine_cooldown_min = float(self._settings.anomaly_cooldown_minutes)
        extreme_min_cooldown_min = float(self._settings.extreme_breakout_min_cooldown_minutes)
        cooldown_cutoff_iso = (
            ref_now - timedelta(minutes=self._settings.anomaly_cooldown_minutes)
        ).isoformat()
        cooldown_passed: List[MarketAnomalyDTO] = []
        seen_keys: set[tuple[VenueType, str]] = set()

        for anom in margin_eligible:
            key = (anom.venue, anom.symbol_or_market_id)
            if key in seen_keys:
                self._emit_shield_event(anom, "DROP", "Duplicate candidate in scan batch", ref_now)
                continue
            if self._anomaly_repo is not None:
                if hasattr(self._anomaly_repo, "get_last_gate2_evaluation_meta"):
                    last_meta = await self._anomaly_repo.get_last_gate2_evaluation_meta(
                        symbol_or_market_id=anom.symbol_or_market_id,
                        venue=anom.venue,
                    )
                    if last_meta is not None:
                        last_eval_dt = last_meta["evaluated_at_utc"]
                        last_candle_ts = last_meta.get("trigger_candle_close_ts_ms")
                        age_min = (ref_now - last_eval_dt).total_seconds() / 60.0
                        same_candle = (
                            anom.trigger_candle_close_ts_ms is not None
                            and last_candle_ts is not None
                            and anom.trigger_candle_close_ts_ms == last_candle_ts
                        )
                        if same_candle or age_min < extreme_min_cooldown_min:
                            logger.info(
                                "[INFO] Pre-Gate-2 Shield: Skipping %s (hard %dm anti-spam / same-candle lock: age=%.1fm same_candle=%s).",
                                anom.symbol_or_market_id,
                                int(extreme_min_cooldown_min),
                                age_min,
                                same_candle,
                            )
                            self._emit_shield_event(
                                anom,
                                "DROP",
                                f"Hard {int(extreme_min_cooldown_min)}m / same-candle cooldown (age={age_min:.0f}m)",
                                ref_now,
                            )
                            continue
                        effective_routine_cd_min = routine_cooldown_min
                        if (
                            anom.venue == VenueType.POLYMARKET
                            and bool(last_meta.get("is_step2a_short_circuit"))
                        ):
                            effective_routine_cd_min = max(
                                routine_cooldown_min,
                                float(self._settings.pm_stale_cooldown_minutes),
                            )
                        if age_min < effective_routine_cd_min:
                            if self.is_extreme_hyperliquid_breakout(anom):
                                logger.info(
                                    "[INFO] Pre-Gate-2 Shield: Extreme HL breakout %s (RVOL=%.2fx, |OI_1h|=%.2f%%, age=%.1fm >= %dm) bypassing %dm cooldown window.",
                                    anom.symbol_or_market_id,
                                    anom.rvol_ratio,
                                    abs(anom.oi_delta_1h_pct or 0.0) * 100.0,
                                    age_min,
                                    int(extreme_min_cooldown_min),
                                    int(effective_routine_cd_min),
                                )
                            else:
                                cd_label = (
                                    "stale-news"
                                    if (
                                        anom.venue == VenueType.POLYMARKET
                                        and bool(last_meta.get("is_step2a_short_circuit"))
                                    )
                                    else "routine"
                                )
                                logger.info(
                                    "[INFO] Pre-Gate-2 Shield: Skipping %s (within %dm %s cooldown window: age=%.1fm).",
                                    anom.symbol_or_market_id,
                                    int(effective_routine_cd_min),
                                    cd_label,
                                    age_min,
                                )
                                self._emit_shield_event(
                                    anom,
                                    "DROP",
                                    f"Per-symbol {int(effective_routine_cd_min)}m {cd_label} cooldown (age={age_min:.0f}m)",
                                    ref_now,
                                )
                                continue
                elif hasattr(self._anomaly_repo, "has_recent_gate2_evaluation"):
                    recently_evaluated = await self._anomaly_repo.has_recent_gate2_evaluation(
                        symbol_or_market_id=anom.symbol_or_market_id,
                        since_utc_iso=cooldown_cutoff_iso,
                        venue=anom.venue,
                    )
                    if recently_evaluated:
                        if self.is_extreme_hyperliquid_breakout(anom):
                            extreme_cutoff_iso = (
                                ref_now - timedelta(minutes=int(extreme_min_cooldown_min))
                            ).isoformat()
                            within_hard_lock = await self._anomaly_repo.has_recent_gate2_evaluation(
                                symbol_or_market_id=anom.symbol_or_market_id,
                                since_utc_iso=extreme_cutoff_iso,
                                venue=anom.venue,
                            )
                            if within_hard_lock:
                                logger.info(
                                    "[INFO] Pre-Gate-2 Shield: Skipping extreme HL breakout %s (within hard %dm anti-spam lock).",
                                    anom.symbol_or_market_id,
                                    int(extreme_min_cooldown_min),
                                )
                                self._emit_shield_event(
                                    anom, "DROP", f"Hard {int(extreme_min_cooldown_min)}m anti-spam lock", ref_now
                                )
                                continue
                        else:
                            logger.info(
                                "[INFO] Pre-Gate-2 Shield: Skipping %s (within %dm cooldown window).",
                                anom.symbol_or_market_id,
                                self._settings.anomaly_cooldown_minutes,
                            )
                            self._emit_shield_event(
                                anom, "DROP", f"Per-symbol {self._settings.anomaly_cooldown_minutes}m cooldown", ref_now
                            )
                            continue
            seen_keys.add(key)
            cooldown_passed.append(anom)

        if not cooldown_passed:
            return []

        # Mode 1 POLY_STRUCTURAL_ARB costs $0 AI and bypasses paid-AI Layer 4 pacing caps
        zero_ai_arbs = [
            a for a in cooldown_passed if a.strategy_type == StrategyType.POLY_STRUCTURAL_ARB
        ]
        ai_candidates = [
            a for a in cooldown_passed if a.strategy_type != StrategyType.POLY_STRUCTURAL_ARB
        ]
        if not ai_candidates:
            for arb in zero_ai_arbs:
                self._emit_shield_event(arb, "PASS", "POLY_STRUCTURAL_ARB $0-AI bypass", ref_now)
            return zero_ai_arbs

        # Layer 3 & Layer 4: Top-K Ranking, Hourly Pacing Cap, Breakout Quota Reserve & Hard 24h Ceiling
        ranked = sorted(
            ai_candidates,
            key=self.compute_candidate_priority_score,
            reverse=True,
        )

        max_per_scan = max(1, int(self._settings.max_gate2_calls_per_scan))
        if self._verification_repo is None or not hasattr(
            self._verification_repo, "count_rolling_24h_ai_calls"
        ):
            out = zero_ai_arbs + ranked[:max_per_scan]
            for item in out:
                self._emit_shield_event(item, "PASS", "Passed pre-Gate-2 shield", ref_now)
            for dropped in ranked[max_per_scan:]:
                self._emit_shield_event(dropped, "DROP", f"Top-K scan limit ({max_per_scan}/scan)", ref_now)
            return out

        since_24h_iso = (ref_now - timedelta(hours=24)).isoformat()
        calls_last_24h = await self._verification_repo.count_rolling_24h_ai_calls(
            since_utc_iso=since_24h_iso,
            exclude_fallback_quant_only=True,
        )
        max_daily = int(self._settings.max_daily_ai_calls)
        if calls_last_24h >= max_daily:
            logger.warning(
                "[WARN] Pre-Gate-2 Shield: Daily AI call cap (%d/24h) reached.",
                max_daily,
            )
            for dropped in ranked:
                self._emit_shield_event(
                    dropped, "DROP", f"Daily AI quota cap ({calls_last_24h}/{max_daily})", ref_now
                )
            for arb in zero_ai_arbs:
                self._emit_shield_event(arb, "PASS", "POLY_STRUCTURAL_ARB $0-AI bypass", ref_now)
            return zero_ai_arbs

        since_1h_iso = (ref_now - timedelta(hours=1)).isoformat()
        if hasattr(self._verification_repo, "count_rolling_1h_ai_calls"):
            calls_last_1h = await self._verification_repo.count_rolling_1h_ai_calls(
                since_utc_iso=since_1h_iso,
                exclude_fallback_quant_only=True,
            )
        elif hasattr(self._verification_repo, "count_ai_calls_in_window"):
            calls_last_1h = await self._verification_repo.count_ai_calls_in_window(
                since_utc_iso=since_1h_iso,
                until_utc_iso=None,
                exclude_fallback_quant_only=True,
            )
        else:
            calls_last_1h = 0

        reserve_slots = min(max_daily, max(0, int(self._settings.daily_ai_breakout_reserve)))
        routine_daily_limit = max(0, max_daily - reserve_slots)
        max_hourly = max(1, int(self._settings.max_hourly_ai_calls))

        selected: List[MarketAnomalyDTO] = []
        projected_24h = calls_last_24h
        projected_1h = calls_last_1h

        for anom in ranked:
            if len(selected) >= max_per_scan:
                self._emit_shield_event(anom, "DROP", f"Top-K scan limit ({max_per_scan}/scan)", ref_now)
                continue
            if projected_24h >= max_daily:
                self._emit_shield_event(anom, "DROP", f"Daily AI quota cap ({projected_24h}/{max_daily})", ref_now)
                continue
            is_breakout = self.is_extreme_hyperliquid_breakout(anom)
            if not is_breakout:
                if projected_1h >= max_hourly:
                    logger.info(
                        "[INFO] Pre-Gate-2 Shield: Routine candidate %s blocked by hourly pacing cap (%d/%d in rolling 1h).",
                        anom.symbol_or_market_id,
                        projected_1h,
                        max_hourly,
                    )
                    self._emit_shield_event(
                        anom, "DROP", f"Hourly AI pacing cap ({projected_1h}/{max_hourly}/hr)", ref_now
                    )
                    continue
                if projected_24h >= routine_daily_limit:
                    logger.info(
                        "[INFO] Pre-Gate-2 Shield: Routine candidate %s blocked by daily breakout reserve (%d/%d routine cap; %d slots reserved).",
                        anom.symbol_or_market_id,
                        projected_24h,
                        routine_daily_limit,
                        reserve_slots,
                    )
                    self._emit_shield_event(
                        anom, "DROP", f"Daily breakout reserve ({projected_24h}/{routine_daily_limit})", ref_now
                    )
                    continue
            elif projected_1h >= max_hourly or projected_24h >= routine_daily_limit:
                logger.info(
                    "[INFO] Pre-Gate-2 Shield: Extreme HL breakout %s (RVOL=%.2fx, |OI_1h|=%.2f%%) bypassing routine pacing/reserve (24h=%d/%d, 1h=%d/%d).",
                    anom.symbol_or_market_id,
                    anom.rvol_ratio,
                    abs(anom.oi_delta_1h_pct or 0.0) * 100.0,
                    projected_24h,
                    max_daily,
                    projected_1h,
                    max_hourly,
                )

            selected.append(anom)
            projected_24h += 1
            projected_1h += 1

        final_selected = zero_ai_arbs + selected
        for item in final_selected:
            self._emit_shield_event(
                item,
                "PASS",
                "Passed 4-layer pre-Gate-2 shield",
                ref_now,
                extra_metrics={"ai_calls_24h": projected_24h, "ai_cap_24h": max_daily},
            )
        return final_selected

    async def validate_semi_auto_approval(
        self,
        order: ApprovedOrderDTO,
        risk_engine: Gate3RiskEngine,
        live_price: Optional[Decimal],
        now_utc: Optional[datetime] = None,
        max_price_drift_pct: Decimal = SEMI_AUTO_MAX_PRICE_DRIFT_PCT,
    ) -> tuple[bool, str]:
        """
        Full pre-execution re-validation on SEMI_AUTO `[Approve Trade]`:
        1. Circuit Breaker inactive
        2. Open positions < max_concurrent_open_positions
        3. No duplicate/conflicting open position for (venue, symbol_or_market_id)
        4. Sufficient available margin in account_ledger
        5. Within 70/30 venue capital allocation cap
        6. Live price drift <= 1.5% from proposed entry limit price
        """
        ref_now = now_utc or datetime.now(timezone.utc)

        cb_state = await risk_engine.check_circuit_breaker(now_utc=ref_now)
        if cb_state.is_active:
            return False, f"Circuit breaker active ({cb_state.reason})"

        open_trades = await self._trade_repo.list_open_trades()
        if len(open_trades) >= self._settings.max_concurrent_open_positions:
            return (
                False,
                f"Max concurrent open positions ({self._settings.max_concurrent_open_positions}) reached",
            )

        if any(
            t.venue == order.venue and t.symbol_or_market_id == order.symbol_or_market_id
            for t in open_trades
        ):
            return (
                False,
                f"Duplicate open position already exists for {order.venue.value} {order.symbol_or_market_id}",
            )

        if order.venue == VenueType.POLYMARKET:
            order_theme = order.macro_theme or Gate3RiskEngine.extract_polymarket_macro_theme(
                "", order.symbol_or_market_id
            )
            for open_t in open_trades:
                if open_t.venue != VenueType.POLYMARKET:
                    continue
                existing_theme = (
                    open_t.macro_theme
                    or Gate3RiskEngine.extract_polymarket_macro_theme(
                        "", open_t.symbol_or_market_id
                    )
                )
                if existing_theme == order_theme:
                    return (
                        False,
                        f"Same-theme Polymarket lock active ({order_theme})",
                    )

        required_margin = self.compute_locked_margin_usd(
            order.venue, order.position_size_usd
        )
        if self._ledger_repo is not None:
            ledger = await self._ledger_repo.get_ledger(
                default_initial_equity_usd=self._settings.paper_initial_equity_usd
            )
            if ledger.available_margin_usd < required_margin:
                return (
                    False,
                    f"Insufficient available margin (${ledger.available_margin_usd:.2f} < ${required_margin:.2f})",
                )
            venue_remaining = risk_engine.compute_venue_remaining_allocation_usd(
                venue=order.venue,
                account_equity_usd=ledger.equity_usd,
                open_trades=open_trades,
            )
            if venue_remaining < required_margin:
                return (
                    False,
                    f"{order.venue.value} venue capital allocation cap exceeded "
                    f"(remaining=${venue_remaining:.2f} < required=${required_margin:.2f})",
                )

        if live_price is None or not live_price.is_finite() or live_price <= Decimal("0"):
            return False, "Live market price unavailable for SEMI_AUTO drift check"

        if order.entry_price_limit <= Decimal("0"):
            return False, "Invalid order entry price limit"

        drift = abs(live_price - order.entry_price_limit) / order.entry_price_limit
        if drift > max_price_drift_pct:
            return (
                False,
                f"Live price drift {float(drift) * 100.0:.2f}% exceeds "
                f"{float(max_price_drift_pct) * 100.0:.2f}% limit "
                f"(entry={order.entry_price_limit}, live={live_price})",
            )

        return True, "OK"

    def compute_taker_fee_usd(
        self,
        venue: VenueType,
        notional_usd: Decimal,
    ) -> Decimal:
        if venue == VenueType.HYPERLIQUID:
            fee_rate = self._settings.hl_taker_fee_bps / Decimal("10000")
            return (notional_usd * fee_rate).quantize(
                _USD_PRECISION, rounding=ROUND_HALF_UP
            )
        return Decimal("0.000000")

    @staticmethod
    def compute_half_spread_slippage_usd(
        bid_ask_spread: Decimal,
        units: Decimal,
        notional_usd: Decimal,
    ) -> Decimal:
        min_floor = notional_usd * Decimal("0.0002")
        spread_cost = (
            bid_ask_spread * units if bid_ask_spread > Decimal("0") else Decimal("0")
        )
        return max(spread_cost, min_floor).quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)

    @staticmethod
    def compute_locked_margin_usd(venue: VenueType, position_size_usd: Decimal) -> Decimal:
        if venue == VenueType.HYPERLIQUID:
            return (position_size_usd / Gate3RiskEngine.MAX_LEVERAGE_MULTIPLIER).quantize(
                _USD_PRECISION, rounding=ROUND_HALF_UP
            )
        return position_size_usd.quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)

    async def execute_approved_order(
        self,
        order: ApprovedOrderDTO,
        verification: Optional[AIVerificationResultDTO] = None,
        execution_mode_override: Optional[ExecutionMode] = None,
        now_utc: Optional[datetime] = None,
    ) -> TradeRecordDTO:
        ref_now = now_utc or datetime.now(timezone.utc)
        mode = execution_mode_override or self._settings.execution_mode

        actual_entry_px = order.entry_price_limit
        actual_units = order.position_size_units
        actual_notional = order.position_size_usd
        exchange_order_id: Optional[str] = None
        sl_order_id: Optional[str] = None
        tp_order_id: Optional[str] = None
        cloid: Optional[str] = None
        filled_units: Optional[Decimal] = None

        # Defense in depth (HIGH-12): PAPER mode NEVER calls live venue order placement!
        if mode != ExecutionMode.PAPER:
            exec_result: Optional[Dict[str, object]] = None
            if order.venue == VenueType.HYPERLIQUID:
                if self._hl_client is None:
                    raise RuntimeError("[ERROR] HyperliquidClient unavailable for live execution")
                exec_result = await self._hl_client.place_order(order, execution_mode=mode)
            elif order.venue == VenueType.POLYMARKET:
                if self._pm_client is None:
                    raise RuntimeError("[ERROR] PolymarketClient unavailable for live execution")
                exec_result = await self._pm_client.place_order(order, execution_mode=mode)

            if not isinstance(exec_result, dict) or exec_result.get("status") != "ok":
                raise RuntimeError(
                    f"[ERROR] Live order execution failed on {order.venue.value}: {exec_result}"
                )

            avg_px_raw = exec_result.get("avg_px") or exec_result.get("price")
            if avg_px_raw is not None:
                parsed_px = safe_decimal(avg_px_raw, Decimal("-1"))
                if parsed_px > Decimal("0"):
                    actual_entry_px = parsed_px

            filled_raw = exec_result.get("filled_size") or exec_result.get("size")
            if filled_raw is not None:
                parsed_sz = safe_decimal(filled_raw, Decimal("-1"))
                if parsed_sz > Decimal("0"):
                    actual_units = parsed_sz
                    filled_units = parsed_sz
                    actual_notional = (actual_entry_px * actual_units).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )

            if exec_result.get("exchange_order_id"):
                exchange_order_id = str(exec_result["exchange_order_id"])
            if exec_result.get("sl_order_id"):
                sl_order_id = str(exec_result["sl_order_id"])
            if exec_result.get("tp_order_id"):
                tp_order_id = str(exec_result["tp_order_id"])
            if exec_result.get("cloid"):
                cloid = str(exec_result["cloid"])

        entry_fee_usd = self.compute_taker_fee_usd(order.venue, actual_notional)
        slippage_usd = (
            Decimal("0.000000")
            if mode != ExecutionMode.PAPER
            else self.compute_half_spread_slippage_usd(
                bid_ask_spread=order.bid_ask_spread,
                units=actual_units,
                notional_usd=actual_notional,
            )
        )
        margin_to_lock = self.compute_locked_margin_usd(order.venue, actual_notional)

        trade_record = TradeRecordDTO(
            order_id=order.order_id,
            anomaly_id=order.anomaly_id,
            venue=order.venue,
            symbol_or_market_id=order.symbol_or_market_id,
            execution_mode=mode,
            direction=order.direction,
            status=OrderStatus.OPEN,
            entry_price=actual_entry_px,
            exit_price=None,
            stop_loss_price=order.stop_loss_price,
            take_profit_price=order.take_profit_price,
            position_size_usd=actual_notional,
            position_size_units=actual_units,
            realized_pnl_usd=Decimal("0.000000"),
            fees_paid_usd=entry_fee_usd,
            slippage_est_usd=slippage_usd,
            max_favorable_excursion_pct=0.0,
            max_adverse_excursion_pct=0.0,
            close_reason=None,
            opened_at_utc=ref_now,
            closed_at_utc=None,
            target_token_id=order.target_token_id,
            initial_atr_14=order.initial_atr_14,
            trailing_be_activated=False,
            margin_locked_usd=margin_to_lock,
            sz_decimals=order.sz_decimals,
            tick_size=order.tick_size,
            neg_risk=order.neg_risk,
            exchange_order_id=exchange_order_id,
            sl_order_id=sl_order_id,
            tp_order_id=tp_order_id,
            cloid=cloid,
            filled_units=filled_units,
            strategy_type=order.strategy_type,
            initial_stop_loss_price=order.stop_loss_price,
            ratchet_stage=0,
            runner_peak_price=None,
            macro_theme=order.macro_theme,
            quote_drift_pct=order.quote_drift_pct,
            total_exec_delay_ms=order.total_exec_delay_ms,
        )

        brier_dto: Optional[BrierTrackingDTO] = None
        if self._brier_repo is not None and verification is not None:
            prob_for_direction = verification.estimated_win_probability
            if order.direction == SignalDirection.BUY_NO:
                prob_for_direction = 1.0 - verification.estimated_win_probability
            brier_dto = BrierTrackingDTO(
                prediction_id=f"brier-{order.order_id}",
                anomaly_id=order.anomaly_id,
                predicted_prob=max(0.0, min(1.0, prob_for_direction)),
                actual_outcome=None,
                brier_score_component=None,
                recorded_at_utc=ref_now,
            )

        shared_client = self._get_shared_sqlite_client()
        updated_ledger: Optional[AccountLedgerDTO] = None
        if shared_client is not None:
            async with shared_client.transaction() as conn:
                if self._ledger_repo is not None:
                    updated_ledger = await self._ledger_repo.lock_margin_and_deduct_entry_fee(
                        margin_to_lock_usd=margin_to_lock,
                        entry_fee_usd=entry_fee_usd,
                        now_utc=ref_now,
                        conn=conn,
                    )
                await self._trade_repo.create_trade(trade_record, conn=conn)
                if self._brier_repo is not None and brier_dto is not None:
                    await self._brier_repo.record_prediction(brier_dto, conn=conn)
        else:
            if self._ledger_repo is not None:
                updated_ledger = await self._ledger_repo.lock_margin_and_deduct_entry_fee(
                    margin_to_lock_usd=margin_to_lock,
                    entry_fee_usd=entry_fee_usd,
                    now_utc=ref_now,
                )
            await self._trade_repo.create_trade(trade_record)
            if self._brier_repo is not None and brier_dto is not None:
                await self._brier_repo.record_prediction(brier_dto)

        logger.info(
            "[ORDER] Recorded open trade %s (%s %s mode=%s) size_usd=%s entry=%s sl=%s tp=%s entry_fee=%s drift_pct=%s delay_ms=%s",
            trade_record.order_id,
            trade_record.venue.value,
            trade_record.symbol_or_market_id,
            mode.value,
            trade_record.position_size_usd,
            trade_record.entry_price,
            trade_record.stop_loss_price,
            trade_record.take_profit_price,
            entry_fee_usd,
            trade_record.quote_drift_pct,
            trade_record.total_exec_delay_ms,
        )
        if self._telemetry_bus is not None:
            exec_metrics: Dict[str, Any] = {
                "order_id": trade_record.order_id,
                "entry_price": trade_record.entry_price,
                "stop_loss": trade_record.stop_loss_price,
                "take_profit": trade_record.take_profit_price,
                "size_usd": trade_record.position_size_usd,
                "entry_fee_usd": entry_fee_usd,
            }
            if trade_record.quote_drift_pct is not None:
                exec_metrics["quote_drift_pct"] = trade_record.quote_drift_pct
            if trade_record.total_exec_delay_ms is not None:
                exec_metrics["total_exec_delay_ms"] = trade_record.total_exec_delay_ms
            self._telemetry_bus.emit(
                venue=trade_record.venue.value,
                symbol=trade_record.symbol_or_market_id,
                strategy=trade_record.strategy_type.value,
                stage="EXECUTION",
                outcome="EXECUTE",
                direction=trade_record.direction.value,
                reason=f"Opened {mode.value} {trade_record.order_id} (${trade_record.position_size_usd} @ {trade_record.entry_price})",
                metrics=exec_metrics,
                ts_utc=ref_now,
            )
        if self._on_trade_opened is not None:
            anomaly_ctx: Optional[MarketAnomalyDTO] = None
            verif_ctx: Optional[AIVerificationResultDTO] = verification
            if self._anomaly_repo is not None:
                try:
                    anomaly_ctx = await self._anomaly_repo.get_anomaly(order.anomaly_id)
                except Exception:
                    anomaly_ctx = None
            if verif_ctx is None and self._verification_repo is not None:
                try:
                    verif_ctx = await self._verification_repo.get_verification(order.anomaly_id)
                except Exception:
                    verif_ctx = None
            await self._emit_trade_opened(
                trade_record, anomaly_ctx, verif_ctx, updated_ledger
            )
        return trade_record

    async def _close_trade_atomically(
        self,
        trade: TradeRecordDTO,
        status: OrderStatus,
        exit_px: Decimal,
        close_reason: str,
        ref_now: datetime,
        override_net_pnl_usd: Optional[Decimal] = None,
        override_exit_fee_usd: Optional[Decimal] = None,
        zero_slippage: bool = False,
        recorded_slippage_usd: Optional[Decimal] = None,
        deduct_slippage_from_pnl: bool = True,
    ) -> Optional[TradeRecordDTO]:
        units = trade.filled_units if trade.filled_units and trade.filled_units > Decimal("0") else trade.position_size_units
        if override_exit_fee_usd is not None:
            exit_fee_usd = override_exit_fee_usd.quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)
        else:
            exit_fee_usd = self.compute_taker_fee_usd(trade.venue, exit_px * units)

        total_fees_usd = (trade.fees_paid_usd + exit_fee_usd).quantize(
            _USD_PRECISION, rounding=ROUND_HALF_UP
        )
        if recorded_slippage_usd is not None:
            slippage_usd = recorded_slippage_usd.quantize(
                _USD_PRECISION, rounding=ROUND_HALF_UP
            )
        else:
            slippage_usd = (
                Decimal("0.000000")
                if zero_slippage or trade.execution_mode != ExecutionMode.PAPER
                else trade.slippage_est_usd.quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)
            )

        if override_net_pnl_usd is not None:
            net_realized_pnl = override_net_pnl_usd.quantize(
                _USD_PRECISION, rounding=ROUND_HALF_UP
            )
        else:
            gross_pnl = self.compute_position_pnl_usd(trade, exit_px)
            # Anti-double-count guard (BOLT v2.1.3): when exit_px ALREADY embeds
            # stop-trigger slippage (deduct_slippage_from_pnl=False), compute net PnL
            # directly from (exit_price - entry_price) * units - total_fees_usd while
            # recording slippage_usd for reporting telemetry only.
            pnl_slip_deduction = (
                slippage_usd if deduct_slippage_from_pnl else Decimal("0.000000")
            )
            net_realized_pnl = (
                gross_pnl - total_fees_usd - pnl_slip_deduction
            ).quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)

        margin_unlocked = (
            trade.margin_locked_usd
            if trade.margin_locked_usd > Decimal("0")
            else self.compute_locked_margin_usd(trade.venue, trade.position_size_usd)
        )
        # Brier hygiene (BOLT v2.1.2):
        # - CLOSED_BE is excluded from brier_tracking failure penalty (leaves actual_outcome=None).
        # - CLOSED_TP_TRAIL resolves as actual_outcome = 1 (win).
        resolve_brier = status != OrderStatus.CLOSED_BE
        outcome = (
            1
            if (status == OrderStatus.CLOSED_TP_TRAIL or net_realized_pnl > Decimal("0"))
            else 0
        )

        shared_client = self._get_shared_sqlite_client()
        updated_ledger: Optional[AccountLedgerDTO] = None
        if shared_client is not None:
            async with shared_client.transaction() as conn:
                await self._trade_repo.close_trade(
                    order_id=trade.order_id,
                    status=status,
                    exit_price=exit_px,
                    realized_pnl_usd=net_realized_pnl,
                    closed_at_utc_iso=ref_now.isoformat(),
                    fees_paid_usd=total_fees_usd,
                    slippage_est_usd=slippage_usd,
                    close_reason=close_reason,
                    conn=conn,
                )
                if self._ledger_repo is not None:
                    updated_ledger = await self._ledger_repo.release_margin_and_settle_pnl(
                        margin_unlocked_usd=margin_unlocked,
                        net_realized_pnl_usd=net_realized_pnl,
                        exit_fee_usd=exit_fee_usd,
                        entry_fee_already_deducted_usd=trade.fees_paid_usd,
                        now_utc=ref_now,
                        conn=conn,
                    )
                if self._brier_repo is not None and resolve_brier:
                    await self._brier_repo.resolve_prediction(
                        prediction_id=f"brier-{trade.order_id}",
                        actual_outcome=outcome,
                        conn=conn,
                    )
        else:
            await self._trade_repo.close_trade(
                order_id=trade.order_id,
                status=status,
                exit_price=exit_px,
                realized_pnl_usd=net_realized_pnl,
                closed_at_utc_iso=ref_now.isoformat(),
                fees_paid_usd=total_fees_usd,
                slippage_est_usd=slippage_usd,
                close_reason=close_reason,
            )
            if self._ledger_repo is not None:
                updated_ledger = await self._ledger_repo.release_margin_and_settle_pnl(
                    margin_unlocked_usd=margin_unlocked,
                    net_realized_pnl_usd=net_realized_pnl,
                    exit_fee_usd=exit_fee_usd,
                    entry_fee_already_deducted_usd=trade.fees_paid_usd,
                    now_utc=ref_now,
                )
            if self._brier_repo is not None and resolve_brier:
                await self._brier_repo.resolve_prediction(
                    prediction_id=f"brier-{trade.order_id}",
                    actual_outcome=outcome,
                )

        closed_record = await self._trade_repo.get_trade(trade.order_id)
        if self._telemetry_bus is not None:
            self._telemetry_bus.emit(
                venue=trade.venue.value,
                symbol=trade.symbol_or_market_id,
                strategy=trade.strategy_type.value,
                stage="EXECUTION",
                outcome="CLOSE",
                direction=trade.direction.value,
                reason=f"{close_reason} | Net PnL ${net_realized_pnl:+.2f}",
                metrics={
                    "order_id": trade.order_id,
                    "status": status.value,
                    "close_reason": close_reason,
                    "exit_price": exit_px,
                    "net_pnl_usd": net_realized_pnl,
                    "fees_usd": total_fees_usd,
                },
                ts_utc=ref_now,
            )
        if closed_record is not None and self._on_trade_closed is not None:
            mean_brier: Optional[float] = None
            if self._brier_repo is not None:
                try:
                    mean_brier = await self._brier_repo.get_mean_brier_score()
                except Exception:
                    mean_brier = None
            await self._emit_trade_closed(closed_record, updated_ledger, mean_brier)
        return closed_record

    @staticmethod
    def _resolve_trade_mark_price(
        trade: TradeRecordDTO,
        live_prices: Dict[str, Decimal],
        live_token_prices: Optional[Dict[str, Decimal]] = None,
    ) -> Optional[Decimal]:
        if trade.venue == VenueType.POLYMARKET:
            if trade.target_token_id:
                if live_token_prices and trade.target_token_id in live_token_prices:
                    return live_token_prices[trade.target_token_id]
                if trade.target_token_id in live_prices:
                    return live_prices[trade.target_token_id]
            return live_prices.get(trade.symbol_or_market_id)
        return live_prices.get(trade.symbol_or_market_id)

    @staticmethod
    def compute_position_pnl_usd(
        trade: TradeRecordDTO,
        mark_price: Decimal,
    ) -> Decimal:
        units = (
            trade.filled_units
            if trade.filled_units is not None and trade.filled_units > Decimal("0")
            else trade.position_size_units
        )
        if trade.direction in (
            SignalDirection.LONG,
            SignalDirection.BUY_YES,
            SignalDirection.BUY_NO,
        ):
            raw_pnl = (mark_price - trade.entry_price) * units
        elif trade.direction == SignalDirection.SHORT:
            raw_pnl = (trade.entry_price - mark_price) * units
        else:
            raw_pnl = Decimal("0.000000")
        return raw_pnl.quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)

    @staticmethod
    def compute_updated_excursions(
        trade: TradeRecordDTO,
        mark_price: Decimal,
    ) -> tuple[float, float]:
        if trade.entry_price <= Decimal("0"):
            return trade.max_favorable_excursion_pct, trade.max_adverse_excursion_pct

        if trade.direction in (
            SignalDirection.LONG,
            SignalDirection.BUY_YES,
            SignalDirection.BUY_NO,
        ):
            signed_pct = float((mark_price - trade.entry_price) / trade.entry_price) * 100.0
        elif trade.direction == SignalDirection.SHORT:
            signed_pct = float((trade.entry_price - mark_price) / trade.entry_price) * 100.0
        else:
            signed_pct = 0.0

        favorable = max(0.0, signed_pct)
        adverse = max(0.0, -signed_pct)
        new_mfe = round(max(trade.max_favorable_excursion_pct, favorable), 6)
        new_mae = round(max(trade.max_adverse_excursion_pct, adverse), 6)
        return new_mfe, new_mae

    async def calculate_unrealized_pnl(
        self,
        live_prices: Dict[str, Decimal],
        live_token_prices: Optional[Dict[str, Decimal]] = None,
    ) -> Decimal:
        open_trades = await self._trade_repo.list_open_trades()
        total_unrealized = Decimal("0.000000")
        for trade in open_trades:
            px = self._resolve_trade_mark_price(trade, live_prices, live_token_prices)
            if px is not None:
                total_unrealized += self.compute_position_pnl_usd(trade, px)
        return total_unrealized.quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)

    async def emergency_halt_and_cancel(
        self,
        now_utc: Optional[datetime] = None,
        reason: str = "EMERGENCY_HALT",
        live_prices: Optional[Dict[str, Decimal]] = None,
        live_token_prices: Optional[Dict[str, Decimal]] = None,
        preserve_protected_winners: bool = False,
    ) -> int:
        """
        Cancels pending SEMI_AUTO approvals, cancels resting live venue orders,
        flattens open exposure on Hyperliquid & Polymarket, and settles/unlocks
        paper trades cleanly.
        When `preserve_protected_winners=True` (BOLT v2.1.3 Smart Rule 2 Circuit Breaker):
        - Force-closes ONLY unprotected or losing open positions (`ratchet_stage == 0` OR `uPnL < 0`).
        - Preserves risk-free protected winners (`ratchet_stage >= 1` AND `uPnL >= 0`) and NEVER
          cancels their exchange protective SL/TP trigger orders.
        """
        ref_now = now_utc or datetime.now(timezone.utc)
        if self._pending_approval_repo is not None:
            await self._pending_approval_repo.cancel_all_pending(reason=reason)

        open_trades = await self._trade_repo.list_open_trades()
        lp = live_prices or {}

        protected_winners: List[tuple[TradeRecordDTO, Decimal]] = []
        trades_to_close: List[TradeRecordDTO] = []
        if preserve_protected_winners:
            for trade in open_trades:
                px = self._resolve_trade_mark_price(trade, lp, live_token_prices)
                mark_px = px if px is not None else trade.entry_price
                upnl = self.compute_position_pnl_usd(trade, mark_px)
                if int(trade.ratchet_stage or 0) >= 1 and upnl >= Decimal("0"):
                    protected_winners.append((trade, upnl))
                else:
                    trades_to_close.append(trade)
        else:
            trades_to_close = list(open_trades)

        protected_hl_coins: set[str] = {
            t.symbol_or_market_id
            for t, _ in protected_winners
            if t.venue == VenueType.HYPERLIQUID
        }
        protected_hl_oids: set[str] = {
            oid
            for t, _ in protected_winners
            if t.venue == VenueType.HYPERLIQUID
            for oid in (t.sl_order_id, t.tp_order_id)
            if oid
        }
        protected_pm_oids: set[str] = {
            t.exchange_order_id
            for t, _ in protected_winners
            if t.venue == VenueType.POLYMARKET and t.exchange_order_id
        }

        has_live_trades = any(t.execution_mode != ExecutionMode.PAPER for t in open_trades)
        is_live_system = self._settings.execution_mode != ExecutionMode.PAPER or has_live_trades

        closed_symbols_summary: List[str] = []
        preserved_symbols_summary: List[str] = [
            f"{t.symbol_or_market_id}(stage={t.ratchet_stage}, uPnL=${upnl:+.2f})"
            for t, upnl in protected_winners
        ]

        if is_live_system:
            # 1. Cancel resting exchange orders WITHOUT touching protected winners' SL/TP triggers
            if self._hl_client is not None:
                if not protected_winners:
                    try:
                        await self._hl_client.cancel_all_open_orders(
                            execution_mode=self._settings.execution_mode
                        )
                    except Exception as exc:
                        logger.error("[ERROR] Live HL cancel_all_open_orders failed during halt: %s", exc)
                else:
                    try:
                        hl_orders = await self._hl_client.fetch_open_orders()
                        for o in hl_orders or []:
                            if not isinstance(o, dict):
                                continue
                            oid_str = str(o.get("oid") or "")
                            coin = str(o.get("coin") or "")
                            if not oid_str or not coin:
                                continue
                            if oid_str in protected_hl_oids:
                                continue
                            # Never cancel protective reduce-only trigger orders on preserved winners
                            if coin in protected_hl_coins and bool(
                                o.get("reduceOnly") or o.get("isTrigger")
                            ):
                                continue
                            try:
                                await self._hl_client.cancel_order(
                                    coin,
                                    oid_str,
                                    execution_mode=self._settings.execution_mode,
                                )
                            except Exception as c_exc:
                                logger.warning(
                                    "[WARN] Smart CB selective HL cancel failed for %s oid=%s: %s",
                                    coin,
                                    oid_str,
                                    c_exc,
                                )
                    except Exception as exc:
                        logger.error("[ERROR] Smart CB HL openOrders fetch failed: %s", exc)
                    # Also ensure SL/TP trigger orders of trades being closed are cancelled
                    for ct in trades_to_close:
                        if ct.venue != VenueType.HYPERLIQUID:
                            continue
                        for trig_oid in (ct.sl_order_id, ct.tp_order_id):
                            if trig_oid and trig_oid not in protected_hl_oids:
                                try:
                                    await self._hl_client.cancel_order(
                                        ct.symbol_or_market_id,
                                        trig_oid,
                                        execution_mode=ct.execution_mode,
                                    )
                                except Exception:
                                    pass

            if self._pm_client is not None:
                if not any(t.venue == VenueType.POLYMARKET for t, _ in protected_winners):
                    try:
                        await self._pm_client.cancel_all_orders(
                            execution_mode=self._settings.execution_mode
                        )
                    except Exception as exc:
                        logger.error("[ERROR] Live PM cancel_all_orders failed during halt: %s", exc)
                else:
                    for ct in trades_to_close:
                        if (
                            ct.venue == VenueType.POLYMARKET
                            and ct.exchange_order_id
                            and ct.exchange_order_id not in protected_pm_oids
                        ):
                            try:
                                await self._pm_client.cancel_order(
                                    ct.exchange_order_id,
                                    execution_mode=ct.execution_mode,
                                )
                            except Exception:
                                pass

            closed_count = 0
            unflattened_count = 0
            flattened_hl_coins: set[str] = set()

            for trade in trades_to_close:
                px = self._resolve_trade_mark_price(trade, lp, live_token_prices)
                ref_px = px if px is not None else trade.entry_price
                units = (
                    trade.filled_units
                    if trade.filled_units is not None and trade.filled_units > Decimal("0")
                    else trade.position_size_units
                )

                if trade.execution_mode == ExecutionMode.PAPER:
                    await self._close_trade_atomically(
                        trade=trade,
                        status=OrderStatus.CLOSED_MANUAL,
                        exit_px=ref_px,
                        close_reason=reason,
                        ref_now=ref_now,
                    )
                    closed_symbols_summary.append(trade.symbol_or_market_id)
                    closed_count += 1
                    continue

                if trade.venue == VenueType.HYPERLIQUID and self._hl_client is not None:
                    try:
                        close_res = await self._hl_client.close_position_market(
                            symbol=trade.symbol_or_market_id,
                            is_long=(trade.direction == SignalDirection.LONG),
                            size=units,
                            reference_price=ref_px,
                            sz_decimals=(trade.sz_decimals if trade.sz_decimals is not None else 2),
                            execution_mode=trade.execution_mode,
                        )
                        fill_px = safe_decimal(close_res.get("avg_px"), ref_px)
                        await self._close_trade_atomically(
                            trade=trade,
                            status=OrderStatus.CLOSED_MANUAL,
                            exit_px=fill_px,
                            close_reason=reason,
                            ref_now=ref_now,
                            zero_slippage=True,
                        )
                        flattened_hl_coins.add(trade.symbol_or_market_id)
                        closed_symbols_summary.append(trade.symbol_or_market_id)
                        closed_count += 1
                    except Exception as exc:
                        unflattened_count += 1
                        logger.error(
                            "[ERROR] Failed to flatten LIVE Hyperliquid trade %s (%s) during halt "
                            "(keeping OPEN in SQLite): %s",
                            trade.order_id,
                            trade.symbol_or_market_id,
                            exc,
                        )
                    continue

                if trade.venue == VenueType.POLYMARKET and self._pm_client is not None:
                    try:
                        token_id = trade.target_token_id or trade.symbol_or_market_id
                        sell_px = max(trade.tick_size, ref_px - trade.tick_size)
                        sell_res = await self._pm_client.place_sell_order(
                            token_id=token_id,
                            size=units,
                            price=sell_px,
                            tick_size=trade.tick_size,
                            neg_risk=trade.neg_risk,
                            execution_mode=trade.execution_mode,
                        )
                        sold_units = safe_decimal(sell_res.get("filled_size"), Decimal("0"))
                        if sold_units <= Decimal("0") or (units - sold_units) > Decimal("0.01"):
                            if Decimal("0") < sold_units < units:
                                remaining_units = (units - sold_units).quantize(Decimal("0.01"))
                                if remaining_units > Decimal("0"):
                                    await self._persist_remaining_filled_units(
                                        trade, remaining_units
                                    )
                            raise RuntimeError(
                                f"Incomplete live Polymarket SELL during halt "
                                f"(filled={sold_units}/{units})"
                            )
                        fill_px = safe_decimal(sell_res.get("price"), sell_px)
                        await self._close_trade_atomically(
                            trade=trade,
                            status=OrderStatus.CLOSED_MANUAL,
                            exit_px=fill_px,
                            close_reason=reason,
                            ref_now=ref_now,
                            zero_slippage=True,
                        )
                        closed_symbols_summary.append(trade.symbol_or_market_id)
                        closed_count += 1
                    except Exception as exc:
                        unflattened_count += 1
                        logger.error(
                            "[ERROR] Failed to flatten LIVE Polymarket trade %s (%s) during halt "
                            "(keeping OPEN in SQLite): %s",
                            trade.order_id,
                            trade.symbol_or_market_id,
                            exc,
                        )
                    continue

                unflattened_count += 1

            # Sweep any orphaned Hyperliquid positions not tracked in SQLite (excluding preserved winners!)
            if self._hl_client is not None:
                try:
                    sz_decimals_by_coin: Dict[str, int] = {}
                    try:
                        for ctx in await self._hl_client.fetch_meta_and_asset_ctxs():
                            sz_decimals_by_coin[ctx.coin] = ctx.sz_decimals
                    except Exception as meta_exc:
                        logger.warning(
                            "[WARN] Failed fetching HL meta for orphan sz_decimals lookup: %s",
                            meta_exc,
                        )
                    ch_state = await self._hl_client.fetch_clearinghouse_state()
                    for entry in ch_state.get("assetPositions", []) or []:
                        pos = entry.get("position", {}) if isinstance(entry, dict) else {}
                        coin = str(pos.get("coin") or "").strip()
                        szi = safe_decimal(pos.get("szi"), Decimal("0"))
                        if (
                            not coin
                            or szi == Decimal("0")
                            or coin in flattened_hl_coins
                            or coin in protected_hl_coins
                        ):
                            continue
                        orphan_px = (
                            (live_prices or {}).get(coin)
                            or safe_decimal(pos.get("entryPx"), Decimal("0"))
                        )
                        if orphan_px > Decimal("0"):
                            coin_sz_dec = sz_decimals_by_coin.get(coin, 2)
                            await self._hl_client.close_position_market(
                                symbol=coin,
                                is_long=(szi > Decimal("0")),
                                size=abs(szi),
                                reference_price=orphan_px,
                                sz_decimals=coin_sz_dec,
                                execution_mode=self._settings.execution_mode,
                            )
                            logger.warning(
                                "[WARN] Flattened orphaned Hyperliquid position %s szi=%s (sz_decimals=%d) during emergency halt",
                                coin,
                                szi,
                                coin_sz_dec,
                            )
                except Exception as exc:
                    logger.warning("[WARN] Orphan HL position sweep skipped during halt: %s", exc)

            if unflattened_count == 0 and not protected_winners and self._ledger_repo is not None:
                await self._ledger_repo.release_all_locked_margin(now_utc=ref_now)
            if preserve_protected_winners:
                summary_msg = (
                    f"[VETO] SMART CIRCUIT BREAKER PROTECTION ({reason}) | "
                    f"Closed: {', '.join(closed_symbols_summary) or 'NONE'} | "
                    f"Preserved risk-free winners: {', '.join(preserved_symbols_summary) or 'NONE'}"
                )
                logger.warning(summary_msg)
                await self._emit_alert(summary_msg)
            return closed_count

        # PAPER mode halt path
        shared_client = self._get_shared_sqlite_client()
        if preserve_protected_winners and open_trades:
            closed_count = 0
            for trade in trades_to_close:
                px = self._resolve_trade_mark_price(trade, lp, live_token_prices)
                exit_px = px if px is not None else trade.entry_price
                await self._close_trade_atomically(
                    trade=trade,
                    status=OrderStatus.CLOSED_MANUAL,
                    exit_px=exit_px,
                    close_reason=reason,
                    ref_now=ref_now,
                )
                closed_symbols_summary.append(trade.symbol_or_market_id)
                closed_count += 1
            if not protected_winners and self._ledger_repo is not None:
                await self._ledger_repo.release_all_locked_margin(now_utc=ref_now)
            summary_msg = (
                f"[VETO] SMART CIRCUIT BREAKER PROTECTION ({reason}) | "
                f"Closed: {', '.join(closed_symbols_summary) or 'NONE'} | "
                f"Preserved risk-free winners: {', '.join(preserved_symbols_summary) or 'NONE'}"
            )
            logger.warning(summary_msg)
            await self._emit_alert(summary_msg)
            return closed_count

        if (live_prices or live_token_prices) and open_trades:
            closed_count = 0
            for trade in open_trades:
                px = self._resolve_trade_mark_price(trade, lp, live_token_prices)
                exit_px = px if px is not None else trade.entry_price
                await self._close_trade_atomically(
                    trade=trade,
                    status=OrderStatus.CLOSED_MANUAL,
                    exit_px=exit_px,
                    close_reason=reason,
                    ref_now=ref_now,
                )
                closed_count += 1
            if self._ledger_repo is not None:
                await self._ledger_repo.release_all_locked_margin(now_utc=ref_now)
            return closed_count

        if shared_client is not None:
            async with shared_client.transaction() as conn:
                cancelled = await self._trade_repo.cancel_all_open_trades(
                    ref_now.isoformat(), conn=conn
                )
                if self._ledger_repo is not None:
                    await self._ledger_repo.release_all_locked_margin(
                        now_utc=ref_now, conn=conn
                    )
                return cancelled

        cancelled = await self._trade_repo.cancel_all_open_trades(ref_now.isoformat())
        if self._ledger_repo is not None:
            await self._ledger_repo.release_all_locked_margin(now_utc=ref_now)
        return cancelled

    @staticmethod
    def _parse_hl_positions(
        clearinghouse_state: Optional[Dict[str, Any]],
    ) -> Dict[str, Dict[str, Any]]:
        if not isinstance(clearinghouse_state, dict):
            return {}
        result: Dict[str, Dict[str, Any]] = {}
        for item in clearinghouse_state.get("assetPositions", []) or []:
            if not isinstance(item, dict):
                continue
            pos = item.get("position")
            if not isinstance(pos, dict):
                continue
            coin = str(pos.get("coin") or "").strip()
            szi = safe_decimal(pos.get("szi"), Decimal("0"))
            if coin and szi != Decimal("0"):
                result[coin] = pos
        return result

    @staticmethod
    def _find_hl_closing_fill(
        trade: TradeRecordDTO,
        hl_user_fills: Optional[List[Dict[str, Any]]],
    ) -> Optional[Dict[str, Any]]:
        """
        Aggregates ALL matching closing fills for a Hyperliquid trade (`sum(closedPnl)`,
        `sum(abs(fee))`, and size-weighted average `px`) so multi-fill SL/TP executions
        are reconciled accurately without truncation.
        """
        if not hl_user_fills:
            return None
        opened_ms = int(trade.opened_at_utc.timestamp() * 1000) - 5_000
        expected_close_side = "A" if trade.direction == SignalDirection.LONG else "B"
        candidates: List[Dict[str, Any]] = []
        for fill in hl_user_fills:
            if not isinstance(fill, dict):
                continue
            if str(fill.get("coin") or "") != trade.symbol_or_market_id:
                continue
            fill_time = int(fill.get("time") or 0)
            if fill_time and fill_time < opened_ms:
                continue
            closed_pnl = safe_decimal(fill.get("closedPnl"), Decimal("0"))
            side = str(fill.get("side") or "")
            if closed_pnl != Decimal("0") or side == expected_close_side:
                candidates.append(fill)
        if not candidates:
            return None

        candidates.sort(key=lambda f: int(f.get("time") or 0), reverse=True)
        total_closed_pnl = Decimal("0.000000")
        total_fee = Decimal("0.000000")
        has_closed_pnl = False
        has_fee = False
        total_sz = Decimal("0")
        weighted_notional = Decimal("0")

        for fill in candidates:
            if fill.get("closedPnl") is not None:
                has_closed_pnl = True
                total_closed_pnl += safe_decimal(fill.get("closedPnl"), Decimal("0"))
            if fill.get("fee") is not None:
                has_fee = True
                total_fee += abs(safe_decimal(fill.get("fee"), Decimal("0")))
            f_px = safe_decimal(fill.get("px"), Decimal("0"))
            f_sz = abs(safe_decimal(fill.get("sz"), Decimal("0")))
            if f_px > Decimal("0") and f_sz > Decimal("0"):
                total_sz += f_sz
                weighted_notional += f_px * f_sz

        if total_sz > Decimal("0"):
            weighted_px = (weighted_notional / total_sz).quantize(
                _USD_PRECISION, rounding=ROUND_HALF_UP
            )
        else:
            weighted_px = safe_decimal(candidates[0].get("px"), Decimal("0"))

        return {
            "coin": trade.symbol_or_market_id,
            "px": str(weighted_px),
            "sz": str(total_sz),
            "side": expected_close_side,
            "time": int(candidates[0].get("time") or 0),
            "closedPnl": str(total_closed_pnl) if has_closed_pnl else None,
            "fee": str(total_fee) if has_fee else None,
            "fill_count": len(candidates),
        }

    def _compute_initial_r_distance(
        self,
        trade: TradeRecordDTO,
        atr_fallback: Optional[Decimal] = None,
    ) -> Decimal:
        """
        Computes invariant 1R distance = abs(entry_price - initial_stop_loss_price),
        falling back safely to ATR * hl_sl_atr_multiplier or current stop distance for
        legacy pre-v2.1.2 rows lacking `initial_stop_loss_price`.
        """
        if trade.initial_stop_loss_price is not None:
            r_init = abs(trade.entry_price - trade.initial_stop_loss_price)
            if r_init > Decimal("0"):
                return r_init
        atr_src = (
            atr_fallback
            if (atr_fallback is not None and atr_fallback > Decimal("0"))
            else trade.initial_atr_14
        )
        if atr_src is not None and atr_src > Decimal("0"):
            return self._settings.hl_sl_atr_multiplier * atr_src
        return abs(trade.entry_price - trade.stop_loss_price)

    def _classify_stop_loss_exit(
        self,
        trade: TradeRecordDTO,
        exit_px: Decimal,
        *,
        exit_embeds_slippage: bool = False,
    ) -> tuple[OrderStatus, str]:
        """
        BOLT v2.1.3 deterministic exit classification when a trade stops out:
        - ratchet_stage >= 2 with net realized_pnl_usd > 0 -> CLOSED_TP_TRAIL (TRAILING_PROFIT_LOCK_HIT)
        - ratchet_stage == 1 (or ratchet_stage >= 2 with tiny scratch at/better than entry)
          -> CLOSED_BE (TRAILING_BE_HIT)
        - Otherwise -> CLOSED_SL (STOP_LOSS_HIT)
        """
        units = (
            trade.filled_units
            if trade.filled_units is not None and trade.filled_units > Decimal("0")
            else trade.position_size_units
        )
        r_dist = self._compute_initial_r_distance(trade)
        init_risk_usd = (r_dist * units).quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)

        est_exit_fee = self.compute_taker_fee_usd(trade.venue, exit_px * units)
        est_total_fees = (trade.fees_paid_usd + est_exit_fee).quantize(
            _USD_PRECISION, rounding=ROUND_HALF_UP
        )
        est_slippage = (
            Decimal("0.000000")
            if exit_embeds_slippage or trade.execution_mode != ExecutionMode.PAPER
            else trade.slippage_est_usd.quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)
        )
        est_net_pnl = (
            self.compute_position_pnl_usd(trade, exit_px)
            - est_total_fees
            - est_slippage
        ).quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)

        is_long_like = trade.direction in (
            SignalDirection.LONG,
            SignalDirection.BUY_YES,
            SignalDirection.BUY_NO,
        )
        exit_at_or_better = (
            (exit_px >= trade.entry_price)
            if is_long_like
            else (exit_px <= trade.entry_price)
        )
        be_band = max(Decimal("0.15"), Decimal("0.20") * init_risk_usd)

        if trade.ratchet_stage >= 2 and est_net_pnl > Decimal("0"):
            return OrderStatus.CLOSED_TP_TRAIL, "TRAILING_PROFIT_LOCK_HIT"

        if trade.ratchet_stage == 1 and (
            exit_at_or_better or abs(est_net_pnl) <= be_band
        ):
            return OrderStatus.CLOSED_BE, "TRAILING_BE_HIT"

        if (
            trade.ratchet_stage >= 2
            and exit_at_or_better
            and abs(est_net_pnl) <= be_band
        ):
            return OrderStatus.CLOSED_BE, "TRAILING_BE_HIT"

        return OrderStatus.CLOSED_SL, "STOP_LOSS_HIT"

    def _compute_paper_sl_trigger_exit(
        self,
        trade: TradeRecordDTO,
    ) -> tuple[Decimal, Decimal]:
        """
        BOLT v2.1.3 Realistic Exchange-Trigger Paper Fill (fixes LTC 60s gap-fill bug):
        Anchors paper stop-loss fills to `trade.stop_loss_price` +/- `PAPER_SL_TRIGGER_SLIPPAGE_BPS`
        (default 8.0 bps) rather than the stale polling price, and returns
        `(exit_px, exit_slippage_telemetry_usd)`.
        """
        units = (
            trade.filled_units
            if trade.filled_units is not None and trade.filled_units > Decimal("0")
            else trade.position_size_units
        )
        slip_frac = Decimal(str(self._settings.paper_sl_trigger_slippage_bps)) / Decimal("10000")
        is_long_like = trade.direction in (
            SignalDirection.LONG,
            SignalDirection.BUY_YES,
            SignalDirection.BUY_NO,
        )
        if is_long_like:
            raw_exit = trade.stop_loss_price * (Decimal("1") - slip_frac)
        else:
            raw_exit = trade.stop_loss_price * (Decimal("1") + slip_frac)

        if trade.venue == VenueType.POLYMARKET:
            tick = (
                trade.tick_size
                if (trade.tick_size.is_finite() and Decimal("0") < trade.tick_size < Decimal("1"))
                else Decimal("0.01")
            )
            exit_px = round_polymarket_price(
                max(tick, raw_exit), tick_size=tick, rounding=ROUND_DOWN
            )
        elif trade.sz_decimals is not None:
            exit_px = round_hyperliquid_price(
                max(Decimal("0.000001"), raw_exit),
                sz_decimals=trade.sz_decimals,
            )
        else:
            exit_px = max(Decimal("0.000001"), raw_exit).quantize(
                _USD_PRECISION, rounding=ROUND_HALF_UP
            )

        slip_telemetry = (abs(trade.stop_loss_price - exit_px) * units).quantize(
            _USD_PRECISION, rounding=ROUND_HALF_UP
        )
        return exit_px, slip_telemetry

    def compute_stepped_ratchet_update(
        self,
        trade: TradeRecordDTO,
        current_px: Decimal,
        atr_fallback: Optional[Decimal] = None,
    ) -> Optional[tuple[Decimal, int, Optional[Decimal], bool]]:
        """
        BOLT v2.1.3 Dynamic Monotonic Stepped Ratchet + Runner:
        - Hyperliquid Engine A (MOMENTUM_BREAKOUT):
          * Stage 1 (>= +1.00R): lock SL at entry +/- max(0.15R, 20 bps fee+slippage floor)
          * Stage 2 (>= +1.45R): lock SL at entry +/- 0.70R
          * Stage 3 (>= +1.85R): floor at entry +/- 1.35R and trail peak by 0.50R
        - Hyperliquid Engine B (MEAN_REVERSION_SQUEEZE):
          * Stage 1 (>= +0.85R): lock SL at entry +/- max(0.15R, 20 bps fee+slippage floor)
          * Stage 2 (>= +1.25R): lock SL at entry +/- 0.65R
        - Polymarket (POLY_EVENT_SNIPER):
          * Stage 1 (unrealized gain >= +35%): lock SL at entry * 1.05
          * Stage 2 (unrealized gain >= +60%): lock SL at entry * 1.25
        Returns `(new_sl, target_stage, new_peak, sl_improved)` if any state advances, else None.
        Enforces strict monotonicity: SL only moves in the favorable direction.
        """
        if not current_px.is_finite() or current_px <= Decimal("0"):
            return None
        if not trade.entry_price.is_finite() or trade.entry_price <= Decimal("0"):
            return None

        current_stage = int(trade.ratchet_stage or 0)
        current_sl = trade.stop_loss_price
        prev_peak = trade.runner_peak_price

        # Polymarket Stepped Profit-Lock Ratchet (BOLT v2.1.3)
        if trade.venue == VenueType.POLYMARKET:
            if (
                trade.strategy_type == StrategyType.POLY_STRUCTURAL_ARB
                or trade.direction not in (SignalDirection.BUY_YES, SignalDirection.BUY_NO)
            ):
                return None
            gain_pct = (current_px - trade.entry_price) / trade.entry_price
            target_stage = current_stage
            if gain_pct >= self._settings.pm_ratchet_s2_pct:
                target_stage = max(target_stage, 2)
            elif gain_pct >= self._settings.pm_ratchet_s1_pct:
                target_stage = max(target_stage, 1)
            if target_stage <= 0:
                return None

            tick = (
                trade.tick_size
                if (trade.tick_size.is_finite() and Decimal("0") < trade.tick_size < Decimal("1"))
                else Decimal("0.01")
            )
            if target_stage >= 2:
                raw_pm_sl = min(Decimal("0.98"), trade.entry_price * Decimal("1.25"))
            else:
                raw_pm_sl = min(
                    Decimal("0.98"),
                    max(trade.entry_price + tick, trade.entry_price * Decimal("1.05")),
                )
            rounded_pm_sl = round_polymarket_price(
                raw_pm_sl, tick_size=tick, rounding=ROUND_HALF_UP
            )
            sl_improved = rounded_pm_sl > current_sl
            new_sl = rounded_pm_sl if sl_improved else current_sl
            if not sl_improved and target_stage <= current_stage:
                return None
            return new_sl, target_stage, prev_peak, sl_improved

        if trade.venue != VenueType.HYPERLIQUID:
            return None
        if trade.direction not in (SignalDirection.LONG, SignalDirection.SHORT):
            return None

        r_dist = self._compute_initial_r_distance(trade, atr_fallback=atr_fallback)
        if r_dist <= Decimal("0"):
            return None

        is_long = trade.direction == SignalDirection.LONG
        signed_move = (
            (current_px - trade.entry_price)
            if is_long
            else (trade.entry_price - current_px)
        )
        pnl_r = signed_move / r_dist

        is_mean_rev = trade.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
        min_be_fee_floor = trade.entry_price * Decimal("0.0020")

        if is_mean_rev:
            target_stage = current_stage
            if pnl_r >= self._settings.mr_ratchet_s2_trigger_r:
                target_stage = max(target_stage, 2)
            elif pnl_r >= self._settings.mr_ratchet_s1_trigger_r:
                target_stage = max(target_stage, 1)
            if target_stage <= 0:
                return None

            if target_stage >= 2:
                lock_offset = self._settings.mr_ratchet_s2_lock_r * r_dist
            else:
                lock_offset = max(
                    self._settings.mr_ratchet_s1_lock_r * r_dist,
                    min_be_fee_floor,
                )
            raw_candidate = (
                (trade.entry_price + lock_offset)
                if is_long
                else (trade.entry_price - lock_offset)
            )
            new_peak = prev_peak
        else:
            target_stage = current_stage
            if pnl_r >= self._settings.ratchet_s3_trigger_r:
                target_stage = max(target_stage, 3)
            elif pnl_r >= self._settings.ratchet_s2_trigger_r:
                target_stage = max(target_stage, 2)
            elif pnl_r >= self._settings.ratchet_s1_trigger_r:
                target_stage = max(target_stage, 1)
            if target_stage <= 0:
                return None

            if target_stage == 1:
                lock_offset = max(
                    self._settings.ratchet_s1_lock_r * r_dist,
                    min_be_fee_floor,
                )
                raw_candidate = (
                    (trade.entry_price + lock_offset)
                    if is_long
                    else (trade.entry_price - lock_offset)
                )
                new_peak = prev_peak
            elif target_stage == 2:
                raw_candidate = (
                    (trade.entry_price + self._settings.ratchet_s2_lock_r * r_dist)
                    if is_long
                    else (trade.entry_price - self._settings.ratchet_s2_lock_r * r_dist)
                )
                new_peak = prev_peak
            else:
                if is_long:
                    new_peak = (
                        max(prev_peak, current_px)
                        if prev_peak is not None
                        else current_px
                    )
                    floor_px = trade.entry_price + self._settings.ratchet_s3_floor_r * r_dist
                    trail_px = new_peak - self._settings.ratchet_s3_trail_offset_r * r_dist
                    raw_candidate = max(current_sl, floor_px, trail_px)
                else:
                    new_peak = (
                        min(prev_peak, current_px)
                        if prev_peak is not None
                        else current_px
                    )
                    floor_px = trade.entry_price - self._settings.ratchet_s3_floor_r * r_dist
                    trail_px = new_peak + self._settings.ratchet_s3_trail_offset_r * r_dist
                    raw_candidate = min(current_sl, floor_px, trail_px)

        if raw_candidate <= Decimal("0"):
            return None

        rounded_candidate = (
            round_hyperliquid_price(raw_candidate, sz_decimals=trade.sz_decimals)
            if trade.sz_decimals is not None
            else raw_candidate.quantize(_USD_PRECISION, rounding=ROUND_HALF_UP)
        )

        if is_long:
            sl_improved = rounded_candidate > current_sl
            new_sl = rounded_candidate if sl_improved else current_sl
        else:
            sl_improved = Decimal("0") < rounded_candidate < current_sl
            new_sl = rounded_candidate if sl_improved else current_sl

        peak_improved = new_peak is not None and (
            prev_peak is None
            or (is_long and new_peak > prev_peak)
            or ((not is_long) and new_peak < prev_peak)
        )

        if not sl_improved and target_stage <= current_stage and not peak_improved:
            return None

        return new_sl, target_stage, new_peak, sl_improved

    async def reconcile_open_positions(
        self,
        live_prices: Dict[str, Decimal],
        atr_by_symbol: Optional[Dict[str, Decimal]] = None,
        now_utc: Optional[datetime] = None,
        live_token_prices: Optional[Dict[str, Decimal]] = None,
        resolved_markets: Optional[Dict[str, str]] = None,
        hl_clearinghouse_state: Optional[Dict[str, Any]] = None,
        hl_open_orders: Optional[List[Dict[str, Any]]] = None,
        hl_user_fills: Optional[List[Dict[str, Any]]] = None,
        pm_positions: Optional[List[Dict[str, Any]]] = None,
        pm_open_orders: Optional[List[Dict[str, Any]]] = None,
    ) -> List[TradeRecordDTO]:
        """
        Monitors all OPEN positions across Hyperliquid and Polymarket (both PAPER and LIVE):
        - Live Hyperliquid: reconciles against `clearinghouseState`, `openOrders`, and `userFills`,
          detects on-exchange SL/TP fills, cancels orphaned trigger legs, alerts on missing SL,
          upgrades on-exchange trailing SL via `replace_stop_loss_trigger()`, and dispatches
          `close_position_market()` if a failsafe exit is required.
        - Live Polymarket: reconciles against Gamma resolution outcomes (`closed=True`), Data API
          held positions, and dispatches live CLOB `SELL` exit orders with `neg_risk`/`tick_size`
          when SL/TP thresholds are reached.
        - Paper Mode: realistic mark-to-market MFE/MAE, gap-through SL fills, TP fills, Polymarket
          resolution settlement, and virtual +1.25R breakeven trailing stop.
        """
        ref_now = now_utc or datetime.now(timezone.utc)
        open_trades = await self._trade_repo.list_open_trades()
        closed_or_updated: List[TradeRecordDTO] = []

        hl_pos_map = self._parse_hl_positions(hl_clearinghouse_state)
        hl_open_oids: set[str] = {
            str(o.get("oid"))
            for o in (hl_open_orders or [])
            if isinstance(o, dict) and o.get("oid") is not None
        }
        pm_held_by_token: Dict[str, Decimal] = {}
        for pos in pm_positions or []:
            if not isinstance(pos, dict):
                continue
            tid = str(pos.get("asset") or pos.get("token_id") or pos.get("tokenId") or "").strip()
            sz = safe_decimal(pos.get("size") or pos.get("balance"), Decimal("0"))
            if tid:
                pm_held_by_token[tid] = pm_held_by_token.get(tid, Decimal("0")) + sz
        pm_open_token_ids: set[str] = {
            str(o.get("asset_id") or o.get("token_id") or "")
            for o in (pm_open_orders or [])
            if isinstance(o, dict)
        }

        for trade in open_trades:
            is_live_trade = trade.execution_mode != ExecutionMode.PAPER
            current_px = self._resolve_trade_mark_price(
                trade, live_prices, live_token_prices
            )

            # 1. LIVE Hyperliquid exchange-state reconciliation
            if is_live_trade and trade.venue == VenueType.HYPERLIQUID and hl_clearinghouse_state is not None:
                if trade.symbol_or_market_id not in hl_pos_map:
                    # Position is already flat on Hyperliquid (SL/TP trigger or manual close filled)
                    closing_fill = self._find_hl_closing_fill(trade, hl_user_fills)
                    fill_px = (
                        safe_decimal(closing_fill.get("px"), current_px or trade.entry_price)
                        if closing_fill
                        else (current_px or trade.entry_price)
                    )
                    fill_fee = (
                        abs(safe_decimal(closing_fill.get("fee"), Decimal("0")))
                        if closing_fill and closing_fill.get("fee") is not None
                        else None
                    )
                    fill_pnl = (
                        safe_decimal(closing_fill.get("closedPnl"), Decimal("0"))
                        - (fill_fee or Decimal("0"))
                        - trade.fees_paid_usd
                        if closing_fill and closing_fill.get("closedPnl") is not None
                        else None
                    )

                    # Cancel any surviving orphan SL/TP trigger orders
                    if self._hl_client is not None:
                        for orphan_oid in (trade.sl_order_id, trade.tp_order_id):
                            if orphan_oid and (not hl_open_oids or orphan_oid in hl_open_oids):
                                try:
                                    await self._hl_client.cancel_order(
                                        trade.symbol_or_market_id,
                                        orphan_oid,
                                        execution_mode=trade.execution_mode,
                                    )
                                except Exception as exc:
                                    logger.warning(
                                        "[WARN] Failed cancelling orphan HL trigger oid=%s: %s",
                                        orphan_oid,
                                        exc,
                                    )

                    est_pnl = (
                        fill_pnl
                        if fill_pnl is not None
                        else self.compute_position_pnl_usd(trade, fill_px)
                    )
                    is_long_live = trade.direction == SignalDirection.LONG
                    r_dist_live = self._compute_initial_r_distance(trade)
                    units_live = (
                        trade.filled_units
                        if trade.filled_units is not None and trade.filled_units > Decimal("0")
                        else trade.position_size_units
                    )
                    init_risk_live = (r_dist_live * units_live).quantize(
                        _USD_PRECISION, rounding=ROUND_HALF_UP
                    )
                    be_band_live = max(Decimal("0.15"), Decimal("0.20") * init_risk_live)
                    hit_tp_live = (
                        (fill_px >= trade.take_profit_price)
                        if is_long_live
                        else (fill_px <= trade.take_profit_price)
                    )
                    near_sl_live = (
                        (fill_px <= trade.stop_loss_price * Decimal("1.005"))
                        if is_long_live
                        else (fill_px >= trade.stop_loss_price * Decimal("0.995"))
                    )
                    if (
                        trade.ratchet_stage == 1
                        and not hit_tp_live
                        and (near_sl_live or abs(est_pnl) <= be_band_live)
                    ):
                        reconcile_status = OrderStatus.CLOSED_BE
                        reconcile_reason = "TRAILING_BE_HIT"
                    elif (
                        trade.ratchet_stage >= 2
                        and est_pnl > Decimal("0")
                        and not hit_tp_live
                        and near_sl_live
                    ):
                        reconcile_status = OrderStatus.CLOSED_TP_TRAIL
                        reconcile_reason = "TRAILING_PROFIT_LOCK_HIT"
                    elif est_pnl > Decimal("0"):
                        reconcile_status = OrderStatus.CLOSED_TP
                        reconcile_reason = "EXCHANGE_TP_OR_PROFIT_FILL"
                    else:
                        reconcile_status = OrderStatus.CLOSED_SL
                        reconcile_reason = "EXCHANGE_SL_OR_LOSS_FILL"

                    closed_dto = await self._close_trade_atomically(
                        trade=trade,
                        status=reconcile_status,
                        exit_px=fill_px,
                        close_reason=reconcile_reason,
                        ref_now=ref_now,
                        override_net_pnl_usd=fill_pnl,
                        override_exit_fee_usd=fill_fee,
                        zero_slippage=True,
                    )
                    if closed_dto is not None:
                        closed_or_updated.append(closed_dto)
                    logger.info(
                        "[ORDER] Reconciled LIVE closed HL trade %s (%s) status=%s exit=%s",
                        trade.order_id,
                        trade.symbol_or_market_id,
                        reconcile_status.value,
                        fill_px,
                    )
                    continue

                if hl_open_orders is not None and trade.sl_order_id and trade.sl_order_id not in hl_open_oids:
                    logger.error(
                        "[ERROR] Exchange drift on LIVE HL trade %s (%s): SL trigger oid=%s missing from openOrders -> re-hedging immediately",
                        trade.order_id,
                        trade.symbol_or_market_id,
                        trade.sl_order_id,
                    )
                    await self._emit_alert(
                        f"[VETO] URGENT LIVE SL MISSING: {trade.symbol_or_market_id} ({trade.order_id}) "
                        f"expected sl_oid={trade.sl_order_id} absent from Hyperliquid openOrders. "
                        f"Attempting immediate protective SL re-hedge at {trade.stop_loss_price}."
                    )
                    if self._hl_client is not None:
                        try:
                            pos_dict = hl_pos_map.get(trade.symbol_or_market_id, {})
                            live_szi = abs(safe_decimal(pos_dict.get("szi"), Decimal("0")))
                            rehedge_sz = (
                                live_szi
                                if live_szi > Decimal("0")
                                else (
                                    trade.filled_units
                                    if trade.filled_units is not None and trade.filled_units > Decimal("0")
                                    else trade.position_size_units
                                )
                            )
                            rehedge_res = await self._hl_client.replace_stop_loss_trigger(
                                symbol=trade.symbol_or_market_id,
                                is_long=(trade.direction == SignalDirection.LONG),
                                size=rehedge_sz,
                                new_stop_price=trade.stop_loss_price,
                                sz_decimals=(
                                    trade.sz_decimals if trade.sz_decimals is not None else 2
                                ),
                                old_sl_order_id=None,
                                order_id=f"{trade.order_id}-rehedge",
                                execution_mode=trade.execution_mode,
                            )
                            restored_sl_oid = (
                                str(rehedge_res["sl_order_id"])
                                if rehedge_res.get("sl_order_id")
                                else None
                            )
                            if restored_sl_oid:
                                await self._trade_repo.update_stop_loss(
                                    trade.order_id,
                                    trade.stop_loss_price,
                                    sl_order_id=restored_sl_oid,
                                )
                                trade = trade.model_copy(
                                    update={"sl_order_id": restored_sl_oid}
                                )
                            await self._emit_alert(
                                f"[ORDER] LIVE SL RE-HEDGED: {trade.symbol_or_market_id} ({trade.order_id}) "
                                f"restored sl_oid={restored_sl_oid} at {trade.stop_loss_price}"
                            )
                        except Exception as rehedge_exc:
                            logger.error(
                                "[ERROR] Failed to re-hedge missing LIVE SL for %s (%s): %s",
                                trade.order_id,
                                trade.symbol_or_market_id,
                                rehedge_exc,
                            )
                            await self._emit_alert(
                                f"[ERROR] CRITICAL: LIVE SL re-hedge FAILED for "
                                f"{trade.symbol_or_market_id} ({trade.order_id}): {rehedge_exc}"
                            )

            # 2. Check Polymarket binary resolution first (both PAPER and LIVE)
            hit_status: Optional[OrderStatus] = None
            exit_px: Optional[Decimal] = None
            close_reason_override: Optional[str] = None

            if (
                trade.venue == VenueType.POLYMARKET
                and resolved_markets
                and trade.symbol_or_market_id in resolved_markets
            ):
                winning = resolved_markets[trade.symbol_or_market_id].upper()
                if winning in ("YES", "NO"):
                    won = (
                        (trade.direction == SignalDirection.BUY_YES and winning == "YES")
                        or (trade.direction == SignalDirection.BUY_NO and winning == "NO")
                    )
                    exit_px = Decimal("1.00") if won else Decimal("0.00")
                    hit_status = OrderStatus.CLOSED_TP if won else OrderStatus.CLOSED_SL
                    close_reason_override = f"MARKET_RESOLVED_{winning}"
                    if is_live_trade and self._pm_client is not None and trade.exchange_order_id:
                        try:
                            await self._pm_client.cancel_order(
                                trade.exchange_order_id,
                                execution_mode=trade.execution_mode,
                            )
                        except Exception:
                            pass

            # 3. LIVE Polymarket external flat position check
            if (
                hit_status is None
                and is_live_trade
                and trade.venue == VenueType.POLYMARKET
                and pm_positions is not None
                and trade.target_token_id
                and pm_held_by_token.get(trade.target_token_id, Decimal("0")) <= Decimal("0")
                and trade.target_token_id not in pm_open_token_ids
            ):
                exit_px = current_px if current_px is not None else trade.entry_price
                est_pnl = self.compute_position_pnl_usd(trade, exit_px)
                hit_status = OrderStatus.CLOSED_TP if est_pnl > Decimal("0") else OrderStatus.CLOSED_MANUAL
                close_reason_override = "EXCHANGE_POSITION_FLAT"

            if hit_status is None and current_px is None:
                continue

            new_mfe, new_mae = trade.max_favorable_excursion_pct, trade.max_adverse_excursion_pct
            if current_px is not None:
                new_mfe, new_mae = self.compute_updated_excursions(trade, current_px)
                if (
                    new_mfe != trade.max_favorable_excursion_pct
                    or new_mae != trade.max_adverse_excursion_pct
                ):
                    await self._trade_repo.update_excursions(trade.order_id, new_mfe, new_mae)

            # 4. Check TP / SL thresholds (BOLT v2.1.3 realistic exchange-trigger SL fill in PAPER mode)
            paper_sl_slip_telemetry: Optional[Decimal] = None
            paper_sl_embeds_slippage: bool = False
            if hit_status is None and current_px is not None:
                if trade.direction in (
                    SignalDirection.LONG,
                    SignalDirection.BUY_YES,
                    SignalDirection.BUY_NO,
                ):
                    if current_px <= trade.stop_loss_price:
                        if not is_live_trade:
                            exit_px, paper_sl_slip_telemetry = self._compute_paper_sl_trigger_exit(
                                trade
                            )
                            paper_sl_embeds_slippage = True
                        else:
                            exit_px = min(current_px, trade.stop_loss_price)
                        hit_status, close_reason_override = self._classify_stop_loss_exit(
                            trade,
                            exit_px,
                            exit_embeds_slippage=paper_sl_embeds_slippage,
                        )
                    elif current_px >= trade.take_profit_price:
                        hit_status = OrderStatus.CLOSED_TP
                        exit_px = trade.take_profit_price
                elif trade.direction == SignalDirection.SHORT:
                    if current_px >= trade.stop_loss_price:
                        if not is_live_trade:
                            exit_px, paper_sl_slip_telemetry = self._compute_paper_sl_trigger_exit(
                                trade
                            )
                            paper_sl_embeds_slippage = True
                        else:
                            exit_px = max(current_px, trade.stop_loss_price)
                        hit_status, close_reason_override = self._classify_stop_loss_exit(
                            trade,
                            exit_px,
                            exit_embeds_slippage=paper_sl_embeds_slippage,
                        )
                    elif current_px <= trade.take_profit_price:
                        hit_status = OrderStatus.CLOSED_TP
                        exit_px = trade.take_profit_price

            # 4b. Hyperliquid Stagnation Time-Stop (default >= 18h with unrealized PnL in [-0.30R, +0.40R])
            # Exempt active Stage 2/3 runner positions (ratchet_stage >= 2) from stagnation time-stop.
            if (
                hit_status is None
                and trade.venue == VenueType.HYPERLIQUID
                and trade.ratchet_stage < 2
                and current_px is not None
            ):
                hold_hours = (ref_now - trade.opened_at_utc).total_seconds() / 3600.0
                if hold_hours >= float(self._settings.hl_max_hold_hours_stagnant):
                    r_dist = self._compute_initial_r_distance(trade)
                    if r_dist > Decimal("0"):
                        signed_move = (
                            (current_px - trade.entry_price)
                            if trade.direction == SignalDirection.LONG
                            else (trade.entry_price - current_px)
                        )
                        pnl_r = float(signed_move / r_dist)
                        if -0.30 <= pnl_r <= 0.40:
                            hit_status = OrderStatus.CLOSED_MANUAL
                            exit_px = current_px
                            close_reason_override = "TIME_STOP_STAGNANT"
                            logger.info(
                                "[ORDER] Triggering TIME_STOP_STAGNANT for %s (%s): held=%.1fh pnl_r=%+.2fR",
                                trade.order_id,
                                trade.symbol_or_market_id,
                                hold_hours,
                                pnl_r,
                            )

            if hit_status is not None and exit_px is not None:
                # For LIVE exits not already settled by market resolution/external flat, execute live exit FIRST
                local_exit_reasons = (
                    None,
                    "STOP_LOSS_HIT",
                    "TAKE_PROFIT_HIT",
                    "TIME_STOP_STAGNANT",
                    "TRAILING_BE_HIT",
                    "TRAILING_PROFIT_LOCK_HIT",
                )
                needs_live_exit = close_reason_override in local_exit_reasons
                if is_live_trade and needs_live_exit:
                    units = (
                        trade.filled_units
                        if trade.filled_units is not None and trade.filled_units > Decimal("0")
                        else trade.position_size_units
                    )
                    if trade.venue == VenueType.POLYMARKET and self._pm_client is not None:
                        try:
                            token_id = trade.target_token_id or trade.symbol_or_market_id
                            sell_res = await self._pm_client.place_sell_order(
                                token_id=token_id,
                                size=units,
                                price=exit_px,
                                tick_size=trade.tick_size,
                                neg_risk=trade.neg_risk,
                                execution_mode=trade.execution_mode,
                            )
                            sold_units = safe_decimal(sell_res.get("filled_size"), Decimal("0"))
                            if sold_units <= Decimal("0") or (units - sold_units) > Decimal("0.01"):
                                if Decimal("0") < sold_units < units:
                                    remaining_units = (units - sold_units).quantize(
                                        Decimal("0.01")
                                    )
                                    if remaining_units > Decimal("0"):
                                        await self._persist_remaining_filled_units(
                                            trade, remaining_units
                                        )
                                raise RuntimeError(
                                    f"Incomplete live Polymarket SELL exit "
                                    f"(filled={sold_units}/{units})"
                                )
                            exit_px = safe_decimal(sell_res.get("price"), exit_px)
                        except Exception as exc:
                            logger.error(
                                "[ERROR] Live Polymarket SELL exit failed for %s (%s); keeping OPEN to retry: %s",
                                trade.order_id,
                                trade.symbol_or_market_id,
                                exc,
                            )
                            continue
                    elif trade.venue == VenueType.HYPERLIQUID and self._hl_client is not None:
                        try:
                            close_res = await self._hl_client.close_position_market(
                                symbol=trade.symbol_or_market_id,
                                is_long=(trade.direction == SignalDirection.LONG),
                                size=units,
                                reference_price=current_px or exit_px,
                                sz_decimals=(trade.sz_decimals if trade.sz_decimals is not None else 2),
                                execution_mode=trade.execution_mode,
                            )
                            exit_px = safe_decimal(close_res.get("avg_px"), exit_px)
                            for trig_oid in (trade.sl_order_id, trade.tp_order_id):
                                if trig_oid:
                                    try:
                                        await self._hl_client.cancel_order(
                                            trade.symbol_or_market_id,
                                            trig_oid,
                                            execution_mode=trade.execution_mode,
                                        )
                                    except Exception:
                                        pass
                        except Exception as exc:
                            logger.error(
                                "[ERROR] Live Hyperliquid failsafe close failed for %s (%s); keeping OPEN to retry: %s",
                                trade.order_id,
                                trade.symbol_or_market_id,
                                exc,
                            )
                            continue

                close_reason = close_reason_override or (
                    "TAKE_PROFIT_HIT"
                    if hit_status == OrderStatus.CLOSED_TP
                    else "STOP_LOSS_HIT"
                )
                updated_trade = await self._close_trade_atomically(
                    trade=trade,
                    status=hit_status,
                    exit_px=exit_px,
                    close_reason=close_reason,
                    ref_now=ref_now,
                    zero_slippage=(close_reason_override not in local_exit_reasons),
                    recorded_slippage_usd=paper_sl_slip_telemetry,
                    deduct_slippage_from_pnl=(not paper_sl_embeds_slippage),
                )
                if updated_trade is not None:
                    closed_or_updated.append(updated_trade)
                    logger.info(
                        "[ORDER] Closed trade %s (%s) status=%s exit=%s net_pnl=%s fees=%s mfe=%.2f%% mae=%.2f%%",
                        trade.order_id,
                        trade.symbol_or_market_id,
                        hit_status.value,
                        exit_px,
                        updated_trade.realized_pnl_usd,
                        updated_trade.fees_paid_usd,
                        new_mfe,
                        new_mae,
                    )
                continue

            # 5. Dynamic Monotonic Stepped Ratchet (HL 3-Stage Engine A / 2-Stage Engine B + PM +35%/+60% Lock)
            if trade.venue in (VenueType.HYPERLIQUID, VenueType.POLYMARKET) and current_px is not None:
                atr_fb = (
                    atr_by_symbol[trade.symbol_or_market_id]
                    if (atr_by_symbol and trade.symbol_or_market_id in atr_by_symbol)
                    else None
                )
                ratchet = self.compute_stepped_ratchet_update(
                    trade=trade,
                    current_px=current_px,
                    atr_fallback=atr_fb,
                )
                if ratchet is not None:
                    new_sl, target_stage, new_peak, sl_improved = ratchet
                    new_sl_oid: Optional[str] = None
                    r_dist_live = self._compute_initial_r_distance(
                        trade, atr_fallback=atr_fb
                    )
                    material_live_move = sl_improved and (
                        target_stage > trade.ratchet_stage
                        or (
                            r_dist_live > Decimal("0")
                            and abs(new_sl - trade.stop_loss_price)
                            >= Decimal("0.01") * r_dist_live
                        )
                    )
                    if (
                        is_live_trade
                        and trade.venue == VenueType.HYPERLIQUID
                        and self._hl_client is not None
                        and material_live_move
                    ):
                        try:
                            units = (
                                trade.filled_units
                                if trade.filled_units is not None
                                and trade.filled_units > Decimal("0")
                                else trade.position_size_units
                            )
                            rep = await self._hl_client.replace_stop_loss_trigger(
                                symbol=trade.symbol_or_market_id,
                                is_long=(trade.direction == SignalDirection.LONG),
                                size=units,
                                new_stop_price=new_sl,
                                sz_decimals=(
                                    trade.sz_decimals if trade.sz_decimals is not None else 2
                                ),
                                old_sl_order_id=trade.sl_order_id,
                                order_id=trade.order_id,
                                execution_mode=trade.execution_mode,
                            )
                            if rep.get("sl_order_id"):
                                new_sl_oid = str(rep["sl_order_id"])
                        except Exception as exc:
                            logger.error(
                                "[ERROR] Live Hyperliquid ratchet SL replacement failed for %s: %s",
                                trade.order_id,
                                exc,
                            )
                            continue

                    persisted_sl = (
                        new_sl
                        if (not is_live_trade or material_live_move)
                        else trade.stop_loss_price
                    )
                    await self._trade_repo.update_stop_loss(
                        trade.order_id,
                        persisted_sl,
                        trailing_be_activated=(True if target_stage >= 1 else trade.trailing_be_activated),
                        sl_order_id=new_sl_oid,
                        ratchet_stage=target_stage,
                        runner_peak_price=new_peak,
                    )
                    updated_trade = await self._trade_repo.get_trade(trade.order_id)
                    if updated_trade is not None:
                        closed_or_updated.append(updated_trade)
                    logger.info(
                        "[ORDER] Stepped ratchet updated %s (%s): stage=%d->%d sl=%s->%s peak=%s sl_oid=%s",
                        trade.order_id,
                        trade.symbol_or_market_id,
                        trade.ratchet_stage,
                        target_stage,
                        trade.stop_loss_price,
                        persisted_sl,
                        new_peak,
                        new_sl_oid,
                    )

        return closed_or_updated
