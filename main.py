import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler
import signal
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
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
    BtcRegimeSnapshotDTO,
    MarketAnomalyDTO,
    RiskStateDTO,
    TradeRecordDTO,
)
from src.domain.enums import (
    BtcRegimeState,
    ExecutionMode,
    SignalDirection,
    StrategyType,
    VenueType,
)
from src.domain.precision import round_hyperliquid_price, round_polymarket_price
from src.infrastructure.db.audit_exporter import export_audit_report_csv
from src.infrastructure.db.repositories import (
    AIVerificationRepository,
    AccountLedgerRepository,
    AnomalyRepository,
    BrierRepository,
    FunnelMetricsRepository,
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
from src.use_cases.gate1_quant_filter import Gate1QuantFilter, compute_btc_4h_regime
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
        self._latest_live_prices: Dict[str, Decimal] = {}
        self._latest_pm_token_prices: Dict[str, Decimal] = {}
        self._empty_reconcile_ticks: int = 0
        self._btc_regime: BtcRegimeSnapshotDTO = BtcRegimeSnapshotDTO(
            state=BtcRegimeState.NEUTRAL,
            computed_at_utc=datetime.now(timezone.utc),
        )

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

        self.gate1 = Gate1QuantFilter(
            hyperliquid_client=self.hl_client,
            polymarket_client=self.pm_client,
            pm_snapshot_repo=self.pm_snapshot_repo,
            hl_min_rvol=self.settings.hl_min_rvol,
            hl_min_oi_delta_1h=self.settings.hl_min_oi_delta_1h,
            hl_max_breakout_vwap_zscore=self.settings.hl_max_breakout_vwap_zscore,
            enable_polymarket=self.settings.enable_polymarket,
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
            enable_polymarket=self.settings.enable_polymarket,
            hl_sl_atr_multiplier=self.settings.hl_sl_atr_multiplier,
            hl_min_sl_distance_pct=self.settings.hl_min_sl_distance_pct,
            hl_max_sl_distance_pct=self.settings.hl_max_sl_distance_pct,
            symbol_sl_cooldown_hours=self.settings.symbol_sl_cooldown_hours,
            counter_trend_risk_scale=self.settings.counter_trend_risk_scale,
            tier1_risk_pct=self.settings.tier1_risk_pct,
            tier2_risk_pct=self.settings.tier2_risk_pct,
            tier3_locked_risk_pct=self.settings.tier3_locked_risk_pct,
            tier3_unlocked_risk_pct=self.settings.tier3_unlocked_risk_pct,
            tier3_min_trades_unlock=self.settings.tier3_min_trades_unlock,
            tier3_brier_unlock_threshold=self.settings.tier3_brier_unlock_threshold,
            max_portfolio_open_risk_pct=self.settings.max_portfolio_open_risk_pct,
            circuit_breaker_hours=self.settings.circuit_breaker_hours,
            tp_sl_ratio=self.settings.tp_sl_ratio,
            tp_sl_ratio_mean_rev=self.settings.tp_sl_ratio_mean_rev,
            runner_max_tp_r=self.settings.runner_max_tp_r,
            trailing_be_multiplier=self.settings.trailing_be_multiplier,
            trailing_be_multiplier_mean_rev=self.settings.trailing_be_multiplier_mean_rev,
            pm_max_entry_price=self.settings.pm_max_entry_price,
            pm_min_rr_ratio=self.settings.pm_min_rr_ratio,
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
        )

        async def _rule2_halt_handler(ref_now: datetime, reason: str) -> int:
            return await self.portfolio.emergency_halt_and_cancel(
                now_utc=ref_now,
                reason=reason,
                live_prices=self._latest_live_prices or None,
                live_token_prices=self._latest_pm_token_prices or None,
                preserve_protected_winners=True,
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
            "[INFO] BOLT Engine initialized (mode=%s, db=%s, equity=$%.2f, search_model=%s, judge_model=%s)",
            self.settings.execution_mode.value,
            self.settings.sqlite_db_path,
            ledger.equity_usd,
            active_search_model,
            self.settings.gemini_decision_model,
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
        if venue == VenueType.HYPERLIQUID:
            return total * Decimal(str(self.settings.effective_hyperliquid_allocation_pct))
        return total * Decimal(str(self.settings.effective_polymarket_allocation_pct))

    async def refresh_btc_4h_regime(
        self,
        now_utc: Optional[datetime] = None,
    ) -> BtcRegimeSnapshotDTO:
        """
        BOLT v2.1.3 Adaptive BTC 4H Macro Regime Updater (1 lightweight cached REST call
        per 5m HL scan cycle, $0 AI cost). Fails open to NEUTRAL if the BTC candle fetch
        fails or times out so scanning never stalls.
        """
        ref_now = now_utc or datetime.now(timezone.utc)
        now_ms = int(ref_now.timestamp() * 1000)
        start_ms = now_ms - (104 * 3_600_000)
        try:
            candles_1h = await self.hl_client.fetch_candles(
                coin="BTC",
                interval="1h",
                start_time_ms=start_ms,
                end_time_ms=now_ms,
            )
            snapshot = compute_btc_4h_regime(
                candles_1h=candles_1h,
                now_utc=ref_now,
                now_ms=now_ms,
            )
        except Exception as exc:
            logger.warning(
                "[WARN] BTC 4H regime fetch failed (failing open to NEUTRAL): %s",
                exc,
            )
            snapshot = BtcRegimeSnapshotDTO(
                state=BtcRegimeState.NEUTRAL,
                computed_at_utc=ref_now,
            )

        self._btc_regime = snapshot
        self.gate3.set_btc_regime(snapshot)
        chg6_str = (
            f"{snapshot.btc_6h_chg_pct:+.2f}%"
            if snapshot.btc_6h_chg_pct is not None
            else "N/A"
        )
        chg24_str = (
            f"{snapshot.btc_24h_chg_pct:+.2f}%"
            if snapshot.btc_24h_chg_pct is not None
            else "N/A"
        )
        self.telemetry_bus.emit(
            venue=VenueType.HYPERLIQUID.value,
            symbol="BTC",
            strategy="MACRO_REGIME",
            stage="REGIME_STATUS",
            outcome="PASS",
            direction="NONE",
            reason=f"BTC 4H regime={snapshot.state.value} 6h={chg6_str} 24h={chg24_str}",
            metrics={
                "state": snapshot.state.value,
                "btc_price": snapshot.btc_price,
                "ema20_4h": snapshot.ema20_4h,
                "btc_6h_chg_pct": snapshot.btc_6h_chg_pct,
                "btc_24h_chg_pct": snapshot.btc_24h_chg_pct,
            },
            ts_utc=ref_now,
        )
        return snapshot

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

    async def _apply_live_requote_and_spike_guard(
        self,
        anomaly: MarketAnomalyDTO,
        order: ApprovedOrderDTO,
        started_monotonic: float,
    ) -> Optional[ApprovedOrderDTO]:
        """
        BOLT v2.1.2 Post-Gate-2 Live Re-Quote, Loose Flash-Spike Guard & Honest Paper Fill:
        - Fetches fresh `execution_quote_price` immediately after Gate 2 approval.
        - Aborts with `STALE_PRICE_ABORT` ONLY on extreme adverse flash spikes:
          * Hyperliquid: adverse drift > max(0.75 * init_sl_distance_pct, 0.015)
          * Polymarket: adverse price move > $0.05 (5 cents) OR live > PM_MAX_ENTRY_PRICE (0.65)
        - In PAPER mode, rebases entry_price_limit, stop_loss_price, take_profit_price,
          and notional around the fresh execution quote (+ existing slippage model) and
          records `quote_drift_pct` and `total_exec_delay_ms`.
        """
        total_delay_ms = max(0, int(round((time.monotonic() - started_monotonic) * 1000.0)))

        # Mode 1 POLY_STRUCTURAL_ARB uses paired YES+NO combined ask (0ms bypass)
        if order.strategy_type == StrategyType.POLY_STRUCTURAL_ARB:
            return order.model_copy(
                update={
                    "quote_drift_pct": 0.0,
                    "total_exec_delay_ms": total_delay_ms,
                }
            )

        live_quote = await self.fetch_live_price_for_order(order)
        if live_quote is None or not live_quote.is_finite() or live_quote <= Decimal("0"):
            return order.model_copy(
                update={
                    "quote_drift_pct": 0.0,
                    "total_exec_delay_ms": total_delay_ms,
                }
            )

        ref_px = order.entry_price_limit
        if ref_px <= Decimal("0"):
            return None

        if order.venue == VenueType.HYPERLIQUID:
            is_long = order.direction == SignalDirection.LONG
            init_sl_dist = abs(order.entry_price_limit - order.stop_loss_price)
            init_sl_dist_pct = init_sl_dist / ref_px
            adverse_move = (live_quote - ref_px) if is_long else (ref_px - live_quote)
            signed_drift_ratio = adverse_move / ref_px
            adverse_drift_ratio = max(Decimal("0"), signed_drift_ratio)
            quote_drift_pct = round(float(signed_drift_ratio) * 100.0, 4)

            max_adverse_ratio = max(
                self.settings.max_chase_drift_r * init_sl_dist_pct,
                self.settings.max_chase_drift_pct,
            )
            if adverse_drift_ratio > max_adverse_ratio:
                logger.warning(
                    "[VETO] STALE_PRICE_ABORT on HYPERLIQUID %s: adverse_drift=%.2f%% > max=%.2f%% "
                    "(anomaly_px=%s, live_px=%s, delay_ms=%d)",
                    order.symbol_or_market_id,
                    float(adverse_drift_ratio) * 100.0,
                    float(max_adverse_ratio) * 100.0,
                    ref_px,
                    live_quote,
                    total_delay_ms,
                )
                self.telemetry_bus.emit(
                    venue=order.venue.value,
                    symbol=order.symbol_or_market_id,
                    strategy=order.strategy_type.value,
                    stage="EXECUTION",
                    outcome="DROP",
                    direction=order.direction.value,
                    reason=(
                        f"STALE_PRICE_ABORT: adverse drift {float(adverse_drift_ratio) * 100.0:.2f}% "
                        f"> {float(max_adverse_ratio) * 100.0:.2f}%"
                    ),
                    metrics={
                        "anomaly_price": ref_px,
                        "execution_quote_price": live_quote,
                        "quote_drift_pct": quote_drift_pct,
                        "total_exec_delay_ms": total_delay_ms,
                    },
                )
                return None

            if self.settings.execution_mode == ExecutionMode.PAPER:
                sz_dec = order.sz_decimals if order.sz_decimals is not None else 2
                fill_px = round_hyperliquid_price(live_quote, sz_decimals=sz_dec)
                delta_sl = abs(order.entry_price_limit - order.stop_loss_price)
                delta_tp = abs(order.take_profit_price - order.entry_price_limit)
                if is_long:
                    new_sl_raw = fill_px - delta_sl
                    new_tp_raw = fill_px + delta_tp
                    if (
                        order.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
                        and anomaly.daily_vwap_price is not None
                        and anomaly.daily_vwap_price.is_finite()
                        and anomaly.daily_vwap_price > fill_px
                    ):
                        new_tp_raw = min(new_tp_raw, anomaly.daily_vwap_price)
                    if new_sl_raw <= Decimal("0"):
                        return None
                else:
                    new_sl_raw = fill_px + delta_sl
                    new_tp_raw = fill_px - delta_tp
                    if new_tp_raw <= Decimal("0"):
                        new_tp_raw = max(
                            fill_px * Decimal("0.01"),
                            fill_px - (self.settings.tp_sl_ratio * delta_sl),
                        )
                    if (
                        order.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
                        and anomaly.daily_vwap_price is not None
                        and anomaly.daily_vwap_price.is_finite()
                        and Decimal("0") < anomaly.daily_vwap_price < fill_px
                    ):
                        new_tp_raw = max(new_tp_raw, anomaly.daily_vwap_price)
                    if new_tp_raw <= Decimal("0"):
                        return None

                new_sl = round_hyperliquid_price(new_sl_raw, sz_decimals=sz_dec)
                new_tp = round_hyperliquid_price(new_tp_raw, sz_decimals=sz_dec)
                if is_long and not (Decimal("0") < new_sl < fill_px < new_tp):
                    return None
                if (not is_long) and not (Decimal("0") < new_tp < fill_px < new_sl):
                    return None

                # BOLT v2.1.3 post-rebase SL bounds re-validation
                sl_ok_post, sl_code_post, sl_reason_post = Gate3RiskEngine.check_hyperliquid_sl_distance_bounds(
                    entry_price=fill_px,
                    sl_distance=abs(fill_px - new_sl),
                    min_sl_distance_pct=self.settings.hl_min_sl_distance_pct,
                    max_sl_distance_pct=self.settings.hl_max_sl_distance_pct,
                )
                if not sl_ok_post:
                    logger.warning(
                        "[VETO] Post-rebase %s on HYPERLIQUID %s: %s",
                        sl_code_post,
                        order.symbol_or_market_id,
                        sl_reason_post,
                    )
                    self.telemetry_bus.emit(
                        venue=order.venue.value,
                        symbol=order.symbol_or_market_id,
                        strategy=order.strategy_type.value,
                        stage="EXECUTION",
                        outcome="DROP",
                        direction=order.direction.value,
                        reason=sl_reason_post,
                        metrics={"drop_code": sl_code_post, "fill_px": fill_px, "sl": new_sl},
                    )
                    return None

                new_notional = (order.position_size_units * fill_px).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                new_risk = (order.position_size_units * abs(fill_px - new_sl)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                return order.model_copy(
                    update={
                        "entry_price_limit": fill_px,
                        "stop_loss_price": new_sl,
                        "take_profit_price": new_tp,
                        "position_size_usd": new_notional,
                        "risk_amount_usd": new_risk,
                        "quote_drift_pct": quote_drift_pct,
                        "total_exec_delay_ms": total_delay_ms,
                    }
                )

            return order.model_copy(
                update={
                    "quote_drift_pct": quote_drift_pct,
                    "total_exec_delay_ms": total_delay_ms,
                }
            )

        if order.venue == VenueType.POLYMARKET:
            adverse_diff = live_quote - ref_px
            quote_drift_pct = round(float(adverse_diff / ref_px) * 100.0, 4)
            if (
                adverse_diff > self.settings.pm_max_chase_drift
                or live_quote > self.settings.pm_max_entry_price
            ):
                logger.warning(
                    "[VETO] STALE_PRICE_ABORT on POLYMARKET %s: live=%s vs ref=%s "
                    "(diff=%+.4f, max_drift=%s, max_entry=%s, delay_ms=%d)",
                    order.symbol_or_market_id,
                    live_quote,
                    ref_px,
                    adverse_diff,
                    self.settings.pm_max_chase_drift,
                    self.settings.pm_max_entry_price,
                    total_delay_ms,
                )
                self.telemetry_bus.emit(
                    venue=order.venue.value,
                    symbol=order.symbol_or_market_id,
                    strategy=order.strategy_type.value,
                    stage="EXECUTION",
                    outcome="DROP",
                    direction=order.direction.value,
                    reason=(
                        f"STALE_PRICE_ABORT: PM live={live_quote} vs ref={ref_px} "
                        f"(diff={adverse_diff:+.4f})"
                    ),
                    metrics={
                        "anomaly_price": ref_px,
                        "execution_quote_price": live_quote,
                        "quote_drift_pct": quote_drift_pct,
                        "total_exec_delay_ms": total_delay_ms,
                    },
                )
                return None

            if self.settings.execution_mode == ExecutionMode.PAPER:
                tick = order.tick_size
                fill_px = round_polymarket_price(
                    live_quote, tick_size=tick, rounding=ROUND_DOWN
                )
                new_sl = round_polymarket_price(
                    max(tick, fill_px * Decimal("0.25")),
                    tick_size=tick,
                    rounding=ROUND_DOWN,
                )
                if new_sl >= fill_px:
                    new_sl = max(tick, fill_px - tick)
                new_tp = order.take_profit_price
                if new_tp <= fill_px:
                    new_tp = round_polymarket_price(
                        min(Decimal("0.98"), fill_px + tick),
                        tick_size=tick,
                        rounding=ROUND_DOWN,
                    )
                # BOLT v2.1.3 Post-Rebase Implied R:R Enforcement (strictly AFTER live re-quote + rebase)
                ok_pm_post, pm_post_reason = Gate3RiskEngine.check_polymarket_entry_and_rr_sanity(
                    entry_price=fill_px,
                    tick_size=tick,
                    max_entry_price=self.settings.pm_max_entry_price,
                    min_rr_ratio=self.settings.pm_min_rr_ratio,
                    tp_price=new_tp,
                    sl_price=new_sl,
                )
                if not ok_pm_post:
                    logger.warning(
                        "[VETO] PM_RR_POST_REQUOTE_REJECT on POLYMARKET %s: %s "
                        "(entry=%s sl=%s tp=%s, delay_ms=%d)",
                        order.symbol_or_market_id,
                        pm_post_reason,
                        fill_px,
                        new_sl,
                        new_tp,
                        total_delay_ms,
                    )
                    self.telemetry_bus.emit(
                        venue=order.venue.value,
                        symbol=order.symbol_or_market_id,
                        strategy=order.strategy_type.value,
                        stage="EXECUTION",
                        outcome="DROP",
                        direction=order.direction.value,
                        reason=f"PM_RR_POST_REQUOTE_REJECT: {pm_post_reason}",
                        metrics={
                            "drop_code": "PM_RR_POST_REQUOTE_REJECT",
                            "entry_price": fill_px,
                            "stop_loss": new_sl,
                            "take_profit": new_tp,
                            "quote_drift_pct": quote_drift_pct,
                            "total_exec_delay_ms": total_delay_ms,
                        },
                    )
                    return None

                new_notional = (order.position_size_units * fill_px).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                )
                new_risk = ((fill_px - new_sl) * order.position_size_units).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                )
                return order.model_copy(
                    update={
                        "entry_price_limit": fill_px,
                        "stop_loss_price": new_sl,
                        "take_profit_price": new_tp,
                        "position_size_usd": new_notional,
                        "risk_amount_usd": new_risk,
                        "quote_drift_pct": quote_drift_pct,
                        "total_exec_delay_ms": total_delay_ms,
                    }
                )

            # LIVE / SEMI_AUTO post-requote Polymarket implied R:R enforcement
            ok_pm_live, pm_live_reason = Gate3RiskEngine.check_polymarket_entry_and_rr_sanity(
                entry_price=live_quote,
                tick_size=order.tick_size,
                max_entry_price=self.settings.pm_max_entry_price,
                min_rr_ratio=self.settings.pm_min_rr_ratio,
                tp_price=order.take_profit_price,
                sl_price=order.stop_loss_price,
            )
            if not ok_pm_live:
                logger.warning(
                    "[VETO] PM_RR_POST_REQUOTE_REJECT on LIVE POLYMARKET %s: %s",
                    order.symbol_or_market_id,
                    pm_live_reason,
                )
                self.telemetry_bus.emit(
                    venue=order.venue.value,
                    symbol=order.symbol_or_market_id,
                    strategy=order.strategy_type.value,
                    stage="EXECUTION",
                    outcome="DROP",
                    direction=order.direction.value,
                    reason=f"PM_RR_POST_REQUOTE_REJECT: {pm_live_reason}",
                    metrics={"drop_code": "PM_RR_POST_REQUOTE_REJECT"},
                )
                return None

            return order.model_copy(
                update={
                    "quote_drift_pct": quote_drift_pct,
                    "total_exec_delay_ms": total_delay_ms,
                }
            )

        return order.model_copy(
            update={
                "quote_drift_pct": 0.0,
                "total_exec_delay_ms": total_delay_ms,
            }
        )

    async def _finalize_post_gate2_execution(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        started_monotonic: float,
        account_equity_usd: Optional[Decimal] = None,
    ) -> Optional[ApprovedOrderDTO]:
        approved_order = await self.gate3.evaluate_and_size(
            anomaly=anomaly,
            verification=verification,
            account_equity_usd=account_equity_usd,
        )
        if approved_order is None:
            return None

        final_order = await self._apply_live_requote_and_spike_guard(
            anomaly=anomaly,
            order=approved_order,
            started_monotonic=started_monotonic,
        )
        if final_order is None:
            return None

        if self.settings.execution_mode == ExecutionMode.SEMI_AUTO:
            await self.telegram_c2.queue_semi_auto_order(
                anomaly=anomaly,
                verification=verification,
                order=final_order,
            )
        else:
            await self.portfolio.execute_approved_order(
                order=final_order,
                verification=verification,
            )
            await self._record_funnel_metrics(
                now_utc=anomaly.timestamp_utc,
                trades_opened=1,
            )
        return final_order

    async def process_anomaly_through_funnel(
        self,
        anomaly: MarketAnomalyDTO,
        account_equity_usd: Optional[Decimal] = None,
        bypass_pre_gate2_shield: bool = False,
    ) -> Optional[ApprovedOrderDTO]:
        started_mono = time.monotonic()
        if not bypass_pre_gate2_shield:
            async with self._quota_lock:
                allowed = await self.portfolio.filter_anomalies_pre_gate2(
                    anomalies=[anomaly],
                    risk_engine=self.gate3,
                    now_utc=anomaly.timestamp_utc,
                )
                if not allowed:
                    await self._record_funnel_metrics(
                        now_utc=anomaly.timestamp_utc,
                        pre_gate2_shield_blocked=1,
                    )
                    return None
                if (
                    anomaly.strategy_type != StrategyType.POLY_STRUCTURAL_ARB
                    and not self.gate2.is_fallback_quant_only_mode()
                ):
                    await self.anomaly_repo.save_anomaly(anomaly, passed_gate2=False)
                    await self.verification_repo.record_evaluation_attempt(
                        anomaly.anomaly_id,
                        is_paid_call=True,
                        evaluated_at_utc=anomaly.timestamp_utc,
                    )

        async with self._gate2_semaphore:
            verification, passed_gate2 = await self.gate2.verify_anomaly(anomaly)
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

        return await self._finalize_post_gate2_execution(
            anomaly=anomaly,
            verification=verification,
            started_monotonic=started_mono,
            account_equity_usd=account_equity_usd,
        )

    async def process_anomalies_batch(
        self,
        anomalies: list[MarketAnomalyDTO],
    ) -> list[ApprovedOrderDTO]:
        if not anomalies:
            return []

        batch_now_utc = anomalies[0].timestamp_utc

        # Stage 1: Atomic Pre-Gate-2 Cost Shield & quota reservation under self._quota_lock
        async with self._quota_lock:
            shielded = await self.portfolio.filter_anomalies_pre_gate2(
                anomalies=anomalies,
                risk_engine=self.gate3,
                now_utc=batch_now_utc,
            )
            blocked_count = max(0, len(anomalies) - len(shielded))
            if blocked_count > 0:
                await self._record_funnel_metrics(
                    now_utc=batch_now_utc,
                    pre_gate2_shield_blocked=blocked_count,
                )
            is_paid_mode = not self.gate2.is_fallback_quant_only_mode()
            for anom in shielded:
                if (
                    is_paid_mode
                    and anom.strategy_type != StrategyType.POLY_STRUCTURAL_ARB
                ):
                    await self.anomaly_repo.save_anomaly(anom, passed_gate2=False)
                    await self.verification_repo.record_evaluation_attempt(
                        anom.anomaly_id,
                        is_paid_call=True,
                        evaluated_at_utc=anom.timestamp_utc,
                    )

        if not shielded:
            return []

        # Stage 2: Parallel Gate 2 evaluation bounded by asyncio.Semaphore(3)
        async def _eval_single_gate2(
            anom: MarketAnomalyDTO,
        ) -> Tuple[MarketAnomalyDTO, AIVerificationResultDTO, bool, float]:
            t_start = time.monotonic()
            async with self._gate2_semaphore:
                verif, passed = await self.gate2.verify_anomaly(anom)
                return anom, verif, passed, t_start

        raw_results = await asyncio.gather(
            *[_eval_single_gate2(anom) for anom in shielded],
            return_exceptions=True,
        )

        # Stage 3: Serialized Gate 3, Live Re-Quote & Execution under self._funnel_lock
        approved_orders: list[ApprovedOrderDTO] = []
        for idx, res in enumerate(raw_results):
            if isinstance(res, BaseException):
                logger.error(
                    "[ERROR] Parallel Gate 2 evaluation failed for %s: %s",
                    shielded[idx].symbol_or_market_id,
                    res,
                )
                continue
            anom, verif, passed_gate2, t_start = res
            if not passed_gate2:
                await self._record_funnel_metrics(
                    now_utc=anom.timestamp_utc,
                    gate2_vetoed=1,
                )
                continue
            await self._record_funnel_metrics(
                now_utc=anom.timestamp_utc,
                gate2_approved=1,
            )
            async with self._funnel_lock:
                order = await self._finalize_post_gate2_execution(
                    anomaly=anom,
                    verification=verif,
                    started_monotonic=t_start,
                )
                if order is not None:
                    approved_orders.append(order)

        return approved_orders

    async def run_single_scan_cycle(self) -> int:
        await self.refresh_btc_4h_regime()
        hl_anomalies = await self.gate1.scan_hyperliquid()
        await self._record_funnel_metrics(
            hl_scanned=self.gate1.last_hl_scanned_count,
            hl_passed_gate1=len(hl_anomalies),
        )
        pm_anomalies: list[MarketAnomalyDTO] = []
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

    async def monitor_open_positions_fast_once(self) -> int:
        """
        BOLT v2.1.3 Fast 15-Second Open-Position Monitor (`POSITION_MONITOR_INTERVAL_SECONDS=15`):
        - Zero Idle API Waste: skips `allMids` and Polymarket midpoint polling completely
          when 0 positions are open in SQLite.
        - When >= 1 position is open, polls lightweight `allMids` (and PM midpoints if any
          PM trade is open) to evaluate ratchets, MFE/MAE, SL/TP hits, and Rule 2 CB 4x faster.
        """
        open_trades = await self.trade_repo.list_open_trades()
        if not open_trades:
            return 0

        live_prices: Dict[str, Decimal] = {}
        pm_token_prices: Dict[str, Decimal] = {}

        hl_open = [t for t in open_trades if t.venue == VenueType.HYPERLIQUID]
        if hl_open:
            try:
                live_prices = await self.hl_client.fetch_all_mids()
            except Exception as exc:
                logger.warning("[WARN] Fast 15s HL allMids fetch failed: %s", exc)

        pm_open = [t for t in open_trades if t.venue == VenueType.POLYMARKET]
        if pm_open:
            token_ids = [t.target_token_id for t in pm_open if t.target_token_id]
            if token_ids:
                try:
                    pm_token_prices = await self.pm_client.fetch_midpoints_batch(token_ids)
                except Exception as exc:
                    logger.warning("[WARN] Fast 15s PM midpoints fetch failed: %s", exc)

        if not live_prices and not pm_token_prices:
            return 0

        cb_alert_text: Optional[str] = None
        async with self._funnel_lock:
            if live_prices:
                self._latest_live_prices.update(live_prices)
            if pm_token_prices:
                self._latest_pm_token_prices.update(pm_token_prices)

            updated = await self.portfolio.reconcile_open_positions(
                live_prices=live_prices,
                live_token_prices=pm_token_prices,
            )

            remaining_open = await self.trade_repo.list_open_trades()
            if remaining_open:
                unrealized_pnl = await self.portfolio.calculate_unrealized_pnl(
                    live_prices=self._latest_live_prices,
                    live_token_prices=self._latest_pm_token_prices,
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
                        f"[VETO] CIRCUIT BREAKER TRIGGERED DURING FAST MONITOR\n"
                        f"Reason: {cb_state.reason}\n"
                        f"Rolling 24h PnL (incl. unrealized): ${cb_state.rolling_24h_pnl_usd:.2f}"
                    )

        if cb_alert_text is not None:
            await self.telegram_c2.send_message(cb_alert_text)
        return len(updated)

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
        if hl_open:
            hl_ctxs = await self.hl_client.fetch_meta_and_asset_ctxs()
            for ctx in hl_ctxs:
                live_prices[ctx.coin] = (
                    ctx.mid_px if ctx.mid_px > Decimal("0") else ctx.mark_px
                )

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
                live_token_prices=pm_token_prices,
                resolved_markets=resolved_markets,
                hl_clearinghouse_state=hl_clearinghouse_state,
                hl_open_orders=hl_open_orders,
                hl_user_fills=hl_user_fills,
                pm_positions=pm_positions,
                pm_open_orders=pm_open_orders,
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
                    await self.refresh_btc_4h_regime()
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
                if self.settings.enable_polymarket:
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

        async def _position_monitor_loop() -> None:
            monitor_interval = max(1, int(self.settings.position_monitor_interval_seconds))
            while not event.is_set():
                try:
                    await self.monitor_open_positions_fast_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("[ERROR] Fast position monitor loop error: %s", exc)
                await _wait_or_stop(event, monitor_interval)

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

        async def _telegram_loop() -> None:
            try:
                await self.telegram_c2.poll_updates_forever(stop_event=event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("[ERROR] Telegram C2 polling loop error: %s", exc)

        tasks = [
            asyncio.create_task(_hl_loop(), name="bolt-hl-loop"),
            asyncio.create_task(_position_monitor_loop(), name="bolt-position-monitor-loop"),
            asyncio.create_task(_reconcile_loop(), name="bolt-reconcile-loop"),
            asyncio.create_task(_digest_loop(), name="bolt-digest-loop"),
            asyncio.create_task(_telegram_loop(), name="bolt-telegram-loop"),
        ]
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
