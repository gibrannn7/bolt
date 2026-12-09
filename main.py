import argparse
import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
import signal
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config.settings import (
    Settings,
    _is_valid_non_zero_evm_address,
    get_settings,
    install_secret_redaction_filter,
)
from src.domain.dtos import (
    AIVerificationResultDTO,
    AccountLedgerDTO,
    ApprovedOrderDTO,
    MacroRadarStateDTO,
    MarketAnomalyDTO,
    RiskStateDTO,
    TradeRecordDTO,
)
from src.domain.enums import ExecutionMode, MacroBias, SignalDirection, StrategyType, VenueType
from src.infrastructure.db.audit_exporter import export_audit_report_csv
from src.infrastructure.db.repositories import (
    AIVerificationRepository,
    AccountLedgerRepository,
    AnomalyRepository,
    BrierRepository,
    FunnelMetricsRepository,
    HazardBlacklistRepository,
    MacroRadarRepository,
    OISnapshotRepository,
    PendingApprovalRepository,
    PolymarketSnapshotRepository,
    RiskStateRepository,
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.infrastructure.llm.router import DeepSeekRouter, XAIResponsesRouter
from src.infrastructure.notifications.telegram_bot import TelegramBotC2
from src.infrastructure.telemetry.event_bus import TelemetryEventBus
from src.infrastructure.venues.hyperliquid_client import HyperliquidClient
from src.infrastructure.venues.polymarket_client import PolymarketClient
from src.use_cases.ai_radar_service import AiRadarService
from src.use_cases.engine_c_cross_sectional import EngineCCrossSectional
from src.use_cases.gate1_quant_filter import (
    Gate1QuantFilter,
    calculate_atr_14,
    calculate_directional_clv,
    calculate_rsi_14,
)
from src.use_cases.gate2_ai_verifier import Gate2AIVerifier
from src.use_cases.gate3_risk_engine import Gate3RiskEngine
from src.use_cases.portfolio_manager import PortfolioManager

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
ROTATING_LOG_MAX_BYTES = 5_242_880
ROTATING_LOG_BACKUP_COUNT = 5

logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
)
logger = logging.getLogger("bolt.main")


def configure_rotating_file_logging(
    settings: Settings,
    log_file_path: Optional[Path] = None,
) -> RotatingFileHandler:
    """
    Configures a UTF-8 RotatingFileHandler (`logs/bolt.log`, 5 MB x 5 backups)
    protected by SecretRedactingFilter on the root logger.
    """
    target_path = log_file_path or (Path(settings.logs_dir) / "bolt.log")
    target_path.parent.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger()
    if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
        root_logger.setLevel(logging.INFO)
    for existing in list(root_logger.handlers):
        if getattr(existing, "_bolt_rotating_file_handler", False):
            root_logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    handler = RotatingFileHandler(
        filename=str(target_path),
        maxBytes=ROTATING_LOG_MAX_BYTES,
        backupCount=ROTATING_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    setattr(handler, "_bolt_rotating_file_handler", True)
    root_logger.addHandler(handler)
    install_secret_redaction_filter(settings)
    return handler


async def _wait_or_stop(stop_event: asyncio.Event, timeout_sec: float) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        pass


class BoltEngineOrchestrator:
    """
    Master async orchestrator connecting the 3-Gate Quantitative & Adversarial AI Funnel:
    - Gate 1: Hyperliquid (5m scan) & Polymarket (10m scan) Deterministic Microstructure Filter
    - Gate 2: Hybrid xAI Grok-4.7 Live Search + Google Gemini Decision-1 Calibrated Judge
    - Gate 3: Volatility/Kelly Position Sizer, 70/30 Venue Allocation Cap, & Persistent 24h Circuit Breaker
    - Execution & Telemetry: Atomic Portfolio Manager, Live Exchange Reconciliation, Persistent SEMI_AUTO TTL,
      SQLite WAL, & Authenticated Telegram C2 Polling
    """

    HYPERLIQUID_SCAN_INTERVAL_SEC: int = 300
    POLYMARKET_SCAN_INTERVAL_SEC: int = 600
    RECONCILE_INTERVAL_SEC: int = 60
    DIGEST_CHECK_INTERVAL_SEC: int = 60
    EMPTY_BOOK_ORPHAN_CHECK_INTERVAL_TICKS: int = 5

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self._file_log_handler: Optional[RotatingFileHandler] = (
            configure_rotating_file_logging(self.settings)
        )

        self.db_client = SQLiteClient(self.settings.sqlite_db_path)
        self._initialized: bool = False
        self._shutdown_done: bool = False
        self._funnel_lock = asyncio.Lock()
        self._quota_lock = asyncio.Lock()
        self._gate2_semaphore = asyncio.Semaphore(3)
        self._in_flight_ai_calls: int = 0
        self._latest_live_prices: Dict[str, Decimal] = {}
        self._latest_pm_token_prices: Dict[str, Decimal] = {}
        self._empty_reconcile_ticks: int = 0

        self.ledger_repo = AccountLedgerRepository(self.db_client)
        self.risk_state_repo = RiskStateRepository(self.db_client)
        self.oi_repo = OISnapshotRepository(self.db_client)
        self.pm_snapshot_repo = PolymarketSnapshotRepository(self.db_client)
        self.anomaly_repo = AnomalyRepository(self.db_client)
        self.verification_repo = AIVerificationRepository(self.db_client)
        self.trade_repo = TradeRepository(self.db_client)
        self.brier_repo = BrierRepository(self.db_client)
        self.pending_approval_repo = PendingApprovalRepository(self.db_client)
        self.funnel_metrics_repo = FunnelMetricsRepository(self.db_client)
        self.hazard_repo = HazardBlacklistRepository(self.db_client)
        self.macro_radar_repo = MacroRadarRepository(self.db_client)

        self.hl_client = HyperliquidClient(
            settings=self.settings,
            oi_repository=self.oi_repo,
        )
        self.pm_client = PolymarketClient(settings=self.settings)
        self.llm_router = DeepSeekRouter(settings=self.settings)

        resolved_telemetry_path = self.settings.telemetry_events_path
        if (
            self.settings.sqlite_db_path
            and self.settings.sqlite_db_path != ":memory:"
            and resolved_telemetry_path == "data/telemetry_events.jsonl"
            and Path(self.settings.sqlite_db_path) != Path("data/bolt.db")
        ):
            resolved_telemetry_path = str(
                Path(self.settings.sqlite_db_path).parent / "telemetry_events.jsonl"
            )
        self.telemetry_bus = TelemetryEventBus(
            events_path=resolved_telemetry_path,
            max_events=self.settings.telemetry_max_events,
        )

        self.ai_radar = AiRadarService(
            llm_router=self.llm_router,
            hazard_repo=self.hazard_repo,
            macro_repo=self.macro_radar_repo,
            telemetry_bus=self.telemetry_bus,
            interval_minutes=self.settings.ai_radar_interval_minutes,
        )
        self.engine_c = EngineCCrossSectional(
            hyperliquid_client=self.hl_client,
            ai_radar=self.ai_radar,
            telemetry_bus=self.telemetry_bus,
            hl_sl_atr_multiplier=self.settings.hl_sl_atr_multiplier,
            min_hold_hours=float(self.settings.engine_c_min_hold_hours),
            hold_top_k=self.settings.engine_c_hold_top_k,
            min_zscore_spread=self.settings.engine_c_min_zscore_spread,
        )

        self.gate1 = Gate1QuantFilter(
            hyperliquid_client=self.hl_client,
            polymarket_client=self.pm_client,
            pm_snapshot_repo=self.pm_snapshot_repo,
            hl_min_rvol=self.settings.hl_min_rvol,
            hl_min_oi_delta_1h=self.settings.hl_min_oi_delta_1h,
            hl_sl_atr_multiplier=self.settings.hl_sl_atr_multiplier,
            hl_min_sl_distance_pct=self.settings.hl_min_sl_distance_pct,
            hl_max_sl_distance_pct=self.settings.hl_max_sl_distance_pct,
            hl_min_adx_15m=self.settings.hl_min_adx_15m,
            hl_require_1h_ema_trend=self.settings.hl_require_1h_ema_trend,
            hl_donchian_breakout_bars=self.settings.hl_donchian_breakout_bars,
            hl_max_climax_rvol=self.settings.hl_max_climax_rvol,
            hl_unconditional_climax_rvol=self.settings.hl_unconditional_climax_rvol,
            hl_prefilter_top_liquid_coins=self.settings.hl_prefilter_top_liquid_coins,
            telemetry_bus=self.telemetry_bus,
        )
        self.gate2 = Gate2AIVerifier(
            llm_router=self.llm_router,
            anomaly_repo=self.anomaly_repo,
            verification_repo=self.verification_repo,
            trade_repo=self.trade_repo,
            execution_mode=self.settings.execution_mode,
            deepseek_api_key=self.settings.deepseek_api_key,
            xai_api_key=self.settings.xai_api_key,
            gemini_api_key=self.settings.gemini_api_key,
            tp_sl_ratio=self.settings.tp_sl_ratio,
            tp_sl_ratio_mean_rev=self.settings.tp_sl_ratio_mean_rev,
            polymarket_min_edge=self.settings.polymarket_min_edge,
            telemetry_bus=self.telemetry_bus,
        )
        self.gate3 = Gate3RiskEngine(
            trade_repo=self.trade_repo,
            ledger_repo=self.ledger_repo,
            risk_state_repo=self.risk_state_repo,
            brier_repo=self.brier_repo,
            starting_daily_equity_usd=self.settings.paper_initial_equity_usd,
            hl_min_order_usd=self.settings.hl_min_order_usd,
            polymarket_min_shares=self.settings.polymarket_min_shares,
            polymarket_min_edge=self.settings.polymarket_min_edge,
            max_margin_allocation_per_trade_pct=self.settings.max_margin_allocation_per_trade_pct,
            max_concurrent_open_positions=self.settings.max_concurrent_open_positions,
            hyperliquid_allocation_pct=Decimal(str(self.settings.hyperliquid_allocation_pct)),
            polymarket_allocation_pct=Decimal(str(self.settings.polymarket_allocation_pct)),
            hl_sl_atr_multiplier=self.settings.hl_sl_atr_multiplier,
            hl_min_sl_distance_pct=self.settings.hl_min_sl_distance_pct,
            hl_max_sl_distance_pct=self.settings.hl_max_sl_distance_pct,
            max_portfolio_open_risk_pct=self.settings.max_portfolio_open_risk_pct,
            pm_max_entry_price=self.settings.pm_max_entry_price,
            pm_min_rr_ratio=self.settings.pm_min_rr_ratio,
            max_chase_drift_r=self.settings.max_chase_drift_r,
            max_chase_drift_pct=self.settings.max_chase_drift_pct,
            tier3_brier_unlock_threshold=self.settings.tier3_brier_unlock_threshold,
            tier3_min_trades_unlock=self.settings.tier3_min_trades_unlock,
            tp_sl_ratio=self.settings.tp_sl_ratio,
            tp_sl_ratio_mean_rev=self.settings.tp_sl_ratio_mean_rev,
            trailing_be_multiplier=self.settings.trailing_be_multiplier,
            trailing_be_multiplier_mean_rev=self.settings.trailing_be_multiplier_mean_rev,
            partial_tp_min_notional_usd=self.settings.partial_tp_min_notional_usd,
            ratchet_be_trigger_r=self.settings.ratchet_be_trigger_r,
            ratchet_be_lock_r=self.settings.ratchet_be_lock_r,
            partial_tp1_trigger_r=self.settings.partial_tp1_trigger_r,
            partial_tp1_fraction=self.settings.partial_tp1_fraction,
            runner_floor_lock_r=self.settings.runner_floor_lock_r,
            runner_atr_multiplier=self.settings.runner_atr_multiplier,
            runner_exhaustion_atr_multiplier=self.settings.runner_exhaustion_atr_multiplier,
            radar_counter_bias_min_score=self.settings.radar_counter_bias_min_score,
            symbol_sl_cooldown_hours=self.settings.symbol_sl_cooldown_hours,
            circuit_breaker_hours=self.settings.circuit_breaker_hours,
            max_daily_drawdown_pct=self.settings.max_daily_drawdown_pct,
            max_same_direction_positions=self.settings.max_same_direction_positions,
            max_daily_new_trades=self.settings.max_daily_new_trades,
            enable_polymarket=self.settings.enable_polymarket,
            telemetry_bus=self.telemetry_bus,
        )
        self.portfolio = PortfolioManager(
            settings=self.settings,
            trade_repo=self.trade_repo,
            brier_repo=self.brier_repo,
            ledger_repo=self.ledger_repo,
            anomaly_repo=self.anomaly_repo,
            verification_repo=self.verification_repo,
            pending_approval_repo=self.pending_approval_repo,
            hyperliquid_client=self.hl_client,
            polymarket_client=self.pm_client,
            telemetry_bus=self.telemetry_bus,
            ai_radar=self.ai_radar,
        )

        async def _rule2_halt_handler(ref_now: datetime, reason: str) -> int:
            return await self.portfolio.emergency_halt_and_cancel(
                now_utc=ref_now,
                reason=reason,
                live_prices=self._latest_live_prices or None,
                live_token_prices=self._latest_pm_token_prices or None,
            )

        self.gate3.set_emergency_halt_handler(_rule2_halt_handler)

        async def _approve_callback(
            order: ApprovedOrderDTO,
            verification: AIVerificationResultDTO,
        ) -> Tuple[Optional[TradeRecordDTO], str]:
            async with self._funnel_lock:
                live_px = await self.fetch_live_price_for_order(order)
                ok, reason = await self.portfolio.validate_semi_auto_approval(
                    order=order,
                    risk_engine=self.gate3,
                    live_price=live_px,
                )
                if not ok:
                    logger.warning(
                        "[VETO] Blocked SEMI_AUTO approval for %s: %s",
                        order.order_id,
                        reason,
                    )
                    return None, reason
                trade = await self.portfolio.execute_approved_order(
                    order=order,
                    verification=verification,
                )
                await self._record_funnel_metrics(trades_opened=1)
                return trade, "OK"

        async def _halt_callback(ref_now: datetime, reason: str) -> int:
            async with self._funnel_lock:
                live_prices = dict(self._latest_live_prices)
                pm_prices = dict(self._latest_pm_token_prices)
                open_trades = await self.trade_repo.list_open_trades()
                if any(t.execution_mode != ExecutionMode.PAPER for t in open_trades):
                    if any(t.venue == VenueType.HYPERLIQUID for t in open_trades):
                        try:
                            for ctx in await self.hl_client.fetch_meta_and_asset_ctxs():
                                live_prices[ctx.coin] = (
                                    ctx.mid_px if ctx.mid_px > Decimal("0") else ctx.mark_px
                                )
                        except Exception as exc:
                            logger.warning("[WARN] HL price refresh during /halt failed: %s", exc)
                    pm_tokens = [
                        t.target_token_id
                        for t in open_trades
                        if t.venue == VenueType.POLYMARKET and t.target_token_id
                    ]
                    if pm_tokens:
                        try:
                            pm_prices.update(
                                await self.pm_client.fetch_midpoints_batch(pm_tokens)
                            )
                        except Exception as exc:
                            logger.warning("[WARN] PM price refresh during /halt failed: %s", exc)
                return await self.portfolio.emergency_halt_and_cancel(
                    now_utc=ref_now,
                    reason=reason,
                    live_prices=live_prices or None,
                    live_token_prices=pm_prices or None,
                )

        self.telegram_c2 = TelegramBotC2(
            settings=self.settings,
            risk_engine=self.gate3,
            trade_repo=self.trade_repo,
            brier_repo=self.brier_repo,
            ledger_repo=self.ledger_repo,
            pending_approval_repo=self.pending_approval_repo,
            on_approve_order=_approve_callback,
            on_halt=_halt_callback,
        )
        self.portfolio.set_alert_handler(self.telegram_c2.send_message)

        async def _on_trade_opened(
            trade: TradeRecordDTO,
            anomaly_ctx: Optional[MarketAnomalyDTO],
            verif_ctx: Optional[AIVerificationResultDTO],
            ledger_ctx: Optional[AccountLedgerDTO],
        ) -> None:
            msg = TelegramBotC2.format_trade_opened_message(
                trade=trade,
                anomaly=anomaly_ctx,
                verification=verif_ctx,
                ledger=ledger_ctx,
            )
            await self.telegram_c2.send_message(msg)

        async def _on_trade_closed(
            trade: TradeRecordDTO,
            ledger_ctx: Optional[AccountLedgerDTO],
            mean_brier: Optional[float],
        ) -> None:
            msg = TelegramBotC2.format_trade_closed_message(
                trade=trade,
                ledger=ledger_ctx,
                mean_brier_score=mean_brier,
            )
            await self.telegram_c2.send_message(msg)

        self.portfolio.set_trade_notification_handlers(
            on_trade_opened=_on_trade_opened,
            on_trade_closed=_on_trade_closed,
        )

    def _touch_heartbeat(self) -> None:
        if not self.settings.sqlite_db_path or self.settings.sqlite_db_path == ":memory:":
            return
        try:
            hb_path = Path(self.settings.sqlite_db_path).parent / ".bolt_heartbeat"
            hb_path.parent.mkdir(parents=True, exist_ok=True)
            hb_path.write_text(f"{int(time.time())}\n", encoding="utf-8")
        except Exception as exc:
            logger.debug("[WARN] Heartbeat write skipped: %s", exc)

    async def initialize(self) -> None:
        if self._initialized:
            return
        self.settings.validate_live_readiness()
        await self.db_client.initialize()
        ledger = await self.ledger_repo.initialize_ledger(
            initial_equity_usd=self.settings.paper_initial_equity_usd
        )
        await self.risk_state_repo.get_or_init_risk_state(
            default_equity_usd=ledger.equity_usd
        )
        await self.pending_approval_repo.expire_stale()
        await self.ai_radar.load_from_storage()
        self._touch_heartbeat()
        self._initialized = True
        self._shutdown_done = False
        ds_key = self.settings.get_deepseek_api_key()
        active_search_model = (
            self.settings.deepseek_model
            if ds_key and ds_key.upper() != "MOCK"
            else self.settings.xai_model
        )
        logger.info(
            "[INFO] BOLT v3.1 Engine initialized (mode=%s, quant_first=%s, engine_c=%s, polymarket=%s, "
            "maker_first=%s, be=%sR, tp1=%sR, runner_atr=%sx, db=%s, equity=$%.2f, radar_model=%s, search_model=%s)",
            self.settings.execution_mode.value,
            not self.settings.legacy_sync_gate2_enabled,
            self.settings.enable_engine_c,
            self.settings.enable_polymarket,
            self.settings.maker_first_enabled,
            self.settings.ratchet_be_trigger_r,
            self.settings.partial_tp1_trigger_r,
            self.settings.runner_atr_multiplier,
            self.settings.sqlite_db_path,
            ledger.equity_usd,
            active_search_model,
            active_search_model,
        )

    async def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._initialized = False
        await self.hl_client.close()
        await self.pm_client.close()
        await self.llm_router.close()
        await self.telegram_c2.close()
        await self.db_client.close()
        logger.info("[INFO] BOLT Engine shut down cleanly")
        if self._file_log_handler is not None:
            root_logger = logging.getLogger()
            if self._file_log_handler in root_logger.handlers:
                root_logger.removeHandler(self._file_log_handler)
            try:
                self._file_log_handler.close()
            except Exception:
                pass
            self._file_log_handler = None

    async def _record_funnel_metrics(
        self,
        now_utc: Optional[datetime] = None,
        *,
        hl_scanned: int = 0,
        hl_passed_gate1: int = 0,
        pm_scanned: int = 0,
        pm_passed_gate1: int = 0,
        pre_gate2_shield_blocked: int = 0,
        gate2_approved: int = 0,
        gate2_vetoed: int = 0,
        trades_opened: int = 0,
    ) -> None:
        if not any(
            (
                hl_scanned,
                hl_passed_gate1,
                pm_scanned,
                pm_passed_gate1,
                pre_gate2_shield_blocked,
                gate2_approved,
                gate2_vetoed,
                trades_opened,
            )
        ):
            return
        ref_now = now_utc or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            date_str = ref_now.strftime("%Y-%m-%d")
        else:
            date_str = ref_now.astimezone(timezone.utc).strftime("%Y-%m-%d")
        await self.funnel_metrics_repo.increment_metrics(
            metric_date_utc=date_str,
            hl_scanned=hl_scanned,
            hl_passed_gate1=hl_passed_gate1,
            pm_scanned=pm_scanned,
            pm_passed_gate1=pm_passed_gate1,
            pre_gate2_shield_blocked=pre_gate2_shield_blocked,
            gate2_approved=gate2_approved,
            gate2_vetoed=gate2_vetoed,
            trades_opened=trades_opened,
        )

    async def get_venue_equity_allocation(self, venue: VenueType) -> Decimal:
        ledger = await self.ledger_repo.get_ledger(
            default_initial_equity_usd=self.settings.paper_initial_equity_usd
        )
        total = ledger.equity_usd
        if not self.settings.enable_polymarket:
            return total if venue == VenueType.HYPERLIQUID else Decimal("0.00")
        if venue == VenueType.HYPERLIQUID:
            return total * Decimal(str(self.settings.hyperliquid_allocation_pct))
        return total * Decimal(str(self.settings.polymarket_allocation_pct))

    async def fetch_live_price_for_order(
        self,
        order: ApprovedOrderDTO,
    ) -> Optional[Decimal]:
        """Fetches live current market price for SEMI_AUTO pre-execution drift verification."""
        try:
            if order.venue == VenueType.HYPERLIQUID:
                ctxs = await self.hl_client.fetch_meta_and_asset_ctxs()
                for ctx in ctxs:
                    if ctx.coin == order.symbol_or_market_id:
                        px = ctx.mid_px if ctx.mid_px > Decimal("0") else ctx.mark_px
                        if px > Decimal("0"):
                            return px
                return None
            if order.venue == VenueType.POLYMARKET:
                token_id = order.target_token_id or order.symbol_or_market_id
                mids = await self.pm_client.fetch_midpoints_batch([token_id])
                return mids.get(token_id)
        except Exception as exc:
            logger.warning(
                "[WARN] Failed fetching live price for SEMI_AUTO validation (%s %s): %s",
                order.venue.value,
                order.symbol_or_market_id,
                exc,
            )
        return None

    async def _fetch_execution_quote_price(
        self,
        order: ApprovedOrderDTO,
    ) -> Optional[Decimal]:
        """
        Fetches a fresh post-Gate-2 execution quote for realistic PAPER fills and
        Max-Chase Guard verification. Runs automatically whenever live AI verification
        is enabled (non-fallback mode) or when `fetch_live_price_for_order` is injected.
        """
        custom_fetcher = "fetch_live_price_for_order" in self.__dict__
        if not custom_fetcher and (
            self.gate2.is_fallback_quant_only_mode()
            or (
                getattr(self.llm_router, "_external_client", False)
                and not getattr(self.hl_client, "_external_client", False)
            )
        ):
            return None
        return await self.fetch_live_price_for_order(order)

    async def _finalize_and_execute_order(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        account_equity_usd: Optional[Decimal] = None,
        exec_start_mono: Optional[float] = None,
        execution_quote_price: Optional[Decimal] = None,
    ) -> Optional[ApprovedOrderDTO]:
        approved_order = await self.gate3.evaluate_and_size(
            anomaly=anomaly,
            verification=verification,
            account_equity_usd=account_equity_usd,
            btc_regime=self.gate1.latest_btc_regime,
            macro_radar_state=self.ai_radar.get_macro_state(now_utc=anomaly.timestamp_utc),
        )
        if approved_order is None:
            return None

        total_exec_delay_ms = (
            max(0, int((time.monotonic() - exec_start_mono) * 1000))
            if exec_start_mono is not None
            else 0
        )

        # BOLT v2.2 Post-Gate-2 Live Re-Quote & Max-Chase Guard
        live_quote = (
            execution_quote_price
            if execution_quote_price is not None
            else await self._fetch_execution_quote_price(approved_order)
        )
        if live_quote is not None:
            rebased_order, chase_reason = self.gate3.evaluate_chase_drift_and_rebase(
                anomaly=anomaly,
                order=approved_order,
                execution_quote_price=live_quote,
                total_exec_delay_ms=total_exec_delay_ms,
            )
            if rebased_order is None:
                logger.warning(
                    "[VETO] %s on %s (%s)",
                    chase_reason,
                    anomaly.symbol_or_market_id,
                    anomaly.venue.value,
                )
                if self.telemetry_bus is not None:
                    self.telemetry_bus.emit(
                        venue=anomaly.venue.value,
                        symbol=anomaly.symbol_or_market_id,
                        strategy=anomaly.strategy_type.value,
                        stage="GATE3_RISK",
                        outcome="DROP",
                        direction=approved_order.direction.value,
                        reason=chase_reason,
                        metrics={
                            "drop_code": "STALE_PRICE",
                            "live_quote": live_quote,
                            "anomaly_price": anomaly.current_price,
                            "total_exec_delay_ms": total_exec_delay_ms,
                        },
                        ts_utc=anomaly.timestamp_utc,
                    )
                return None
            approved_order = rebased_order
        else:
            approved_order = approved_order.model_copy(
                update={"total_exec_delay_ms": total_exec_delay_ms}
            )

        if self.settings.execution_mode == ExecutionMode.SEMI_AUTO:
            await self.telegram_c2.queue_semi_auto_order(
                anomaly=anomaly,
                verification=verification,
                order=approved_order,
            )
        else:
            await self.portfolio.execute_approved_order(
                order=approved_order,
                verification=verification,
            )
            await self._record_funnel_metrics(
                now_utc=anomaly.timestamp_utc,
                trades_opened=1,
            )
        return approved_order

    @staticmethod
    def build_quant_first_verdict(
        anomaly: MarketAnomalyDTO,
        macro_state: Optional[MacroRadarStateDTO] = None,
    ) -> AIVerificationResultDTO:
        """
        BOLT v3.0 Deterministic Quant-First Verdict (`<1ms`, zero blocking LLM calls).
        Maps Gate 1 composite score (`0-100`) and cached Async AI Macro Radar bias
        directly into an `AIVerificationResultDTO` for Gate 3 House-Money sizing.
        """
        score_f = float(anomaly.quant_composite_score)
        effective_score = max(65.0, min(98.0, score_f if score_f > 0.0 else 75.0))
        est_prob = round(min(0.62, max(0.42, 0.44 + ((effective_score - 65.0) / 35.0) * 0.16)), 4)
        conf_int = int(round(effective_score))
        if effective_score >= 85.0:
            tier = "TIER_3_HIGH"
            mult = Decimal("1.15")
        elif effective_score >= 75.0:
            tier = "TIER_2_FULL"
            mult = Decimal("1.00")
        else:
            tier = "TIER_1_HALF"
            mult = Decimal("0.85")
        bias_label = macro_state.macro_bias.value if macro_state is not None else "NEUTRAL"
        ev_r = round((est_prob * 2.0) - (1.0 - est_prob), 4)
        return AIVerificationResultDTO(
            anomaly_id=anomaly.anomaly_id,
            primary_catalyst_summary=(
                f"[QUANT_FIRST_V3] {anomaly.strategy_type.value} score={effective_score:.1f} "
                f"radar={bias_label} (async hazard check clean)"
            ),
            source_timestamps_verified=True,
            bull_thesis_score=conf_int,
            red_team_flaws_detected=[],
            red_team_veto=False,
            red_team_penalty=0,
            estimated_win_probability=est_prob,
            final_confidence_score=conf_int,
            ai_latency_ms=0,
            ev_r=ev_r,
            conviction_tier=tier,
            risk_multiplier=mult,
        )

    async def _evaluate_candidate_fast_or_legacy(
        self,
        anomaly: MarketAnomalyDTO,
    ) -> Tuple[AIVerificationResultDTO, bool]:
        """
        Routes candidates through either:
        - BOLT v3.0 Quant-First Sub-Second Path (`LEGACY_SYNC_GATE2_ENABLED=false`, default):
          checks `<1ms` Hazard Blacklist cache, constructs deterministic quant verdict,
          persists audit rows asynchronously (non-paid), and skips blocking per-trade LLMs.
        - Legacy Sync Gate-2 Path (`LEGACY_SYNC_GATE2_ENABLED=true`):
          invokes the full DeepSeek + Gemini Step 2A/2B synchronous verifier.
        """
        if self.settings.legacy_sync_gate2_enabled:
            return await self.gate2.verify_anomaly(anomaly)

        t0 = time.perf_counter()
        ref_now = anomaly.timestamp_utc
        is_bl, bl_reason = self.ai_radar.is_symbol_blacklisted(
            anomaly.symbol_or_market_id, now_utc=ref_now
        )
        macro_state = self.ai_radar.get_macro_state(now_utc=ref_now)
        if is_bl:
            veto_verdict = AIVerificationResultDTO(
                anomaly_id=anomaly.anomaly_id,
                primary_catalyst_summary=f"[HAZARD_BLACKLIST] {bl_reason}",
                source_timestamps_verified=True,
                bull_thesis_score=0,
                red_team_flaws_detected=[str(bl_reason or "Hazard blacklist match")],
                red_team_veto=True,
                red_team_penalty=100,
                estimated_win_probability=0.0,
                final_confidence_score=0,
                ai_latency_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                ev_r=-1.0,
                conviction_tier="NONE",
                risk_multiplier=Decimal("0.00"),
            )
            await self.anomaly_repo.save_anomaly(anomaly, passed_gate2=False)
            await self.verification_repo.save_verification(
                verification=veto_verdict,
                raw_json_response=json.dumps(
                    {
                        "step2b_provider": "quant-first-v3-hazard-veto",
                        "hazard_reason": bl_reason,
                        "macro_bias": macro_state.macro_bias.value,
                    }
                ),
                is_paid_call=False,
                evaluated_at_utc=ref_now,
                ai_latency_ms=veto_verdict.ai_latency_ms,
            )
            if self.telemetry_bus is not None:
                self.telemetry_bus.emit(
                    venue=anomaly.venue.value,
                    symbol=anomaly.symbol_or_market_id,
                    strategy=anomaly.strategy_type.value,
                    stage="GATE2_AI",
                    outcome="VETO",
                    direction=anomaly.proposed_direction.value,
                    reason=f"HAZARD_BLACKLIST (<1ms cache): {bl_reason}",
                    metrics={"hazard_blacklist": True, "latency_ms": veto_verdict.ai_latency_ms},
                    ts_utc=ref_now,
                )
            return veto_verdict, False

        verdict = self.build_quant_first_verdict(anomaly, macro_state=macro_state)

        # BOLT v3.1 optional <= 5s fail-open sanity check for counter-radar borderline setups
        if (
            self.settings.enable_fast_counter_radar_ai_check
            and anomaly.venue == VenueType.HYPERLIQUID
            and macro_state.macro_bias in (MacroBias.RISK_OFF, MacroBias.RISK_ON)
        ):
            radar_ok, _ = Gate3RiskEngine.check_macro_radar_alignment(
                anomaly=anomaly,
                macro_radar_state=macro_state,
                btc_regime=self.gate1.latest_btc_regime,
                min_override_score=self.settings.radar_counter_bias_min_score,
            )
            if not radar_ok:
                fast_vetoed = False
                fast_note = "fail-open"
                try:
                    sys_prompt = (
                        "Return ONLY valid JSON: {\"approve\": true|false, \"reason\": \"short\"}. "
                        "Approve only if no sudden macro shock or token exploit invalidates this counter-bias breakout."
                    )
                    user_prompt = (
                        f"Asset={anomaly.symbol_or_market_id} Dir={anomaly.proposed_direction.value} "
                        f"Score={anomaly.quant_composite_score} RVOL={anomaly.rvol_ratio:.2f}x "
                        f"MacroRadar={macro_state.macro_bias.value} ({macro_state.reason})"
                    )
                    ai_res = await asyncio.wait_for(
                        self.llm_router.call_json_chat(
                            system_prompt=sys_prompt,
                            user_prompt=user_prompt,
                            max_tokens=120,
                        ),
                        timeout=5.0,
                    )
                    parsed = ai_res.get("parsed") if isinstance(ai_res, dict) else None
                    if isinstance(parsed, dict) and parsed.get("approve") is False:
                        fast_vetoed = True
                        fast_note = str(parsed.get("reason") or "fast counter-radar AI veto")
                    else:
                        fast_note = str(
                            (parsed or {}).get("reason") if isinstance(parsed, dict) else "approved"
                        )
                except Exception as exc:
                    fast_note = f"fail-open timeout/error: {exc}"

                if fast_vetoed:
                    veto_lat = max(0, int((time.perf_counter() - t0) * 1000))
                    veto_v = verdict.model_copy(
                        update={
                            "primary_catalyst_summary": f"[FAST_COUNTER_RADAR_AI_VETO] {fast_note}",
                            "red_team_veto": True,
                            "red_team_flaws_detected": [fast_note],
                            "final_confidence_score": 0,
                            "risk_multiplier": Decimal("0.00"),
                            "conviction_tier": "NONE",
                            "ai_latency_ms": veto_lat,
                        }
                    )
                    await self.anomaly_repo.save_anomaly(anomaly, passed_gate2=False)
                    await self.verification_repo.save_verification(
                        verification=veto_v,
                        raw_json_response=json.dumps({"step2b_provider": "fast-counter-radar-ai-veto", "reason": fast_note}),
                        is_paid_call=True,
                        evaluated_at_utc=ref_now,
                        ai_latency_ms=veto_lat,
                    )
                    return veto_v, False
                verdict = verdict.model_copy(
                    update={
                        "primary_catalyst_summary": f"[FAST_COUNTER_RADAR_AI_OK] {fast_note} | {verdict.primary_catalyst_summary}"
                    }
                )

        latency_ms = max(0, int((time.perf_counter() - t0) * 1000))
        verdict = verdict.model_copy(update={"ai_latency_ms": latency_ms})
        await self.anomaly_repo.save_anomaly(anomaly, passed_gate2=True)
        await self.verification_repo.save_verification(
            verification=verdict,
            raw_json_response=json.dumps(
                {
                    "step2b_provider": "quant-first-v3",
                    "macro_bias": macro_state.macro_bias.value,
                    "volatility_alert": macro_state.volatility_alert,
                    "quant_composite_score": float(anomaly.quant_composite_score),
                }
            ),
            is_paid_call=False,
            evaluated_at_utc=ref_now,
            ai_latency_ms=latency_ms,
        )
        if self.telemetry_bus is not None:
            self.telemetry_bus.emit(
                venue=anomaly.venue.value,
                symbol=anomaly.symbol_or_market_id,
                strategy=anomaly.strategy_type.value,
                stage="GATE2_AI",
                outcome="PASS",
                direction=anomaly.proposed_direction.value,
                reason=(
                    f"Radar clean ({macro_state.macro_bias.value}) | "
                    f"Score={verdict.final_confidence_score} | {latency_ms}ms"
                ),
                metrics={
                    "macro_bias": macro_state.macro_bias.value,
                    "score": verdict.final_confidence_score,
                    "latency_ms": latency_ms,
                    "quant_first": True,
                },
                ts_utc=ref_now,
            )
        return verdict, True

    async def process_anomaly_through_funnel(
        self,
        anomaly: MarketAnomalyDTO,
        account_equity_usd: Optional[Decimal] = None,
        bypass_pre_gate2_shield: bool = False,
        execution_quote_price: Optional[Decimal] = None,
    ) -> Optional[ApprovedOrderDTO]:
        exec_start_mono = time.monotonic()
        if not bypass_pre_gate2_shield:
            allowed = await self.portfolio.filter_anomalies_pre_gate2(
                anomalies=[anomaly],
                risk_engine=self.gate3,
                now_utc=anomaly.timestamp_utc,
                btc_regime=self.gate1.latest_btc_regime,
            )
            if not allowed:
                await self._record_funnel_metrics(
                    now_utc=anomaly.timestamp_utc,
                    pre_gate2_shield_blocked=1,
                )
                return None

        verification, passed_gate2 = await self._evaluate_candidate_fast_or_legacy(anomaly)
        if not passed_gate2:
            await self._record_funnel_metrics(
                now_utc=anomaly.timestamp_utc,
                gate2_vetoed=1,
            )
            return None

        await self._record_funnel_metrics(
            now_utc=anomaly.timestamp_utc,
            gate2_approved=1,
        )

        return await self._finalize_and_execute_order(
            anomaly=anomaly,
            verification=verification,
            account_equity_usd=account_equity_usd,
            exec_start_mono=exec_start_mono,
            execution_quote_price=execution_quote_price,
        )

    async def process_anomalies_batch(
        self,
        anomalies: list[MarketAnomalyDTO],
    ) -> list[ApprovedOrderDTO]:
        if not anomalies:
            return []

        batch_now_utc = anomalies[0].timestamp_utc
        reserved_paid_slots = 0

        # Step 1: Atomic 4-Layer Pre-Gate-2 Cost Shield & Quota Reservation
        async with self._funnel_lock:
            async with self._quota_lock:
                shielded = await self.portfolio.filter_anomalies_pre_gate2(
                    anomalies=anomalies,
                    risk_engine=self.gate3,
                    now_utc=batch_now_utc,
                    btc_regime=self.gate1.latest_btc_regime,
                )
                if self.settings.legacy_sync_gate2_enabled:
                    zero_ai = [
                        a for a in shielded if a.strategy_type == StrategyType.POLY_STRUCTURAL_ARB
                    ]
                    paid_ai = [
                        a for a in shielded if a.strategy_type != StrategyType.POLY_STRUCTURAL_ARB
                    ]
                    if paid_ai and self._in_flight_ai_calls > 0:
                        since_24h_iso = (batch_now_utc - timedelta(hours=24)).isoformat()
                        calls_24h = await self.verification_repo.count_rolling_24h_ai_calls(
                            since_utc_iso=since_24h_iso,
                            exclude_fallback_quant_only=True,
                        )
                        headroom = max(
                            0,
                            int(self.settings.max_daily_ai_calls)
                            - calls_24h
                            - self._in_flight_ai_calls,
                        )
                        if len(paid_ai) > headroom:
                            paid_ai = paid_ai[:headroom]
                    shielded = zero_ai + paid_ai
                    reserved_paid_slots = len(paid_ai)
                    self._in_flight_ai_calls += reserved_paid_slots

                blocked_count = max(0, len(anomalies) - len(shielded))
                if blocked_count > 0:
                    await self._record_funnel_metrics(
                        now_utc=batch_now_utc,
                        pre_gate2_shield_blocked=blocked_count,
                    )

        if not shielded:
            return []

        # Step 2: Sub-Second Quant-First Evaluation (or Parallel Legacy Sync Gate-2 if enabled)
        async def _eval_candidate(
            cand: MarketAnomalyDTO,
        ) -> Tuple[MarketAnomalyDTO, Optional[AIVerificationResultDTO], bool, float]:
            t0 = time.monotonic()
            async with self._gate2_semaphore:
                try:
                    verif, passed = await self._evaluate_candidate_fast_or_legacy(cand)
                    return cand, verif, passed, t0
                except Exception as exc:
                    logger.error(
                        "[ERROR] Candidate evaluation failed for %s: %s",
                        cand.symbol_or_market_id,
                        exc,
                    )
                    return cand, None, False, t0

        try:
            eval_results = await asyncio.gather(
                *[_eval_candidate(cand) for cand in shielded]
            )
        finally:
            if reserved_paid_slots > 0:
                async with self._quota_lock:
                    self._in_flight_ai_calls = max(
                        0, self._in_flight_ai_calls - reserved_paid_slots
                    )

        # Step 3: Serialized Gate 3 Risk, Correlation Lock, Live Re-Quote & Atomic Execution
        approved_orders: list[ApprovedOrderDTO] = []
        async with self._funnel_lock:
            for cand, verification, passed_gate2, exec_start_mono in eval_results:
                if verification is None or not passed_gate2:
                    await self._record_funnel_metrics(
                        now_utc=cand.timestamp_utc,
                        gate2_vetoed=1,
                    )
                    continue
                await self._record_funnel_metrics(
                    now_utc=cand.timestamp_utc,
                    gate2_approved=1,
                )
                order = await self._finalize_and_execute_order(
                    anomaly=cand,
                    verification=verification,
                    exec_start_mono=exec_start_mono,
                )
                if order is not None:
                    approved_orders.append(order)
        return approved_orders

    async def _get_top_hl_symbols_for_radar(self) -> List[str]:
        try:
            assets = await self.hl_client.fetch_meta_and_asset_ctxs()
            eligible = [
                a
                for a in assets
                if not EngineCCrossSectional.is_excluded_symbol(a.coin)
                and a.day_ntl_vlm >= Decimal("2000000")
            ]
            eligible.sort(key=lambda a: a.day_ntl_vlm, reverse=True)
            return [a.coin for a in eligible[:30]]
        except Exception as exc:
            logger.warning("[WARN] Failed fetching top HL symbols for AI Radar: %s", exc)
            return ["BTC", "ETH", "SOL", "XRP", "DOGE", "SUI", "AVAX", "BNB"]

    async def run_engine_c_rebalance_once(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int:
        """
        Runs a single 4H Engine C (`CROSS_SECTIONAL_ROTATION`) rebalance:
        1. Ranks top 30 liquid Hyperliquid perps (excluding stablecoins & blacklisted symbols).
        2. Automatically closes any open Engine C legs that fell out of top/bottom quartile.
        3. Feeds top 1-2 LONG and bottom 1-2 SHORT paired legs through the funnel.
        """
        if not self.settings.enable_engine_c:
            return 0
        ref_now = now_utc or datetime.now(timezone.utc)
        anomalies, rankings = await self.engine_c.scan_rotation(now_utc=ref_now)

        open_trades = await self.trade_repo.list_open_trades(venue=VenueType.HYPERLIQUID)
        bl_syms = [e.symbol for e in self.ai_radar.get_active_blacklist(now_utc=ref_now)]
        exits = EngineCCrossSectional.compute_rotation_exits(
            open_trades=open_trades,
            rankings=rankings,
            blacklisted_symbols=bl_syms,
            now_utc=ref_now,
            min_hold_hours=float(self.settings.engine_c_min_hold_hours),
            hold_top_k=self.settings.engine_c_hold_top_k,
        )
        if exits:
            live_px_map: Dict[str, Decimal] = dict(self._latest_live_prices)
            try:
                for ctx in await self.hl_client.fetch_meta_and_asset_ctxs():
                    live_px_map[ctx.coin] = (
                        ctx.mid_px if ctx.mid_px > Decimal("0") else ctx.mark_px
                    )
            except Exception as exc:
                logger.warning("[WARN] Engine C rotation exit price fetch failed: %s", exc)
            async with self._funnel_lock:
                for trade in exits:
                    exit_px = live_px_map.get(trade.symbol_or_market_id) or trade.entry_price
                    await self.portfolio.close_position_manually(
                        trade=trade,
                        exit_px=exit_px,
                        close_reason="ROTATION_EXIT_RANK_DROP",
                        now_utc=ref_now,
                    )

        if anomalies:
            await self.process_anomalies_batch(anomalies)
        return len(anomalies)

    async def run_single_scan_cycle(self) -> int:
        hl_anomalies = await self.gate1.scan_hyperliquid()
        await self._record_funnel_metrics(
            hl_scanned=self.gate1.last_hl_scanned_count,
            hl_passed_gate1=len(hl_anomalies),
        )
        pm_anomalies: List[MarketAnomalyDTO] = []
        if self.settings.enable_polymarket:
            pm_anomalies = await self.gate1.scan_polymarket()
            await self._record_funnel_metrics(
                pm_scanned=self.gate1.last_pm_scanned_count,
                pm_passed_gate1=len(pm_anomalies),
            )
        all_anomalies = hl_anomalies + pm_anomalies

        await self.process_anomalies_batch(all_anomalies)
        await self.reconcile_positions_once()
        return len(all_anomalies)

    async def _check_empty_book_hl_orphans(self) -> None:
        if not _is_valid_non_zero_evm_address(
            self.settings.hyperliquid_wallet_address
        ) and not getattr(self.hl_client, "_external_client", False):
            return
        try:
            ch_state = await self.hl_client.fetch_clearinghouse_state()
        except Exception as exc:
            logger.warning(
                "[WARN] Empty-book live HL clearinghouseState check failed: %s",
                exc,
            )
            return

        hl_pos_map = self.portfolio._parse_hl_positions(ch_state)
        if not hl_pos_map:
            return

        async with self._funnel_lock:
            current_open = await self.trade_repo.list_open_trades(
                venue=VenueType.HYPERLIQUID
            )
            tracked_coins = {t.symbol_or_market_id for t in current_open}
            orphan_summaries = [
                f"{coin} (szi={pos.get('szi')}, entryPx={pos.get('entryPx')})"
                for coin, pos in sorted(hl_pos_map.items())
                if coin not in tracked_coins
            ]

        if orphan_summaries:
            details = ", ".join(orphan_summaries)
            logger.error(
                "[ERROR] Untracked live Hyperliquid orphan position(s) detected with empty SQLite book: %s",
                details,
            )
            await self.telegram_c2.send_message(
                f"[VETO] URGENT UNTRACKED LIVE HYPERLIQUID POSITION DETECTED\n"
                f"SQLite open_trades is empty, but clearinghouseState reports: {details}\n"
                f"Send /halt immediately to flatten all orphaned exposure."
            )

    async def reconcile_positions_once(self) -> None:
        self._touch_heartbeat()
        await self.pending_approval_repo.expire_stale()
        open_trades = await self.trade_repo.list_open_trades()
        if not open_trades:
            if self.settings.execution_mode != ExecutionMode.PAPER:
                self._empty_reconcile_ticks += 1
                if (
                    self._empty_reconcile_ticks
                    >= self.EMPTY_BOOK_ORPHAN_CHECK_INTERVAL_TICKS
                ):
                    self._empty_reconcile_ticks = 0
                    await self._check_empty_book_hl_orphans()
            else:
                self._empty_reconcile_ticks = 0
            return
        self._empty_reconcile_ticks = 0

        live_prices: Dict[str, Decimal] = {}
        pm_token_prices: Dict[str, Decimal] = {}
        resolved_markets: Dict[str, str] = {}
        hl_clearinghouse_state: Optional[Dict[str, Any]] = None
        hl_open_orders: Optional[List[Dict[str, Any]]] = None
        hl_user_fills: Optional[List[Dict[str, Any]]] = None
        pm_positions: Optional[List[Dict[str, Any]]] = None
        pm_open_orders: Optional[List[Dict[str, Any]]] = None

        hl_open = [t for t in open_trades if t.venue == VenueType.HYPERLIQUID]
        atr_by_symbol: Dict[str, Decimal] = {}
        exhaustion_by_symbol: Dict[str, bool] = {}
        if hl_open:
            hl_ctxs = await self.hl_client.fetch_meta_and_asset_ctxs()
            for ctx in hl_ctxs:
                live_prices[ctx.coin] = (
                    ctx.mid_px if ctx.mid_px > Decimal("0") else ctx.mark_px
                )

            # Refresh 15m ATR & detect Stage 3 Momentum Exhaustion for active uncapped Runners
            runner_dir_by_coin = {
                t.symbol_or_market_id: t.direction for t in hl_open if t.partial_tp_taken
            }
            if runner_dir_by_coin:
                now_ms = int(time.time() * 1000)
                start_ms = now_ms - 8 * 3_600_000
                for coin, runner_dir in runner_dir_by_coin.items():
                    try:
                        bars_15m = await self.hl_client.fetch_candles(
                            coin=coin,
                            interval="15m",
                            start_time_ms=start_ms,
                            end_time_ms=now_ms,
                        )
                        if len(bars_15m) >= 14:
                            atr_val = calculate_atr_14(bars_15m, period=14)
                            if atr_val > Decimal("0"):
                                atr_by_symbol[coin] = atr_val
                        closed_bars = [
                            c
                            for c in bars_15m
                            if c.timestamp_close_ms <= 0 or c.timestamp_close_ms <= now_ms
                        ]
                        if len(closed_bars) >= 15:
                            rsi_val = calculate_rsi_14(closed_bars, period=14)
                            dir_clv = calculate_directional_clv(closed_bars[-1], runner_dir)
                            if rsi_val is not None and dir_clv is not None:
                                exhaustion_by_symbol[coin] = Gate3RiskEngine.detect_runner_exhaustion(
                                    direction=runner_dir,
                                    rsi_14=rsi_val,
                                    directional_clv=dir_clv,
                                )
                    except Exception as exc:
                        logger.debug("[WARN] Runner 15m ATR/exhaustion fetch skipped for %s: %s", coin, exc)

            if any(t.execution_mode != ExecutionMode.PAPER for t in hl_open):
                earliest_ms = min(int(t.opened_at_utc.timestamp() * 1000) for t in hl_open)
                try:
                    hl_clearinghouse_state = await self.hl_client.fetch_clearinghouse_state()
                except Exception as exc:
                    logger.warning("[WARN] Live HL clearinghouseState fetch failed: %s", exc)
                try:
                    hl_open_orders = await self.hl_client.fetch_open_orders()
                except Exception as exc:
                    logger.warning("[WARN] Live HL openOrders fetch failed: %s", exc)
                try:
                    hl_user_fills = await self.hl_client.fetch_user_fills(
                        start_time_ms=max(0, earliest_ms - 60_000)
                    )
                except Exception as exc:
                    logger.warning("[WARN] Live HL userFills fetch failed: %s", exc)

        pm_open = [t for t in open_trades if t.venue == VenueType.POLYMARKET]
        if pm_open:
            token_ids = [t.target_token_id for t in pm_open if t.target_token_id]
            if token_ids:
                try:
                    pm_token_prices = await self.pm_client.fetch_midpoints_batch(token_ids)
                except Exception as exc:
                    logger.warning("[WARN] Polymarket midpoint batch fetch failed during reconcile: %s", exc)

            seen_markets = {t.symbol_or_market_id for t in pm_open}
            for market_id in seen_markets:
                status_info = await self.pm_client.fetch_market_status(market_id)
                if (
                    status_info is not None
                    and status_info.get("resolved")
                    and status_info.get("winning_outcome")
                ):
                    resolved_markets[market_id] = str(status_info["winning_outcome"])

            if any(t.execution_mode != ExecutionMode.PAPER for t in pm_open):
                try:
                    pm_positions = await self.pm_client.fetch_positions()
                except Exception as exc:
                    logger.warning("[WARN] Live Polymarket positions fetch failed: %s", exc)
                try:
                    pm_open_orders = await self.pm_client.fetch_open_orders()
                except Exception as exc:
                    logger.warning("[WARN] Live Polymarket open orders fetch failed: %s", exc)

        cb_alert_text: Optional[str] = None
        async with self._funnel_lock:
            self._latest_live_prices = live_prices
            self._latest_pm_token_prices = pm_token_prices

            await self.portfolio.reconcile_open_positions(
                live_prices=live_prices,
                atr_by_symbol=atr_by_symbol or None,
                live_token_prices=pm_token_prices,
                resolved_markets=resolved_markets,
                hl_clearinghouse_state=hl_clearinghouse_state,
                hl_open_orders=hl_open_orders,
                hl_user_fills=hl_user_fills,
                pm_positions=pm_positions,
                pm_open_orders=pm_open_orders,
                exhaustion_by_symbol=exhaustion_by_symbol or None,
            )

            # Evaluate Rule 2 Daily Drawdown including live unrealized PnL across remaining open trades
            remaining_open = await self.trade_repo.list_open_trades()
            if remaining_open:
                unrealized_pnl = await self.portfolio.calculate_unrealized_pnl(
                    live_prices=live_prices,
                    live_token_prices=pm_token_prices,
                )
                ledger = await self.ledger_repo.get_ledger(
                    default_initial_equity_usd=self.settings.paper_initial_equity_usd
                )
                cb_state = await self.gate3.check_circuit_breaker(
                    current_equity_usd=ledger.equity_usd,
                    unrealized_pnl_usd=unrealized_pnl,
                )
                if cb_state.is_active:
                    cb_alert_text = (
                        f"[VETO] CIRCUIT BREAKER TRIGGERED DURING RECONCILIATION\n"
                        f"Reason: {cb_state.reason}\n"
                        f"Rolling 24h PnL (incl. unrealized): ${cb_state.rolling_24h_pnl_usd:.2f}"
                    )

        if cb_alert_text is not None:
            await self.telegram_c2.send_message(cb_alert_text)

    @staticmethod
    def _latest_weekly_digest_slot(ref_now: datetime) -> datetime:
        utc_now = (
            ref_now.replace(tzinfo=timezone.utc)
            if ref_now.tzinfo is None
            else ref_now.astimezone(timezone.utc)
        )
        days_since_sunday = (utc_now.weekday() + 1) % 7
        candidate = (utc_now - timedelta(days=days_since_sunday)).replace(
            hour=23, minute=55, second=0, microsecond=0
        )
        if utc_now < candidate:
            candidate = candidate - timedelta(days=7)
        return candidate

    @staticmethod
    def _latest_monthly_digest_slot(ref_now: datetime) -> datetime:
        utc_now = (
            ref_now.replace(tzinfo=timezone.utc)
            if ref_now.tzinfo is None
            else ref_now.astimezone(timezone.utc)
        )
        candidate = utc_now.replace(day=1, hour=0, minute=5, second=0, microsecond=0)
        if utc_now < candidate:
            prev_month_end = utc_now.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            ) - timedelta(days=1)
            candidate = prev_month_end.replace(
                day=1, hour=0, minute=5, second=0, microsecond=0
            )
        return candidate

    @staticmethod
    def _should_trigger_weekly_digest(
        ref_now: datetime,
        state: RiskStateDTO,
        slot_dt: datetime,
    ) -> bool:
        if state.last_weekly_digest_utc is not None and state.last_weekly_digest_utc >= slot_dt:
            return False
        if ref_now.weekday() == 6 and (ref_now.hour, ref_now.minute) >= (23, 55):
            return True
        if state.last_weekly_digest_utc is not None and state.last_weekly_digest_utc < slot_dt:
            return True
        if (
            state.last_weekly_digest_utc is None
            and state.daily_equity_anchor_date_utc
            and state.daily_equity_anchor_date_utc <= slot_dt.strftime("%Y-%m-%d")
        ):
            return True
        return False

    @staticmethod
    def _should_trigger_monthly_digest(
        ref_now: datetime,
        state: RiskStateDTO,
        slot_dt: datetime,
    ) -> bool:
        if state.last_monthly_digest_utc is not None and state.last_monthly_digest_utc >= slot_dt:
            return False
        if ref_now.day == 1 and (ref_now.hour, ref_now.minute) >= (0, 5):
            return True
        if state.last_monthly_digest_utc is not None and state.last_monthly_digest_utc < slot_dt:
            return True
        if (
            state.last_monthly_digest_utc is None
            and state.daily_equity_anchor_date_utc
            and state.daily_equity_anchor_date_utc < slot_dt.strftime("%Y-%m-%d")
        ):
            return True
        return False

    async def check_and_send_digests_once(
        self,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, bool]:
        """
        Idempotently checks Weekly (Sunday >= 23:55 UTC) and Monthly (1st >= 00:05 UTC)
        digest triggers persisted in `risk_state`, exporting windowed CSVs and sending
        structured summaries + CSV attachments to Telegram.
        """
        raw_now = now_utc or datetime.now(timezone.utc)
        ref_now = (
            raw_now.replace(tzinfo=timezone.utc)
            if raw_now.tzinfo is None
            else raw_now.astimezone(timezone.utc)
        )
        ledger = await self.ledger_repo.get_ledger(
            default_initial_equity_usd=self.settings.paper_initial_equity_usd
        )
        state = await self.risk_state_repo.get_or_init_risk_state(
            default_equity_usd=ledger.equity_usd,
            now_utc=ref_now,
        )
        triggered = {"weekly": False, "monthly": False}

        weekly_slot = self._latest_weekly_digest_slot(ref_now)
        if self._should_trigger_weekly_digest(ref_now, state, weekly_slot):
            week_end = ref_now
            week_start = ref_now - timedelta(days=7)
            csv_path = f"{self.settings.reports_dir}/bolt_weekly_{weekly_slot.strftime('%Y%m%d')}.csv"
            out_path, row_count = await export_audit_report_csv(
                db_path=self.settings.sqlite_db_path,
                output_csv_path=csv_path,
                since_utc=week_start,
                until_utc=week_end,
            )
            closed_trades = await self.trade_repo.list_closed_trades_in_window(
                since_utc_iso=week_start.isoformat(),
                until_utc_iso=week_end.isoformat(),
            )
            mean_brier = await self.brier_repo.get_mean_brier_score_in_window(
                since_utc_iso=week_start.isoformat(),
                until_utc_iso=week_end.isoformat(),
            )
            ai_calls = await self.verification_repo.count_ai_calls_in_window(
                since_utc_iso=week_start.isoformat(),
                until_utc_iso=week_end.isoformat(),
            )
            funnel = await self.funnel_metrics_repo.get_aggregated_metrics(
                since_date_utc=week_start.strftime("%Y-%m-%d"),
                until_date_utc=week_end.strftime("%Y-%m-%d"),
            )
            summary = TelegramBotC2.format_digest_summary_message(
                period_label="WEEKLY",
                period_range=(
                    f"{week_start.strftime('%Y-%m-%d %H:%M')} to "
                    f"{week_end.strftime('%Y-%m-%d %H:%M')} UTC"
                ),
                closed_trades=closed_trades,
                mean_brier_score=mean_brier,
                ai_calls_used=ai_calls,
                funnel_metrics=funnel,
                ledger=ledger,
            )
            await self.telegram_c2.send_message(summary)
            await self.telegram_c2.send_document(
                out_path,
                caption=(
                    f"[INFO] BOLT Weekly Audit CSV ({weekly_slot.strftime('%Y-%m-%d')}) "
                    f"- {row_count} rows"
                ),
            )
            state = state.model_copy(
                update={"last_weekly_digest_utc": ref_now, "updated_at_utc": ref_now}
            )
            await self.risk_state_repo.save_risk_state(state)
            triggered["weekly"] = True
            logger.info(
                "[INFO] Dispatched Weekly Digest CSV=%s rows=%d",
                out_path,
                row_count,
            )

        monthly_slot = self._latest_monthly_digest_slot(ref_now)
        if self._should_trigger_monthly_digest(ref_now, state, monthly_slot):
            month_end_excl = monthly_slot.replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            month_end = month_end_excl - timedelta(microseconds=1)
            month_start = month_end.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            csv_path = (
                f"{self.settings.reports_dir}/bolt_monthly_{month_start.strftime('%Y%m')}.csv"
            )
            out_path, row_count = await export_audit_report_csv(
                db_path=self.settings.sqlite_db_path,
                output_csv_path=csv_path,
                since_utc=month_start,
                until_utc=month_end,
            )
            closed_trades = await self.trade_repo.list_closed_trades_in_window(
                since_utc_iso=month_start.isoformat(),
                until_utc_iso=month_end.isoformat(),
            )
            mean_brier = await self.brier_repo.get_mean_brier_score_in_window(
                since_utc_iso=month_start.isoformat(),
                until_utc_iso=month_end.isoformat(),
            )
            ai_calls = await self.verification_repo.count_ai_calls_in_window(
                since_utc_iso=month_start.isoformat(),
                until_utc_iso=month_end.isoformat(),
            )
            funnel = await self.funnel_metrics_repo.get_aggregated_metrics(
                since_date_utc=month_start.strftime("%Y-%m-%d"),
                until_date_utc=month_end.strftime("%Y-%m-%d"),
            )
            summary = TelegramBotC2.format_digest_summary_message(
                period_label="MONTHLY",
                period_range=(
                    f"{month_start.strftime('%Y-%m-%d')} to "
                    f"{month_end.strftime('%Y-%m-%d')} UTC"
                ),
                closed_trades=closed_trades,
                mean_brier_score=mean_brier,
                ai_calls_used=ai_calls,
                funnel_metrics=funnel,
                ledger=ledger,
            )
            await self.telegram_c2.send_message(summary)
            await self.telegram_c2.send_document(
                out_path,
                caption=(
                    f"[INFO] BOLT Monthly Audit CSV ({month_start.strftime('%Y-%m')}) "
                    f"- {row_count} rows"
                ),
            )
            state = state.model_copy(
                update={"last_monthly_digest_utc": ref_now, "updated_at_utc": ref_now}
            )
            await self.risk_state_repo.save_risk_state(state)
            triggered["monthly"] = True
            logger.info(
                "[INFO] Dispatched Monthly Digest CSV=%s rows=%d",
                out_path,
                row_count,
            )

        return triggered

    async def run_forever(self, stop_event: Optional[asyncio.Event] = None) -> None:
        if not self._initialized:
            await self.initialize()

        event = stop_event or asyncio.Event()

        async def _hl_loop() -> None:
            while not event.is_set():
                try:
                    anomalies = await self.gate1.scan_hyperliquid()
                    await self._record_funnel_metrics(
                        hl_scanned=self.gate1.last_hl_scanned_count,
                        hl_passed_gate1=len(anomalies),
                    )
                    await self.process_anomalies_batch(anomalies)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("[ERROR] Hyperliquid scan loop error: %s", exc)
                await _wait_or_stop(event, self.HYPERLIQUID_SCAN_INTERVAL_SEC)

        async def _pm_loop() -> None:
            while not event.is_set():
                try:
                    anomalies = await self.gate1.scan_polymarket()
                    await self._record_funnel_metrics(
                        pm_scanned=self.gate1.last_pm_scanned_count,
                        pm_passed_gate1=len(anomalies),
                    )
                    await self.process_anomalies_batch(anomalies)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("[ERROR] Polymarket scan loop error: %s", exc)
                await _wait_or_stop(event, self.POLYMARKET_SCAN_INTERVAL_SEC)

        async def _reconcile_loop() -> None:
            while not event.is_set():
                try:
                    await self.reconcile_positions_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("[ERROR] Portfolio reconciliation error: %s", exc)
                await _wait_or_stop(event, self.RECONCILE_INTERVAL_SEC)

        async def _digest_loop() -> None:
            while not event.is_set():
                try:
                    await self.check_and_send_digests_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("[ERROR] Digest scheduler loop error: %s", exc)
                await _wait_or_stop(event, self.DIGEST_CHECK_INTERVAL_SEC)

        async def _engine_c_loop() -> None:
            interval_sec = max(1, int(self.settings.engine_c_interval_hours)) * 3600
            while not event.is_set():
                try:
                    await self.run_engine_c_rebalance_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("[ERROR] Engine C cross-sectional loop error: %s", exc)
                await _wait_or_stop(event, interval_sec)

        async def _ai_radar_loop() -> None:
            try:
                await self.ai_radar.run_forever(
                    get_top_symbols=self._get_top_hl_symbols_for_radar,
                    stop_event=event,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("[ERROR] AI Radar background loop error: %s", exc)

        async def _telegram_loop() -> None:
            try:
                await self.telegram_c2.poll_updates_forever(stop_event=event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("[ERROR] Telegram C2 polling loop error: %s", exc)

        tasks = [
            asyncio.create_task(_hl_loop(), name="bolt-hl-loop"),
            asyncio.create_task(_ai_radar_loop(), name="bolt-ai-radar-loop"),
            asyncio.create_task(_reconcile_loop(), name="bolt-reconcile-loop"),
            asyncio.create_task(_digest_loop(), name="bolt-digest-loop"),
            asyncio.create_task(_telegram_loop(), name="bolt-telegram-loop"),
        ]
        if self.settings.enable_engine_c:
            tasks.append(asyncio.create_task(_engine_c_loop(), name="bolt-engine-c-loop"))
        if self.settings.enable_polymarket:
            tasks.append(asyncio.create_task(_pm_loop(), name="bolt-pm-loop"))
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            event.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _register_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
) -> None:
    def _on_signal(sig_name: str) -> None:
        logger.info("[INFO] Received %s; initiating graceful BOLT shutdown...", sig_name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_signal, sig.name)
        except (NotImplementedError, RuntimeError):
            def _sync_handler(_signum: int, _frame: object, _name: str = sig.name) -> None:
                loop.call_soon_threadsafe(_on_signal, _name)

            try:
                signal.signal(sig, _sync_handler)
            except (ValueError, OSError):
                pass


async def async_main(run_once: bool = False) -> None:
    orchestrator = BoltEngineOrchestrator()
    stop_event = asyncio.Event()
    _register_signal_handlers(asyncio.get_running_loop(), stop_event)

    await orchestrator.initialize()
    try:
        if run_once:
            count = await orchestrator.run_single_scan_cycle()
            logger.info("[INFO] Single scan cycle completed. Anomalies found: %d", count)
        else:
            await orchestrator.run_forever(stop_event=stop_event)
    finally:
        await orchestrator.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="BOLT Quantitative Trading Engine")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single scan cycle and exit",
    )
    args = parser.parse_args()
    asyncio.run(async_main(run_once=args.once))


if __name__ == "__main__":
    main()
