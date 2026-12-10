import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, Optional, Sequence, Tuple, Union
import httpx

from src.config.settings import Settings, redact_secrets
from src.domain.dtos import (
    AIVerificationResultDTO,
    AccountLedgerDTO,
    ApprovedOrderDTO,
    FunnelMetricsDTO,
    MarketAnomalyDTO,
    PendingApprovalDTO,
    TradeRecordDTO,
)
from src.domain.enums import OrderStatus, VenueType
from src.domain.interfaces import (
    AccountLedgerRepositoryProtocol,
    BrierRepositoryProtocol,
    PendingApprovalRepositoryProtocol,
    RiskEngineProtocol,
    TradeRepositoryProtocol,
)
from src.infrastructure.db.audit_exporter import export_audit_report_csv

logger = logging.getLogger(__name__)

ApprovalCallbackReturn = Union[
    Optional[TradeRecordDTO],
    Tuple[Optional[TradeRecordDTO], str],
]

ApprovalCallback = Callable[
    [ApprovedOrderDTO, AIVerificationResultDTO],
    Coroutine[Any, Any, ApprovalCallbackReturn],
]

HaltCallback = Callable[
    [datetime, str],
    Coroutine[Any, Any, int],
]


class TelegramBotC2:
    """
    Authenticated Telegram Command & Control (C2) adapter with strictly zero emojis.
    Provides:
    - Strict `chat_id` + `TELEGRAM_ALLOWED_USER_ID` authorization on every command & callback
    - Persistent `SEMI_AUTO` proposals in SQLite `pending_approvals` with strict 5-minute TTL
    - /status, /pnl, /halt, /export command handlers
    - Async long-polling `getUpdates` loop for live C2 & SEMI_AUTO inline button callbacks
    - Telemetry notifications with [INFO], [ANOMALY], [VETO], [ORDER] ASCII prefixes
    """

    SEMI_AUTO_TTL_MINUTES: int = 5

    def __init__(
        self,
        settings: Settings,
        risk_engine: RiskEngineProtocol,
        trade_repo: TradeRepositoryProtocol,
        brier_repo: Optional[BrierRepositoryProtocol] = None,
        ledger_repo: Optional[AccountLedgerRepositoryProtocol] = None,
        pending_approval_repo: Optional[PendingApprovalRepositoryProtocol] = None,
        on_approve_order: Optional[ApprovalCallback] = None,
        on_halt: Optional[HaltCallback] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._settings = settings
        self._risk_engine = risk_engine
        self._trade_repo = trade_repo
        self._brier_repo = brier_repo
        self._ledger_repo = ledger_repo
        self._pending_approval_repo = pending_approval_repo
        self._on_approve_order = on_approve_order
        self._on_halt = on_halt
        self._external_client = http_client is not None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(35.0, connect=10.0)
        )
        self._pending_orders: Dict[str, PendingApprovalDTO] = {}
        self._last_update_id: Optional[int] = None

    async def close(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    def _api_url(self, method: str) -> str:
        token = self._settings.get_telegram_bot_token()
        return f"https://api.telegram.org/bot{token}/{method}"

    def _sanitize_error(self, exc: Exception) -> str:
        raw = f"{type(exc).__name__}: {exc}" if str(exc) else repr(exc)
        return redact_secrets(raw, extra_secrets=self._settings.iter_secret_values())

    def is_authorized(
        self,
        chat_id: Optional[int | str],
        user_id: Optional[int | str] = None,
    ) -> bool:
        """
        Fail-closed authorization gate:
        - When Telegram is completely unconfigured (token, chat_id, and allowed_user empty),
          permits direct local offline invocation (`chat_id is None`).
        - Whenever any Telegram credential is configured, strictly requires
          `str(chat_id) == TELEGRAM_CHAT_ID`, AND if `TELEGRAM_ALLOWED_USER_ID` is set,
          also requires `str(user_id) == TELEGRAM_ALLOWED_USER_ID`.
        """
        bot_token = self._settings.get_telegram_bot_token()
        expected_chat = self._settings.telegram_chat_id.strip()
        expected_user = self._settings.telegram_allowed_user_id.strip()

        if not bot_token and not expected_chat and not expected_user:
            return chat_id is None

        if not expected_chat:
            return False
        if chat_id is None or str(chat_id).strip() != expected_chat:
            return False
        if expected_user:
            if user_id is None or str(user_id).strip() != expected_user:
                return False
        return True

    @staticmethod
    def format_order_proposal_message(
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        order: ApprovedOrderDTO,
        expires_at_utc: Optional[datetime] = None,
    ) -> str:
        expiry_line = (
            f"\nExpires At (UTC): {expires_at_utc.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')} (5m TTL)"
            if expires_at_utc is not None
            else ""
        )
        return (
            f"[ORDER] SEMI_AUTO CONFIRMATION REQUIRED\n"
            f"Order ID: {order.order_id}\n"
            f"Venue: {order.venue.value}\n"
            f"Symbol/Market: {order.symbol_or_market_id}\n"
            f"Question/Context: {anomaly.asset_name_or_question}\n"
            f"Direction: {order.direction.value}\n"
            f"Entry Limit: {order.entry_price_limit}\n"
            f"Stop Loss: {order.stop_loss_price}\n"
            f"Take Profit: {order.take_profit_price}\n"
            f"Size USD: {order.position_size_usd} ({order.position_size_units} units)\n"
            f"Risk USD: {order.risk_amount_usd}\n"
            f"Confidence Score: {verification.final_confidence_score}/100 "
            f"(Win Prob: {verification.estimated_win_probability:.2f})\n"
            f"Catalyst: {verification.primary_catalyst_summary}"
            f"{expiry_line}"
        )

    @staticmethod
    def build_semi_auto_inline_keyboard(order_id: str) -> Dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {
                        "text": "[Approve Trade]",
                        "callback_data": f"APPROVE:{order_id}",
                    },
                    {
                        "text": "[Reject Trade]",
                        "callback_data": f"REJECT:{order_id}",
                    },
                ]
            ]
        }

    @staticmethod
    def format_trade_opened_message(
        trade: TradeRecordDTO,
        anomaly: Optional[MarketAnomalyDTO] = None,
        verification: Optional[AIVerificationResultDTO] = None,
        ledger: Optional[AccountLedgerDTO] = None,
    ) -> str:
        lines = [
            f"[ORDER] TRADE OPENED ({trade.execution_mode.value})",
            f"Order ID: {trade.order_id}",
            f"Venue: {trade.venue.value} | Symbol/Market: {trade.symbol_or_market_id}",
            f"Direction: {trade.direction.value}",
            f"Entry: {trade.entry_price} | SL: {trade.stop_loss_price} | TP: {trade.take_profit_price}",
            f"Size: ${trade.position_size_usd} ({trade.position_size_units} units)",
        ]
        if anomaly is not None:
            if trade.venue == VenueType.HYPERLIQUID:
                oi_str = (
                    f"{anomaly.oi_delta_1h_pct * 100.0:+.2f}%"
                    if anomaly.oi_delta_1h_pct is not None
                    else "N/A"
                )
                clv_str = (
                    f"{anomaly.clv_ratio:.2f}" if anomaly.clv_ratio is not None else "N/A"
                )
                vwap_z_str = (
                    f"{anomaly.vwap_zscore:+.2f}"
                    if anomaly.vwap_zscore is not None
                    else "N/A"
                )
                lines.append(
                    f"Gate 1: RVOL={anomaly.rvol_ratio:.2f}x | OI_1h={oi_str} | "
                    f"CLV={clv_str} | VWAP_z={vwap_z_str}"
                )
            else:
                pm_shift = (
                    f"{anomaly.pm_price_delta_1h:+.4f}"
                    if anomaly.pm_price_delta_1h is not None
                    else "WARMUP"
                )
                hrs_str = (
                    f"{anomaly.hours_to_resolution:.1f}h"
                    if anomaly.hours_to_resolution is not None
                    else "N/A"
                )
                lines.append(
                    f"Gate 1: RVOL={anomaly.rvol_ratio:.2f}x | PM_1h_Shift={pm_shift} | "
                    f"Spread={anomaly.bid_ask_spread} | HrsLeft={hrs_str}"
                )
        if verification is not None:
            lat_str = (
                f"{verification.ai_latency_ms}ms"
                if verification.ai_latency_ms is not None
                else "N/A"
            )
            lines.append(f"Catalyst: {verification.primary_catalyst_summary}")
            lines.append(
                f"Gate 2: Bull={verification.bull_thesis_score} | "
                f"Penalty={verification.red_team_penalty} | "
                f"Final={verification.final_confidence_score}/100 | "
                f"WinProb={verification.estimated_win_probability:.2f} | "
                f"AI_Latency={lat_str}"
            )
        if ledger is not None:
            lines.append(
                f"Ledger: Equity=${ledger.equity_usd:.2f} | "
                f"AvailMargin=${ledger.available_margin_usd:.2f}"
            )
        return "\n".join(lines)

    @staticmethod
    def format_trade_closed_message(
        trade: TradeRecordDTO,
        ledger: Optional[AccountLedgerDTO] = None,
        mean_brier_score: Optional[float] = None,
    ) -> str:
        reason_label = (
            f"{trade.status.value} ({trade.close_reason})"
            if trade.close_reason and trade.close_reason != trade.status.value
            else trade.status.value
        )
        exit_str = str(trade.exit_price) if trade.exit_price is not None else "N/A"
        brier_str = f"{mean_brier_score:.4f}" if mean_brier_score is not None else "N/A"
        lines = [
            f"[ORDER] TRADE CLOSED ({trade.execution_mode.value})",
            f"Order ID: {trade.order_id}",
            f"Venue: {trade.venue.value} | Symbol/Market: {trade.symbol_or_market_id}",
            f"Close Reason: {reason_label}",
            f"Entry vs Exit: {trade.entry_price} -> {exit_str}",
            f"Net PnL: ${trade.realized_pnl_usd:+.4f} | "
            f"Fees: ${trade.fees_paid_usd:.6f} | Slippage: ${trade.slippage_est_usd:.6f}",
            f"Excursions: MFE={trade.max_favorable_excursion_pct:.2f}% | "
            f"MAE={trade.max_adverse_excursion_pct:.2f}%",
        ]
        if ledger is not None:
            lines.append(
                f"Updated Equity: ${ledger.equity_usd:.2f} | Rolling Mean Brier: {brier_str}"
            )
        else:
            lines.append(f"Rolling Mean Brier: {brier_str}")
        return "\n".join(lines)

    @staticmethod
    def format_digest_summary_message(
        period_label: str,
        period_range: str,
        closed_trades: Sequence[TradeRecordDTO],
        mean_brier_score: Optional[float],
        ai_calls_used: int,
        funnel_metrics: FunnelMetricsDTO,
        ledger: Optional[AccountLedgerDTO] = None,
    ) -> str:
        total_closed = len(closed_trades)
        breakevens = [t for t in closed_trades if t.status == OrderStatus.CLOSED_BE]
        decisive_trades = [t for t in closed_trades if t.status != OrderStatus.CLOSED_BE]
        wins = [
            t
            for t in decisive_trades
            if t.status == OrderStatus.CLOSED_TP_TRAIL or t.realized_pnl_usd > Decimal("0")
        ]
        losses = [
            t
            for t in decisive_trades
            if t.status != OrderStatus.CLOSED_TP_TRAIL and t.realized_pnl_usd < Decimal("0")
        ]
        decisive_count = len(decisive_trades)
        win_rate_pct = (len(wins) / decisive_count * 100.0) if decisive_count > 0 else 0.0
        gross_wins = sum((t.realized_pnl_usd for t in closed_trades if t.realized_pnl_usd > Decimal("0")), Decimal("0"))
        gross_losses = abs(sum((t.realized_pnl_usd for t in closed_trades if t.realized_pnl_usd < Decimal("0")), Decimal("0")))
        if gross_losses > Decimal("0"):
            pf_str = f"{float(gross_wins / gross_losses):.2f}"
        elif gross_wins > Decimal("0"):
            pf_str = "INF"
        else:
            pf_str = "0.00"
        net_pnl = sum((t.realized_pnl_usd for t in closed_trades), Decimal("0"))
        total_fees = sum((t.fees_paid_usd for t in closed_trades), Decimal("0"))
        brier_str = f"{mean_brier_score:.4f}" if mean_brier_score is not None else "N/A"
        lines = [
            f"[INFO] BOLT {period_label.upper()} PERFORMANCE DIGEST",
            f"Period (UTC): {period_range}",
            f"Total Closed Trades: {total_closed} | Win Rate: {win_rate_pct:.1f}% | Profit Factor: {pf_str}",
            f"Net PnL: ${net_pnl:+.4f} | Total Fees: ${total_fees:.6f}",
            f"Mean Brier Score: {brier_str} | Paid AI Calls Used: {ai_calls_used}",
            (
                f"Funnel Counts: HL={funnel_metrics.hl_scanned}->{funnel_metrics.hl_passed_gate1} | "
                f"PM={funnel_metrics.pm_scanned}->{funnel_metrics.pm_passed_gate1} | "
                f"ShieldBlocked={funnel_metrics.pre_gate2_shield_blocked} | "
                f"Gate2={funnel_metrics.gate2_approved}pass/{funnel_metrics.gate2_vetoed}veto | "
                f"Opened={funnel_metrics.trades_opened}"
            ),
        ]
        if ledger is not None:
            lines.append(
                f"Account Equity: ${ledger.equity_usd:.2f} (Avail: ${ledger.available_margin_usd:.2f})"
            )
        return "\n".join(lines)

    async def send_message(
        self,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        bot_token = self._settings.get_telegram_bot_token()
        chat_id = self._settings.telegram_chat_id.strip()
        if not bot_token or not chat_id:
            logger.info("[INFO] Telegram C2 local log: %s", text.replace("\n", " | "))
            return {"ok": True, "simulated": True, "text": text}

        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        try:
            response = await self._client.post(self._api_url("sendMessage"), json=payload)
            response.raise_for_status()
            data = response.json()
            return dict(data) if isinstance(data, dict) else {"ok": False}
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "[WARN] Telegram sendMessage failed: %s",
                self._sanitize_error(exc),
            )
            return {"ok": False, "error": self._sanitize_error(exc)}

    async def send_document(
        self,
        file_path: Union[str, Path],
        caption: str = "",
    ) -> Dict[str, Any]:
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            return {"ok": False, "error": f"Document file not found: {path}"}

        bot_token = self._settings.get_telegram_bot_token()
        chat_id = self._settings.telegram_chat_id.strip()
        trimmed_caption = caption[:1024]
        if not bot_token or not chat_id:
            logger.info(
                "[INFO] Telegram C2 local document log: path=%s caption=%s",
                path,
                trimmed_caption.replace("\n", " | "),
            )
            return {
                "ok": True,
                "simulated": True,
                "file_path": str(path),
                "caption": trimmed_caption,
            }

        try:
            file_bytes = path.read_bytes()
            response = await self._client.post(
                self._api_url("sendDocument"),
                data={"chat_id": chat_id, "caption": trimmed_caption},
                files={"document": (path.name, file_bytes, "text/csv")},
            )
            response.raise_for_status()
            data = response.json()
            return dict(data) if isinstance(data, dict) else {"ok": False}
        except (httpx.HTTPError, ValueError, OSError) as exc:
            sanitized = self._sanitize_error(exc)
            logger.warning("[WARN] Telegram sendDocument failed: %s", sanitized)
            return {"ok": False, "error": sanitized}

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: Optional[str] = None,
    ) -> None:
        if not self._settings.get_telegram_bot_token():
            return
        payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:180]
        try:
            resp = await self._client.post(
                self._api_url("answerCallbackQuery"), json=payload
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning(
                "[WARN] Telegram answerCallbackQuery failed: %s",
                self._sanitize_error(exc),
            )

    async def queue_semi_auto_order(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        order: ApprovedOrderDTO,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        ref_now = now_utc or datetime.now(timezone.utc)
        expires_at = ref_now + timedelta(minutes=self.SEMI_AUTO_TTL_MINUTES)
        approval = PendingApprovalDTO(
            order_id=order.order_id,
            anomaly=anomaly,
            verification=verification,
            order=order,
            created_at_utc=ref_now,
            expires_at_utc=expires_at,
            status="PENDING",
        )
        if self._pending_approval_repo is not None:
            await self._pending_approval_repo.save_pending(approval)
        self._pending_orders[order.order_id] = approval

        text = self.format_order_proposal_message(
            anomaly, verification, order, expires_at_utc=expires_at
        )
        markup = self.build_semi_auto_inline_keyboard(order.order_id)
        return await self.send_message(text=text, reply_markup=markup)

    async def _count_active_pending(self, ref_now: datetime) -> int:
        if self._pending_approval_repo is not None:
            await self._pending_approval_repo.expire_stale(now_utc=ref_now)
            active = await self._pending_approval_repo.list_active_pending(now_utc=ref_now)
            return len(active)
        return sum(
            1
            for item in self._pending_orders.values()
            if item.status == "PENDING" and item.expires_at_utc > ref_now
        )

    async def handle_command(
        self,
        command: str,
        now_utc: Optional[datetime] = None,
        export_csv_path: Optional[str] = None,
        chat_id: Optional[int | str] = None,
        user_id: Optional[int | str] = None,
    ) -> str:
        if not self.is_authorized(chat_id=chat_id, user_id=user_id):
            logger.warning(
                "[VETO] Rejected unauthorized Telegram command '%s' from chat_id=%s user_id=%s",
                command.strip().split()[0] if command.strip() else "",
                chat_id,
                user_id,
            )
            return "[VETO] Unauthorized Telegram sender"

        ref_now = now_utc or datetime.now(timezone.utc)
        parts = command.strip().split()
        if not parts:
            return "[WARN] Empty command"
        cmd = parts[0].split("@", 1)[0].lower()

        if cmd == "/status":
            cb_state = await self._risk_engine.check_circuit_breaker(now_utc=ref_now)
            open_trades = await self._trade_repo.list_open_trades()
            pending_count = await self._count_active_pending(ref_now)
            status_str = "HALTED" if cb_state.is_active else "ACTIVE"
            ledger_line = ""
            if self._ledger_repo is not None:
                ledger = await self._ledger_repo.get_ledger(
                    default_initial_equity_usd=self._settings.paper_initial_equity_usd
                )
                ledger_line = (
                    f"Equity USD: ${ledger.equity_usd:.2f} "
                    f"(Avail: ${ledger.available_margin_usd:.2f}, Locked: ${ledger.locked_margin_usd:.2f})\n"
                )
            response_text = (
                f"[INFO] BOLT SYSTEM STATUS: {status_str}\n"
                f"Execution Mode: {self._settings.execution_mode.value}\n"
                f"{ledger_line}"
                f"Open Positions: {len(open_trades)}\n"
                f"Pending SEMI_AUTO Approvals: {pending_count}\n"
                f"Circuit Breaker Reason: {cb_state.reason}"
            )
            await self.send_message(response_text)
            return response_text

        if cmd == "/pnl":
            since_24h = (ref_now - timedelta(hours=24)).isoformat()
            realized_24h = await self._trade_repo.get_rolling_24h_realized_pnl(since_24h)
            open_trades = await self._trade_repo.list_open_trades()
            mean_brier: Optional[float] = None
            if self._brier_repo is not None:
                mean_brier = await self._brier_repo.get_mean_brier_score()
            brier_str = f"{mean_brier:.4f}" if mean_brier is not None else "N/A"
            fees_line = ""
            if self._ledger_repo is not None:
                ledger = await self._ledger_repo.get_ledger(
                    default_initial_equity_usd=self._settings.paper_initial_equity_usd
                )
                fees_line = (
                    f"Account Equity: ${ledger.equity_usd:.2f} | "
                    f"Cumulative Net PnL: ${ledger.realized_pnl_cumulative_usd:.2f} | "
                    f"Total Fees Paid: ${ledger.total_fees_paid_usd:.4f}\n"
                )
            response_text = (
                f"[INFO] BOLT PNL & CALIBRATION REPORT\n"
                f"{fees_line}"
                f"Rolling 24h Realized PnL: ${realized_24h:.2f}\n"
                f"Open Trades Count: {len(open_trades)}\n"
                f"Mean Brier Score: {brier_str}"
            )
            await self.send_message(response_text)
            return response_text

        if cmd == "/export":
            target_csv = (
                export_csv_path or f"{self._settings.reports_dir}/bolt_audit_report.csv"
            )
            out_path, count = await export_audit_report_csv(
                db_path=self._settings.sqlite_db_path,
                output_csv_path=target_csv,
            )
            response_text = (
                f"[INFO] BOLT AUDIT REPORT EXPORTED\n"
                f"Path: {out_path}\n"
                f"Total Rows: {count}"
            )
            doc_res = await self.send_document(out_path, caption=response_text)
            if not doc_res.get("ok"):
                await self.send_message(response_text)
            return response_text

        if cmd == "/halt":
            cb_state = await self._risk_engine.trigger_manual_halt(
                now_utc=ref_now,
                reason="MANUAL_TELEGRAM_HALT",
            )
            if self._pending_approval_repo is not None:
                await self._pending_approval_repo.cancel_all_pending(
                    reason="MANUAL_TELEGRAM_HALT"
                )
            self._pending_orders.clear()

            if self._on_halt is not None:
                cancelled_count = await self._on_halt(ref_now, "MANUAL_TELEGRAM_HALT")
            else:
                cancelled_count = await self._trade_repo.cancel_all_open_trades(
                    ref_now.isoformat()
                )
                if self._ledger_repo is not None:
                    await self._ledger_repo.release_all_locked_margin(now_utc=ref_now)
            response_text = (
                f"[VETO] EMERGENCY HALT ACTIVATED\n"
                f"Reason: {cb_state.reason}\n"
                f"Cancelled/Closed Open Trades: {cancelled_count}"
            )
            await self.send_message(response_text)
            return response_text

        response_text = (
            "[WARN] Unknown command. Supported commands: /status, /pnl, /export, /halt"
        )
        await self.send_message(response_text)
        return response_text

    async def handle_callback_query(
        self,
        callback_data: str,
        chat_id: Optional[int | str] = None,
        user_id: Optional[int | str] = None,
        now_utc: Optional[datetime] = None,
    ) -> str:
        if not self.is_authorized(chat_id=chat_id, user_id=user_id):
            logger.warning(
                "[VETO] Rejected unauthorized Telegram callback from chat_id=%s user_id=%s",
                chat_id,
                user_id,
            )
            return "[VETO] Unauthorized Telegram sender"

        if ":" not in callback_data:
            return "[ERROR] Malformed callback data"

        ref_now = now_utc or datetime.now(timezone.utc)
        action, order_id = callback_data.split(":", 1)

        approval: Optional[PendingApprovalDTO] = None
        if self._pending_approval_repo is not None:
            approval = await self._pending_approval_repo.get_pending(order_id)
        if approval is None:
            approval = self._pending_orders.get(order_id)

        if approval is None or approval.status != "PENDING":
            msg = f"[WARN] Order {order_id} is no longer pending or already processed"
            await self.send_message(msg)
            return msg

        order = approval.order
        verification = approval.verification

        if action == "REJECT":
            if self._pending_approval_repo is not None:
                await self._pending_approval_repo.mark_status(
                    order_id, "REJECTED", reason="OPERATOR_REJECTED"
                )
            self._pending_orders.pop(order_id, None)
            msg = (
                f"[VETO] Rejected SEMI_AUTO order {order.order_id} "
                f"({order.venue.value} {order.symbol_or_market_id})"
            )
            await self.send_message(msg)
            return msg

        if action == "APPROVE":
            # Enforce strict 5-minute TTL on persisted SEMI_AUTO approvals
            if ref_now > approval.expires_at_utc:
                if self._pending_approval_repo is not None:
                    await self._pending_approval_repo.mark_status(
                        order_id, "EXPIRED", reason="TTL_EXPIRED"
                    )
                self._pending_orders.pop(order_id, None)
                msg = (
                    f"[VETO] Expired SEMI_AUTO order {order.order_id}: "
                    f"exceeded {self.SEMI_AUTO_TTL_MINUTES}-minute approval TTL"
                )
                await self.send_message(msg)
                return msg

            if self._on_approve_order is not None:
                try:
                    raw_res = await self._on_approve_order(order, verification)
                except Exception as exc:
                    reason_str = self._sanitize_error(exc)
                    if self._pending_approval_repo is not None:
                        await self._pending_approval_repo.mark_status(
                            order_id, "REJECTED", reason=reason_str
                        )
                    self._pending_orders.pop(order_id, None)
                    msg = f"[ERROR] SEMI_AUTO order {order.order_id} execution failed: {reason_str}"
                    await self.send_message(msg)
                    return msg

                if isinstance(raw_res, tuple) and len(raw_res) == 2:
                    trade_res, reason_str = raw_res
                else:
                    trade_res = raw_res
                    reason_str = (
                        "OK" if trade_res is not None else "Pre-execution risk validation rejected"
                    )

                if trade_res is None:
                    if self._pending_approval_repo is not None:
                        await self._pending_approval_repo.mark_status(
                            order_id, "REJECTED", reason=reason_str
                        )
                    self._pending_orders.pop(order_id, None)
                    msg = (
                        f"[VETO] Blocked SEMI_AUTO order {order.order_id}: {reason_str}"
                    )
                    await self.send_message(msg)
                    return msg

            if self._pending_approval_repo is not None:
                await self._pending_approval_repo.mark_status(
                    order_id, "APPROVED", reason="EXECUTED"
                )
            self._pending_orders.pop(order_id, None)
            msg = (
                f"[ORDER] Approved and executed SEMI_AUTO order {order.order_id} "
                f"({order.venue.value} {order.symbol_or_market_id} {order.direction.value})"
            )
            await self.send_message(msg)
            return msg

        return f"[WARN] Unrecognized callback action: {action}"

    async def handle_update(self, update: Dict[str, Any]) -> Optional[str]:
        """Processes a single raw Telegram Bot API Update dict with strict authorization."""
        if "message" in update and isinstance(update["message"], dict):
            msg = update["message"]
            chat_id = msg.get("chat", {}).get("id")
            user_id = msg.get("from", {}).get("id")
            text = str(msg.get("text") or "").strip()
            if text.startswith("/"):
                return await self.handle_command(
                    command=text,
                    chat_id=chat_id,
                    user_id=user_id,
                )
            return None

        if "callback_query" in update and isinstance(update["callback_query"], dict):
            cb = update["callback_query"]
            chat_id = cb.get("message", {}).get("chat", {}).get("id")
            user_id = cb.get("from", {}).get("id")
            cb_id = str(cb.get("id") or "")
            data = str(cb.get("data") or "")
            result = await self.handle_callback_query(
                callback_data=data,
                chat_id=chat_id,
                user_id=user_id,
            )
            if cb_id:
                await self.answer_callback_query(cb_id, text=result)
            return result

        return None

    async def poll_updates_once(self, poll_timeout_sec: int = 20) -> int:
        if not self._settings.get_telegram_bot_token():
            return 0

        params: Dict[str, Any] = {
            "timeout": poll_timeout_sec,
            "allowed_updates": ["message", "callback_query"],
        }
        if self._last_update_id is not None:
            params["offset"] = self._last_update_id + 1

        try:
            response = await self._client.post(
                self._api_url("getUpdates"),
                json=params,
                timeout=httpx.Timeout(float(poll_timeout_sec) + 10.0, connect=10.0),
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "[WARN] Telegram getUpdates poll failed: %s",
                self._sanitize_error(exc),
            )
            return 0

        if not isinstance(payload, dict) or not payload.get("ok"):
            return 0

        updates = payload.get("result")
        if not isinstance(updates, list):
            return 0

        processed = 0
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            upd_id = upd.get("update_id")
            if isinstance(upd_id, int):
                self._last_update_id = max(self._last_update_id or upd_id, upd_id)
            try:
                await self.handle_update(upd)
                processed += 1
            except Exception as exc:
                logger.error(
                    "[ERROR] Telegram update processing error: %s",
                    self._sanitize_error(exc),
                )
        return processed

    async def poll_updates_forever(
        self,
        stop_event: asyncio.Event,
        poll_timeout_sec: int = 20,
    ) -> None:
        if not self._settings.get_telegram_bot_token():
            logger.info("[INFO] Telegram bot token unset; inbound C2 polling disabled.")
            await stop_event.wait()
            return

        if not self._settings.telegram_chat_id.strip():
            logger.warning(
                "[WARN] TELEGRAM_BOT_TOKEN is set without TELEGRAM_CHAT_ID; "
                "all inbound commands will be rejected (fail-closed)."
            )

        logger.info("[INFO] Telegram C2 getUpdates polling loop started.")
        while not stop_event.is_set():
            poll_task = asyncio.create_task(
                self.poll_updates_once(poll_timeout_sec=poll_timeout_sec)
            )
            stop_task = asyncio.create_task(stop_event.wait())
            done, pending = await asyncio.wait(
                {poll_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
                try:
                    await p
                except asyncio.CancelledError:
                    pass
            if stop_event.is_set():
                break
            await asyncio.sleep(0.5)
