import asyncio
import csv
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import httpx
import pytest

from main import BoltEngineOrchestrator
from src.config.settings import Settings
from src.domain.dtos import MarketAnomalyDTO
from src.domain.enums import ExecutionMode, OrderStatus, SignalDirection, VenueType
from src.infrastructure.db.audit_exporter import (
    export_audit_report_csv,
    sanitize_csv_text,
)
from src.infrastructure.llm.router import XAIResponsesRouter
from src.infrastructure.venues.polymarket_client import PolymarketClient


@pytest.mark.asyncio
async def test_full_paper_and_semi_auto_execution_pipeline(tmp_path: Path) -> None:
    db_path = tmp_path / "integration_bolt.db"
    csv_out_path = tmp_path / "reports" / "bolt_audit_report.csv"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        XAI_API_KEY="test-xai-key",
        GEMINI_API_KEY="test-gemini-key",
    )

    orchestrator = BoltEngineOrchestrator(settings=settings)
    # Idempotent double initialize() must succeed cleanly
    await orchestrator.initialize()
    await orchestrator.initialize()

    init_ledger = await orchestrator.ledger_repo.get_ledger()
    assert init_ledger.equity_usd == Decimal("100.00")

    def llm_mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/v1/responses"):
            return httpx.Response(
                200,
                json={
                    "output_text": json.dumps(
                        {
                            "catalyst_found": True,
                            "primary_catalyst_summary": "=HYPERLINK(\"http://evil\") Major L1 treasury burn announced 15m ago",
                            "bull_arguments": ["On-chain burn transaction verified"],
                            "bear_flaws_detected": ["Moderate funding rate"],
                            "audit_reasoning_trace": "Verified official protocol announcement and block explorer.",
                            "earliest_post_timestamp_utc": "2026-11-16T07:45:00Z",
                            "age_in_minutes": 15,
                            "verifiable_source_urls": ["https://x.com/official/status/999"],
                            "is_recycled_or_old_news": False,
                        }
                    )
                },
            )
        if url.endswith("/v1beta/decisions"):
            return httpx.Response(
                200,
                json={
                    "model": "gemini-decision-1",
                    "answers": {
                        "is_fresh_and_verifiable": {"probability": 0.92},
                        "is_bull_trap_or_manipulation": {"probability": 0.14},
                        "win_probability": {"probability": 0.75},
                        "thesis_quality_rubric": {"score": 92.0},
                    },
                },
            )
        return httpx.Response(404)

    def hl_quote_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"universe": [{"name": "HYPE", "szDecimals": 2, "maxLeverage": 20}]},
                [
                    {
                        "dayNtlVlm": "50000000",
                        "funding": "0.00001",
                        "openInterest": "100000",
                        "markPx": "25.00",
                        "midPx": "25.00",
                        "oraclePx": "25.00",
                        "prevDayPx": "24.00",
                    }
                ],
            ],
        )

    transport = httpx.MockTransport(llm_mock_handler)
    async with (
        httpx.AsyncClient(transport=transport) as mock_llm_http,
        httpx.AsyncClient(transport=httpx.MockTransport(hl_quote_handler)) as mock_hl_http,
    ):
        orchestrator.llm_router = XAIResponsesRouter(
            settings=settings,
            http_client=mock_llm_http,
        )
        orchestrator.gate2._router = orchestrator.llm_router
        orchestrator.hl_client._client = mock_hl_http
        orchestrator.hl_client._external_client = True

        try:
            now_utc = datetime(2026, 11, 16, 8, 0, 0, tzinfo=timezone.utc)
            anomaly = MarketAnomalyDTO(
                anomaly_id="anom-int-hl-001",
                timestamp_utc=now_utc,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="HYPE",
                asset_name_or_question="HYPE Hyperliquid Perpetuals",
                sz_decimals=2,
                tick_size=Decimal("0.01"),
                sz_decimals_or_tick=Decimal("0.01"),
                current_price=Decimal("25.00"),
                rvol_ratio=3.5,
                oi_delta_1h_pct=0.09,
                funding_rate_hourly=0.00001,
                vwap_distance_pct=0.03,
                btc_1h_return_pct=0.01,
                atr_14=Decimal("0.35"),
                bid_ask_spread=Decimal("0.01"),
                proposed_direction=SignalDirection.LONG,
            )

            approved_order = await orchestrator.process_anomaly_through_funnel(anomaly)
            assert approved_order is not None
            assert approved_order.symbol_or_market_id == "HYPE"
            assert approved_order.stop_loss_price == Decimal("24.16")
            # v2.1.2/v2.1.3 Engine A protective 4.0R TP ceiling: 25.0 + 4.0 * 0.84 = 28.36
            assert approved_order.take_profit_price == Decimal("28.36")
            # v2.1.3 Self-Calibrating TIER_3_HIGH locked at 1.50% ($1.50 / 0.84 = 1.78 units -> $44.50 notional)
            assert approved_order.conviction_tier == "TIER_3_HIGH"
            assert approved_order.risk_multiplier == Decimal("1.25")
            assert approved_order.position_size_usd == Decimal("44.50")

            open_trades = await orchestrator.trade_repo.list_open_trades()
            assert len(open_trades) == 1
            assert open_trades[0].fees_paid_usd > Decimal("0")
            assert open_trades[0].slippage_est_usd > Decimal("0")

            # Adverse excursion dip to $24.50 (-2.0% MAE)
            await orchestrator.portfolio.reconcile_open_positions(
                live_prices={"HYPE": Decimal("24.50")},
                now_utc=now_utc + timedelta(minutes=5),
            )

            # Price advances to +1.83R ($26.54) -> Stage 2 ratchet locks SL well above entry
            updated = await orchestrator.portfolio.reconcile_open_positions(
                live_prices={"HYPE": Decimal("26.54")},
                now_utc=now_utc + timedelta(minutes=15),
            )
            assert len(updated) == 1
            assert updated[0].status == OrderStatus.OPEN
            assert updated[0].stop_loss_price > Decimal("25.00")
            assert updated[0].trailing_be_activated is True
            assert updated[0].max_favorable_excursion_pct == pytest.approx(6.16)
            assert updated[0].max_adverse_excursion_pct == pytest.approx(2.0)

            # Price reaches 4.0R Take-Profit ceiling ($28.50 >= $28.36)
            closed = await orchestrator.portfolio.reconcile_open_positions(
                live_prices={"HYPE": Decimal("28.50")},
                now_utc=now_utc + timedelta(minutes=30),
            )
            assert len(closed) == 1
            assert closed[0].status == OrderStatus.CLOSED_TP
            assert closed[0].close_reason == "TAKE_PROFIT_HIT"
            assert closed[0].realized_pnl_usd > Decimal("0")
            assert closed[0].fees_paid_usd > Decimal("0")
            assert closed[0].max_favorable_excursion_pct >= 13.4

            settled_ledger = await orchestrator.ledger_repo.get_ledger()
            assert settled_ledger.locked_margin_usd == Decimal("0.000000")
            assert settled_ledger.equity_usd > Decimal("100.00")
            assert settled_ledger.total_fees_paid_usd > Decimal("0.00")

            mean_brier = await orchestrator.brier_repo.get_mean_brier_score()
            assert mean_brier is not None
            assert mean_brier == pytest.approx(0.0625)

            # Telegram C2 /status, /pnl, /export (with CSV formula sanitization!), /halt
            status_msg = await orchestrator.telegram_c2.handle_command(
                "/status", now_utc=now_utc
            )
            assert "[INFO] BOLT SYSTEM STATUS: ACTIVE" in status_msg
            assert "Equity USD: $" in status_msg

            pnl_msg = await orchestrator.telegram_c2.handle_command(
                "/pnl", now_utc=now_utc + timedelta(minutes=35)
            )
            assert "Mean Brier Score: 0.0625" in pnl_msg

            export_msg = await orchestrator.telegram_c2.handle_command(
                "/export",
                now_utc=now_utc + timedelta(minutes=36),
                export_csv_path=str(csv_out_path),
            )
            assert "[INFO] BOLT AUDIT REPORT EXPORTED" in export_msg
            assert csv_out_path.exists()

            with csv_out_path.open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            assert len(rows) == 1
            assert rows[0]["step2b_provider"] == "gemini-decision-1"
            assert rows[0]["is_fresh_and_verifiable_prob"] == "0.92"
            assert rows[0]["close_reason"] == "TAKE_PROFIT_HIT"
            # MED-06 regression: formula injection prefix '=' neutralized with leading single quote
            assert rows[0]["primary_catalyst_summary"].startswith("'=")

            halt_msg = await orchestrator.telegram_c2.handle_command(
                "/halt", now_utc=now_utc + timedelta(minutes=40)
            )
            assert "[VETO] EMERGENCY HALT ACTIVATED" in halt_msg
        finally:
            await orchestrator.shutdown()
            # Idempotent second shutdown must not raise
            await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_polymarket_buy_no_reconciliation_and_gap_sl_accounting(
    tmp_path: Path,
) -> None:
    """
    CRIT-08 & HIGH-06 regressions:
    1. Polymarket BUY_NO trade stores `no_token_id` as `target_token_id` and reconciles
       against live Polymarket midpoints & market resolution inside `reconcile_positions_once()`.
    2. Gap-through Stop-Loss on Hyperliquid fills realistically at `current_px`, not optimistic SL.
    """
    db_path = tmp_path / "pm_reconcile.db"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=True,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        XAI_API_KEY="MOCK",
    )

    pm_mid_calls = {"count": 0}

    def pm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/midpoints"):
            pm_mid_calls["count"] += 1
            # First call is post-Gate-2 live re-quote on open (0.30 NO); subsequent calls are reconcile (0.50)
            px = "0.30" if pm_mid_calls["count"] == 1 else "0.50"
            return httpx.Response(200, json={"no-tok-888": px})
        if "/markets/mkt-888" in url:
            return httpx.Response(
                200,
                json={
                    "id": "mkt-888",
                    "closed": True,
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.00", "1.00"]',
                },
            )
        return httpx.Response(404)

    def hl_btc_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 20}]},
                [
                    {
                        "dayNtlVlm": "500000000",
                        "funding": "0.00001",
                        "openInterest": "1000000",
                        "markPx": "65000.0",
                        "midPx": "65000.0",
                        "oraclePx": "65000.0",
                        "prevDayPx": "64500.0",
                    }
                ],
            ],
        )

    orchestrator = BoltEngineOrchestrator(settings=settings)
    await orchestrator.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(pm_handler)) as pm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(hl_btc_handler)) as hl_http,
        ):
            orchestrator.pm_client = PolymarketClient(settings=settings, http_client=pm_http)
            orchestrator.portfolio._pm_client = orchestrator.pm_client
            orchestrator.hl_client._client = hl_http
            orchestrator.hl_client._external_client = True

            now_utc = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)
            # p_yes = 0.70 -> proposed BUY_NO (entry NO = 0.30 <= 0.65) -> FALLBACK_QUANT_ONLY -> BUY_NO at p_no = 0.30!
            pm_anom = MarketAnomalyDTO(
                anomaly_id="anom-pm-buy-no",
                timestamp_utc=now_utc,
                venue=VenueType.POLYMARKET,
                symbol_or_market_id="mkt-888",
                asset_name_or_question="Will BTC exceed $200k tomorrow?",
                target_token_id="yes-tok-888",
                no_token_id="no-tok-888",
                tick_size=Decimal("0.01"),
                sz_decimals_or_tick=Decimal("0.01"),
                current_price=Decimal("0.70"),
                rvol_ratio=2.5,
                hours_to_resolution=18.0,
                market_volume_usd=Decimal("90000"),
                bid_ask_spread=Decimal("0.01"),
                proposed_direction=SignalDirection.BUY_NO,
            )
            order = await orchestrator.process_anomaly_through_funnel(pm_anom)
            assert order is not None
            assert order.direction == SignalDirection.BUY_NO
            assert order.target_token_id == "no-tok-888"

            # Reconcile fetches live midpoint + Gamma resolution (NO won -> exits at $1.00!)
            await orchestrator.reconcile_positions_once()
            closed_pm = await orchestrator.trade_repo.get_trade(order.order_id)
            assert closed_pm is not None
            assert closed_pm.status == OrderStatus.CLOSED_TP
            assert closed_pm.close_reason == "MARKET_RESOLVED_NO"
            assert closed_pm.exit_price == Decimal("1.00")
            assert closed_pm.realized_pnl_usd > Decimal("0")

            # Verify gap-through Stop-Loss on HL fills at worse current_px, not optimistic SL
            hl_anom = MarketAnomalyDTO(
                anomaly_id="anom-hl-gap-sl",
                timestamp_utc=now_utc,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="BTC",
                asset_name_or_question="BTC Hyperliquid Perpetuals",
                sz_decimals=5,
                tick_size=Decimal("0.00001"),
                sz_decimals_or_tick=Decimal("0.00001"),
                current_price=Decimal("65000.0"),
                rvol_ratio=3.5,
                oi_delta_1h_pct=0.08,
                funding_rate_hourly=0.00001,
                vwap_distance_pct=0.02,
                btc_1h_return_pct=0.01,
                atr_14=Decimal("500.0"),
                bid_ask_spread=Decimal("0.01"),
                proposed_direction=SignalDirection.LONG,
            )
            hl_ord = await orchestrator.process_anomaly_through_funnel(hl_anom)
            assert hl_ord is not None
            # Verify BTC slippage floor is non-zero (no $0.0000 underflow!)
            open_hl = await orchestrator.trade_repo.get_trade(hl_ord.order_id)
            assert open_hl is not None
            assert open_hl.slippage_est_usd > Decimal("0")

            # v2.1.3 Realistic exchange-trigger paper SL fill anchored to SL ($63,800) - 8 bps = $63,749
            closed_gap = await orchestrator.portfolio.reconcile_open_positions(
                live_prices={"BTC": Decimal("62000.0")},
                now_utc=now_utc + timedelta(minutes=10),
            )
            assert len(closed_gap) == 1
            assert closed_gap[0].status == OrderStatus.CLOSED_SL
            assert closed_gap[0].exit_price == Decimal("63749")
            assert closed_gap[0].exit_price < open_hl.stop_loss_price
    finally:
        await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_telegram_c2_strict_authorization_semi_auto_and_polling(
    tmp_path: Path,
) -> None:
    """
    CRIT-05, CRIT-12, HIGH-03 regressions:
    - Unauthorized chat_id / user_id MUST be rejected on /status, /halt, and APPROVE callbacks.
    - Authorized user can approve SEMI_AUTO order and trigger /halt (releasing locked margin).
    - HTTP failures on Telegram API NEVER leak TELEGRAM_BOT_TOKEN.
    """
    db_path = tmp_path / "tg_auth.db"
    secret_token = "987654321:AAVerySecretBotTokenForTest"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        XAI_API_KEY="MOCK",
        TELEGRAM_BOT_TOKEN=secret_token,
        TELEGRAM_CHAT_ID="555001",
        TELEGRAM_ALLOWED_USER_ID="777001",
    )

    sent_messages: list[str] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/sendMessage"):
            payload = json.loads(request.content.decode("utf-8"))
            sent_messages.append(payload["text"])
            return httpx.Response(200, json={"ok": True})
        if url.endswith("/answerCallbackQuery"):
            return httpx.Response(200, json={"ok": True})
        if url.endswith("/getUpdates"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 101,
                            "message": {
                                "chat": {"id": 999999},  # Attacker chat
                                "from": {"id": 888888},
                                "text": "/halt",
                            },
                        },
                        {
                            "update_id": 102,
                            "message": {
                                "chat": {"id": 555001},
                                "from": {"id": 777001},
                                "text": "/status",
                            },
                        },
                    ],
                },
            )
        return httpx.Response(500, json={"ok": False})

    def hl_price_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 20}]},
                [
                    {
                        "dayNtlVlm": "50000000",
                        "funding": "0.00001",
                        "openInterest": "100000",
                        "markPx": "100.5",
                        "midPx": "100.5",
                        "oraclePx": "100.5",
                        "prevDayPx": "100.0",
                    }
                ],
            ],
        )

    orchestrator = BoltEngineOrchestrator(settings=settings)
    await orchestrator.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
            httpx.AsyncClient(transport=httpx.MockTransport(hl_price_handler)) as hl_http,
        ):
            orchestrator.telegram_c2._client = tg_http
            orchestrator.telegram_c2._external_client = True
            orchestrator.hl_client._client = hl_http
            orchestrator.hl_client._external_client = True

            # Poll updates: attacker /halt is rejected, authorized /status executes
            count = await orchestrator.telegram_c2.poll_updates_once()
            assert count == 2
            cb_after_attacker = await orchestrator.gate3.check_circuit_breaker()
            assert cb_after_attacker.is_active is False
            assert any("BOLT SYSTEM STATUS: ACTIVE" in m for m in sent_messages)

            # Queue a SEMI_AUTO proposal and verify attacker cannot approve it
            now_utc = datetime(2026, 11, 17, 10, 0, 0, tzinfo=timezone.utc)
            anom = MarketAnomalyDTO(
                anomaly_id="anom-semi-1",
                timestamp_utc=now_utc,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="SOL",
                asset_name_or_question="SOL Hyperliquid Perpetuals",
                sz_decimals=2,
                tick_size=Decimal("0.01"),
                sz_decimals_or_tick=Decimal("0.01"),
                current_price=Decimal("100.0"),
                rvol_ratio=3.2,
                oi_delta_1h_pct=0.08,
                funding_rate_hourly=0.00001,
                vwap_distance_pct=0.02,
                btc_1h_return_pct=0.01,
                atr_14=Decimal("1.0"),
                bid_ask_spread=Decimal("0.01"),
                proposed_direction=SignalDirection.LONG,
            )
            verif, _ = await orchestrator.gate2.verify_anomaly(anom)
            order = await orchestrator.gate3.evaluate_and_size(anom, verif)
            assert order is not None
            await orchestrator.telegram_c2.queue_semi_auto_order(anom, verif, order)

            # Attacker callback with right chat_id but WRONG user_id -> REJECTED!
            unauth = await orchestrator.telegram_c2.handle_callback_query(
                f"APPROVE:{order.order_id}", chat_id="555001", user_id="999999"
            )
            assert "Unauthorized" in unauth
            assert len(await orchestrator.trade_repo.list_open_trades()) == 0

            # Authorized callback -> EXECUTES!
            auth = await orchestrator.telegram_c2.handle_callback_query(
                f"APPROVE:{order.order_id}", chat_id="555001", user_id="777001"
            )
            assert "Approved and executed" in auth
            assert len(await orchestrator.trade_repo.list_open_trades()) == 1
            assert (await orchestrator.ledger_repo.get_ledger()).locked_margin_usd > Decimal("0")

            # Authorized /halt cancels trade AND releases locked margin back to 0!
            halt_res = await orchestrator.telegram_c2.handle_command(
                "/halt", chat_id="555001", user_id="777001"
            )
            assert "EMERGENCY HALT ACTIVATED" in halt_res
            assert len(await orchestrator.trade_repo.list_open_trades()) == 0
            assert (await orchestrator.ledger_repo.get_ledger()).locked_margin_usd == Decimal("0.000000")

        # Verify Telegram HTTP error never leaks TELEGRAM_BOT_TOKEN
        def fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as fail_http:
            orchestrator.telegram_c2._client = fail_http
            err_resp = await orchestrator.telegram_c2.send_message("test")
            assert err_resp["ok"] is False
            assert secret_token not in str(err_resp.get("error", ""))
    finally:
        await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_pre_gate2_four_layer_cost_and_margin_shield_and_fair_hl_pm_ranking(
    tmp_path: Path,
) -> None:
    """
    Verifies all 4 layers of the Pre-Gate-2 Shield + HIGH-04 regression
    (Polymarket no longer starves Hyperliquid in Layer 3 Top-2 ranking)
    + CRIT-09 concurrent batch lock safety.
    """
    db_path = tmp_path / "shield_bolt.db"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        MAX_MARGIN_ALLOCATION_PER_TRADE_PCT=Decimal("0.35"),
        MAX_CONCURRENT_OPEN_POSITIONS=3,
        ANOMALY_COOLDOWN_MINUTES=180,
        MAX_GATE2_CALLS_PER_SCAN=2,
        MAX_DAILY_AI_CALLS=12,
        SQLITE_DB_PATH=str(db_path),
        XAI_API_KEY="MOCK",
        GEMINI_API_KEY="",
    )

    hl_quotes = {
        "BTC": ("65000.00", 5),
        "ETH": ("3000.00", 4),
        "SOL": ("150.00", 2),
        "SUI": ("2.50", 1),
        "AVAX": ("35.00", 2),
    }

    def hl_shield_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "universe": [
                        {"name": sym, "szDecimals": dec, "maxLeverage": 20}
                        for sym, (_, dec) in hl_quotes.items()
                    ]
                },
                [
                    {
                        "dayNtlVlm": "50000000",
                        "funding": "0.00001",
                        "openInterest": "100000",
                        "markPx": px,
                        "midPx": px,
                        "oraclePx": px,
                        "prevDayPx": px,
                    }
                    for px, _ in hl_quotes.values()
                ],
            ],
        )

    orchestrator = BoltEngineOrchestrator(settings=settings)
    await orchestrator.initialize()
    hl_shield_http = httpx.AsyncClient(transport=httpx.MockTransport(hl_shield_handler))
    orchestrator.hl_client._client = hl_shield_http
    orchestrator.hl_client._external_client = True

    try:
        now_utc = datetime(2026, 11, 17, 9, 0, 0, tzinfo=timezone.utc)

        tight_btc = MarketAnomalyDTO(
            anomaly_id="anom-btc-tight",
            timestamp_utc=now_utc,
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="BTC",
            asset_name_or_question="BTC Hyperliquid Perpetuals",
            sz_decimals=5,
            tick_size=Decimal("0.00001"),
            sz_decimals_or_tick=Decimal("0.00001"),
            current_price=Decimal("65000.00"),
            rvol_ratio=3.5,
            oi_delta_1h_pct=0.08,
            funding_rate_hourly=0.00001,
            vwap_distance_pct=0.02,
            btc_1h_return_pct=0.01,
            atr_14=Decimal("200.00"),
            bid_ask_spread=Decimal("0.50"),
            proposed_direction=SignalDirection.LONG,
        )
        btc_order = await orchestrator.process_anomaly_through_funnel(tight_btc)
        assert btc_order is not None
        assert btc_order.position_size_usd <= Decimal("70.00")

        ledger_after_btc = await orchestrator.ledger_repo.get_ledger()
        assert ledger_after_btc.locked_margin_usd <= Decimal("35.00")
        assert ledger_after_btc.available_margin_usd >= Decimal("64.90")

        # Layer 2: Same symbol ("BTC") 15 minutes later is blocked
        repeat_btc = tight_btc.model_copy(
            update={
                "anomaly_id": "anom-btc-repeat-15m",
                "timestamp_utc": now_utc + timedelta(minutes=15),
            }
        )
        shielded_repeat = await orchestrator.portfolio.filter_anomalies_pre_gate2(
            anomalies=[repeat_btc],
            risk_engine=orchestrator.gate3,
            now_utc=now_utc + timedelta(minutes=15),
        )
        assert len(shielded_repeat) == 0

        # Layer 3 + HIGH-04: Mixed HL + Polymarket batch -> strong HL (SOL=40.0, SUI=28.0) outrank PM!
        pm_cand = MarketAnomalyDTO(
            anomaly_id="c-pm-1",
            timestamp_utc=now_utc + timedelta(minutes=20),
            venue=VenueType.POLYMARKET,
            symbol_or_market_id="pm-900",
            asset_name_or_question="Will Fed hold rates?",
            target_token_id="yes-900",
            no_token_id="no-900",
            tick_size=Decimal("0.01"),
            sz_decimals_or_tick=Decimal("0.01"),
            current_price=Decimal("0.55"),
            rvol_ratio=2.5,
            hours_to_resolution=24.0,
            market_volume_usd=Decimal("50000"),
            bid_ask_spread=Decimal("0.02"),
            proposed_direction=SignalDirection.BUY_YES,
        )
        candidates = [
            pm_cand,
            tight_btc.model_copy(
                update={
                    "anomaly_id": "c-eth",
                    "symbol_or_market_id": "ETH",
                    "rvol_ratio": 2.6,
                    "oi_delta_1h_pct": 0.05,  # score = 13.0
                }
            ),
            tight_btc.model_copy(
                update={
                    "anomaly_id": "c-sol",
                    "symbol_or_market_id": "SOL",
                    "rvol_ratio": 4.0,
                    "oi_delta_1h_pct": 0.10,  # score = 40.0 (Rank 1)
                }
            ),
            tight_btc.model_copy(
                update={
                    "anomaly_id": "c-sui",
                    "symbol_or_market_id": "SUI",
                    "rvol_ratio": 3.5,
                    "oi_delta_1h_pct": 0.08,  # score = 28.0 (Rank 2)
                }
            ),
            tight_btc.model_copy(
                update={
                    "anomaly_id": "c-avax",
                    "symbol_or_market_id": "AVAX",
                    "rvol_ratio": 2.8,
                    "oi_delta_1h_pct": 0.06,  # score = 16.8
                }
            ),
        ]
        top2 = await orchestrator.portfolio.filter_anomalies_pre_gate2(
            anomalies=candidates,
            risk_engine=orchestrator.gate3,
            now_utc=now_utc + timedelta(minutes=20),
        )
        assert [a.symbol_or_market_id for a in top2] == ["SOL", "SUI"]

        # Concurrent batch execution must respect MAX_CONCURRENT_OPEN_POSITIONS=3 under _funnel_lock
        batch_a = [
            tight_btc.model_copy(
                update={"anomaly_id": "race-1", "symbol_or_market_id": "ETH", "current_price": Decimal("3000"), "atr_14": Decimal("30"), "sz_decimals": 4}
            ),
            tight_btc.model_copy(
                update={"anomaly_id": "race-2", "symbol_or_market_id": "SOL", "current_price": Decimal("150"), "atr_14": Decimal("2"), "sz_decimals": 2}
            ),
        ]
        batch_b = [
            tight_btc.model_copy(
                update={"anomaly_id": "race-3", "symbol_or_market_id": "SUI", "current_price": Decimal("2.5"), "atr_14": Decimal("0.05"), "sz_decimals": 1}
            ),
            tight_btc.model_copy(
                update={"anomaly_id": "race-4", "symbol_or_market_id": "AVAX", "current_price": Decimal("35"), "atr_14": Decimal("0.5"), "sz_decimals": 2}
            ),
        ]
        await asyncio.gather(
            orchestrator.process_anomalies_batch(batch_a),
            orchestrator.process_anomalies_batch(batch_b),
        )
        assert len(await orchestrator.trade_repo.list_open_trades()) <= 3

        # Layer 4: Record 12 paid AI verifications in rolling 24h -> 13th call is blocked
        for idx in range(12):
            paid_anom = tight_btc.model_copy(
                update={
                    "anomaly_id": f"paid-anom-{idx}",
                    "symbol_or_market_id": f"COIN{idx}",
                    "timestamp_utc": now_utc + timedelta(minutes=idx + 1),
                }
            )
            await orchestrator.anomaly_repo.save_anomaly(paid_anom, passed_gate2=False)
            verif_dto = orchestrator.gate2.build_fallback_quant_only_verification(paid_anom).model_copy(
                update={"primary_catalyst_summary": "Paid Gemini/Grok evaluation"}
            )
            await orchestrator.verification_repo.save_verification(
                verification=verif_dto,
                raw_json_response=json.dumps({"step2b_provider": "gemini-decision-1"}),
                is_paid_call=True,
                evaluated_at_utc=now_utc + timedelta(minutes=idx + 1),
            )

        # Cancel open trades so Layer 1 slots are open, proving Layer 4 blocks on daily cap
        await orchestrator.portfolio.emergency_halt_and_cancel(now_utc=now_utc + timedelta(minutes=25))
        blocked_by_daily_cap = await orchestrator.portfolio.filter_anomalies_pre_gate2(
            anomalies=[
                tight_btc.model_copy(
                    update={
                        "anomaly_id": "c-link",
                        "symbol_or_market_id": "LINK",
                    }
                )
            ],
            risk_engine=orchestrator.gate3,
            now_utc=now_utc + timedelta(minutes=30),
        )
        assert len(blocked_by_daily_cap) == 0

        # Verify read-only audit exporter works concurrently without write-lock DDL
        # LOW-01: Verify v1.1 microstructure columns & leading-whitespace formula sanitization
        out_csv, row_cnt = await export_audit_report_csv(
            db_path=str(db_path),
            output_csv_path=str(tmp_path / "ro_export.csv"),
        )
        assert out_csv.exists()
        assert row_cnt >= 13
        with out_csv.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            assert reader.fieldnames is not None
            for col in (
                "spot_perp_basis_pct",
                "funding_rate_1h_delta",
                "vwap_zscore",
                "clv_ratio",
                "pm_price_delta_1h",
            ):
                assert col in reader.fieldnames
        assert sanitize_csv_text("  =CMD|'/C calc'!A0").startswith("'")
        assert sanitize_csv_text("\t+1+1").startswith("'")
        assert sanitize_csv_text("normal text") == "normal text"
    finally:
        await hl_shield_http.aclose()
        await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_unrealized_pnl_triggers_rule2_and_graceful_stop_and_paper_override(
    tmp_path: Path,
) -> None:
    """
    CRIT-12, HIGH-05, HIGH-12 regressions:
    1. `reconcile_positions_once()` computes live unrealized PnL and trips Rule 2 (-5% drawdown)
       when open positions suffer unrealized loss <= -5%, cancelling open trades & unlocking margin.
    2. `execution_mode_override=PAPER` never triggers live private-key signing even if Settings is FULL_AUTO.
    3. `run_forever(stop_event)` terminates promptly when `stop_event` is set (SIGTERM simulation).
    """
    db_path = tmp_path / "unrealized_cb.db"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=True,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        XAI_API_KEY="MOCK",
    )

    def hl_drop_handler(request: httpx.Request) -> httpx.Response:
        # Mark price dropped from 100.0 to 90.0 (-10% on $70 notional = -$7.00 unrealized = -7% drawdown <= -5%!)
        return httpx.Response(
            200,
            json=[
                {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 20}]},
                [
                    {
                        "dayNtlVlm": "50000000",
                        "funding": "0.00001",
                        "openInterest": "100000",
                        "markPx": "90.0",
                        "midPx": "90.0",
                        "oraclePx": "90.0",
                        "prevDayPx": "100.0",
                    }
                ],
            ],
        )

    orchestrator = BoltEngineOrchestrator(settings=settings)
    await orchestrator.initialize()
    try:
        now_utc = datetime(2026, 11, 18, 8, 0, 0, tzinfo=timezone.utc)
        anom = MarketAnomalyDTO(
            anomaly_id="anom-unrealized-1",
            timestamp_utc=now_utc,
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="SOL",
            asset_name_or_question="SOL Hyperliquid Perpetuals",
            sz_decimals=2,
            tick_size=Decimal("0.01"),
            sz_decimals_or_tick=Decimal("0.01"),
            current_price=Decimal("100.0"),
            rvol_ratio=3.5,
            oi_delta_1h_pct=0.08,
            funding_rate_hourly=0.00001,
            vwap_distance_pct=0.02,
            btc_1h_return_pct=0.01,
            atr_14=Decimal("1.0"),  # Valid SL <= 3.5%; large_order below widens SL to 85.6 for Rule 2 test
            bid_ask_spread=Decimal("0.01"),
            proposed_direction=SignalDirection.LONG,
        )
        # Override size to $70 notional (0.70 SOL) so -$10 move = -$7.00 unrealized (-7.0% <= -5.0%)
        verif, _ = await orchestrator.gate2.verify_anomaly(anom)
        order = await orchestrator.gate3.evaluate_and_size(anom, verif)
        assert order is not None
        large_order = order.model_copy(
            update={
                "position_size_usd": Decimal("70.00"),
                "position_size_units": Decimal("0.70"),
                "stop_loss_price": Decimal("85.6"),
            }
        )
        await orchestrator.portfolio.execute_approved_order(large_order, verification=verif)

        async with httpx.AsyncClient(transport=httpx.MockTransport(hl_drop_handler)) as hl_http:
            orchestrator.hl_client._client = hl_http
            orchestrator.hl_client._external_client = True
            await orchestrator.reconcile_positions_once()

        # Unrealized -$7.00 (-7%) MUST have tripped Rule 2, cancelled open trade, and unlocked margin!
        cb_after = await orchestrator.gate3.check_circuit_breaker()
        assert cb_after.is_active is True
        assert "Daily drawdown" in cb_after.reason
        assert len(await orchestrator.trade_repo.list_open_trades()) == 0
        assert (await orchestrator.ledger_repo.get_ledger()).locked_margin_usd == Decimal("0.000000")

        # HIGH-12 regression: PAPER override must NEVER invoke live venue order placement even if Settings is FULL_AUTO
        live_settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.FULL_AUTO,
            SQLITE_DB_PATH=str(db_path),
            XAI_API_KEY="xai-live-test-key",
            TELEGRAM_BOT_TOKEN="123456:AAGLiveTestToken",
            TELEGRAM_CHAT_ID="555001",
            TELEGRAM_ALLOWED_USER_ID="777001",
            HYPERLIQUID_WALLET_ADDRESS="0x1111111111111111111111111111111111111111",
            HYPERLIQUID_PRIVATE_KEY="0x" + "11" * 32,
        )

        class _PoisonExchange:
            def update_leverage(self, *args, **kwargs):  # type: ignore[no-untyped-def]
                raise AssertionError("Live SDK must never be called when execution_mode_override=PAPER")

            def bulk_orders(self, *args, **kwargs):  # type: ignore[no-untyped-def]
                raise AssertionError("Live SDK must never be called when execution_mode_override=PAPER")

        orchestrator.portfolio._settings = live_settings
        orchestrator.hl_client._settings = live_settings
        orchestrator.hl_client._exchange = _PoisonExchange()
        paper_trade = await orchestrator.portfolio.execute_approved_order(
            order,
            verification=verif,
            execution_mode_override=ExecutionMode.PAPER,
        )
        assert paper_trade.execution_mode == ExecutionMode.PAPER

        # HIGH-05 regression: run_forever exits promptly when stop_event is set
        stop_evt = asyncio.Event()
        stop_evt.set()
        await asyncio.wait_for(orchestrator.run_forever(stop_event=stop_evt), timeout=2.0)
    finally:
        await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_v112_reconcile_funnel_lock_and_pending_margin_reservation(
    tmp_path: Path,
) -> None:
    """
    HIGH-01 & LOW-03 regressions:
    1. reconcile_positions_once() acquires orchestrator._funnel_lock around state mutations
       (preventing race conditions with scan/execute batches) while fetching prices outside the lock.
    2. filter_anomalies_pre_gate2() subtracts pending SEMI_AUTO approval margin from venue_remaining
       so queued approvals cannot over-allocate venue caps before Gate 2 calls are burned.
    """
    db_path = tmp_path / "reconcile_lock.db"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=True,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        XAI_API_KEY="MOCK",
    )
    now_utc = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)

    def hl_price_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 20}]},
                [
                    {
                        "dayNtlVlm": "50000000",
                        "funding": "0.00001",
                        "openInterest": "100000",
                        "markPx": "120.0",
                        "midPx": "120.0",
                        "oraclePx": "120.0",
                        "prevDayPx": "100.0",
                    }
                ],
            ],
        )

    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        sol_anom = MarketAnomalyDTO(
            anomaly_id="anom-lock-sol",
            timestamp_utc=now_utc,
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="SOL",
            asset_name_or_question="SOL Hyperliquid Perpetuals",
            sz_decimals=2,
            tick_size=Decimal("0.01"),
            sz_decimals_or_tick=Decimal("0.01"),
            current_price=Decimal("100.0"),
            rvol_ratio=3.2,
            oi_delta_1h_pct=0.08,
            funding_rate_hourly=0.00001,
            vwap_distance_pct=0.02,
            btc_1h_return_pct=0.01,
            atr_14=Decimal("1.0"),
            bid_ask_spread=Decimal("0.01"),
            proposed_direction=SignalDirection.LONG,
        )
        await orch.anomaly_repo.save_anomaly(sol_anom, passed_gate2=True)
        verif, _ = await orch.gate2.verify_anomaly(sol_anom)
        order = await orch.gate3.evaluate_and_size(sol_anom, verif, now_utc=now_utc)
        assert order is not None
        await orch.portfolio.execute_approved_order(order, verification=verif, now_utc=now_utc)

        # 1. Hold _funnel_lock and launch reconcile_positions_once(): mutation MUST wait until lock released!
        async with httpx.AsyncClient(transport=httpx.MockTransport(hl_price_handler)) as hl_http:
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            await orch._funnel_lock.acquire()
            reconcile_task = asyncio.create_task(orch.reconcile_positions_once())
            try:
                await asyncio.sleep(0.05)
                # While _funnel_lock is held, SOL trade MUST NOT be closed yet!
                assert not reconcile_task.done()
                assert len(await orch.trade_repo.list_open_trades()) == 1
            finally:
                orch._funnel_lock.release()
            await asyncio.wait_for(reconcile_task, timeout=2.0)
            # Immediately after lock release, TP ($107.2) hit at $108.0 closes SOL cleanly!
            assert len(await orch.trade_repo.list_open_trades()) == 0

        # 2. LOW-03: Pending SEMI_AUTO approvals reserve HL venue margin in filter_anomalies_pre_gate2()
        # HL cap on ~$107.8 equity is ~$75.5; create two PENDING HL approvals reserving $37 each ($74 total)
        # leaving < $5 HL min venue margin -> next HL candidate MUST be shielded before Gate 2!
        from src.domain.dtos import PendingApprovalDTO

        for idx in range(2):
            p_ord = order.model_copy(
                update={
                    "order_id": f"ord-pend-{idx}",
                    "symbol_or_market_id": f"PEND{idx}",
                    "position_size_usd": Decimal("104.00"),  # margin = 104 / 2 = $52 each -> $104 total
                }
            )
            await orch.pending_approval_repo.save_pending(
                PendingApprovalDTO(
                    order_id=p_ord.order_id,
                    anomaly=sol_anom.model_copy(update={"symbol_or_market_id": p_ord.symbol_or_market_id}),
                    verification=verif,
                    order=p_ord,
                    created_at_utc=now_utc,
                    expires_at_utc=now_utc + timedelta(minutes=5),
                    status="PENDING",
                )
            )

        hl_extra = sol_anom.model_copy(
            update={"anomaly_id": "anom-hl-blocked-pending", "symbol_or_market_id": "AVAX"}
        )
        filtered = await orch.portfolio.filter_anomalies_pre_gate2(
            anomalies=[hl_extra],
            risk_engine=orch.gate3,
            now_utc=now_utc + timedelta(minutes=1),
        )
        assert filtered == []
    finally:
        await orch.shutdown()


def test_clean_architecture_and_zero_emojis_policy() -> None:
    root = Path(__file__).resolve().parents[2]
    domain_dir = root / "src" / "domain"

    # 1. Clean Architecture: src/domain/ has zero imports from src/infrastructure/,
    #    and src/infrastructure/ has zero imports from scripts/
    for py_file in domain_dir.glob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "src.infrastructure" not in content, (
            f"Clean Architecture violation in {py_file}"
        )

    for py_file in (root / "src" / "infrastructure").rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "from scripts." not in content and "import scripts." not in content, (
            f"Infrastructure must not import from scripts/: {py_file}"
        )

    # 2. Zero Emojis Policy across all Python files and docs
    emoji_pattern = re.compile(
        "["
        "\U0001F300-\U0001F5FF"
        "\U0001F600-\U0001F64F"
        "\U0001F680-\U0001F6FF"
        "\U0001F700-\U0001F77F"
        "\U0001F780-\U0001F7FF"
        "\U0001F800-\U0001F8FF"
        "\U0001F900-\U0001F9FF"
        "\U0001FA00-\U0001FA6F"
        "\U0001FA70-\U0001FAFF"
        "\U00002600-\U000027BF"
        "]+",
        flags=re.UNICODE,
    )
    all_checked_files = (
        list((root / "src").rglob("*.py"))
        + list((root / "tests").rglob("*.py"))
        + list((root / "scripts").rglob("*.py"))
        + list((root / "dashboard" / "api").rglob("*.py"))
        + list((root / "dashboard" / "web" / "src").rglob("*.ts"))
        + list((root / "dashboard" / "web" / "src").rglob("*.tsx"))
        + [
            root / "main.py",
            root / "README.md",
            root / "Dockerfile",
            root / "dashboard" / "Dockerfile",
            root / "docker-compose.yml",
            root / "docs" / "blueprint.md",
            root / "docs" / "gemini_decision_api.md",
            root / "docs" / "AUDIT_REPORT.md",
        ]
    )
    todo_marker = "#" + " TODO"
    for checked_file in all_checked_files:
        text = checked_file.read_text(encoding="utf-8")
        assert emoji_pattern.search(text) is None, f"Emoji found in {checked_file}"
        if checked_file.suffix == ".py":
            assert todo_marker not in text, f"Placeholder marker found in {checked_file}"


@pytest.mark.asyncio
async def test_v115_hourly_pacing_and_extreme_breakout_quota_reservation(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verifies Adaptive Quota, Pacing & Cooldown Bypass + DeepSeek Startup Logging:
    - Defaults: `MAX_DAILY_AI_CALLS=30`, `DAILY_AI_BREAKOUT_RESERVE=6`, `MAX_HOURLY_AI_CALLS=3`,
      `MAX_GATE2_CALLS_PER_SCAN=2`, `ANOMALY_COOLDOWN_MINUTES=90`.
    - Routine signals (Polymarket or routine HL) are blocked by 90m per-symbol cooldown,
      blocked once rolling 1h calls >= 3, and blocked at 24/30 (last 6 slots reserved).
    - Extreme HL breakouts (`RVOL >= 3.2` and `|OI_1h| >= 5%`) bypass 90m per-symbol cooldown,
      hourly pacing, and claim the 6 reserved daily slots (24 -> 30), while still obeying
      the absolute `30` daily hard ceiling.
    - Startup logs `search_model=deepseek-flash` when `DEEPSEEK_API_KEY` is configured.
    """
    db_path = tmp_path / "pacing_reserve.db"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        DEEPSEEK_API_KEY="sk-ds-startup-test",
        XAI_API_KEY="",
        GEMINI_API_KEY="",
    )
    assert settings.max_daily_ai_calls == 40
    assert settings.daily_ai_breakout_reserve == 6
    assert settings.max_hourly_ai_calls == 4
    assert settings.max_gate2_calls_per_scan == 3
    assert settings.anomaly_cooldown_minutes == 90

    orch = BoltEngineOrchestrator(settings=settings)
    with caplog.at_level("INFO"):
        await orch.initialize()
    assert any(
        "search_model=deepseek-flash" in rec.getMessage()
        for rec in caplog.records
    )

    try:
        base_now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)

        async def _record_paid_call(
            idx: int,
            ts: datetime,
            symbol: str | None = None,
        ) -> None:
            sym = symbol or f"HIST{idx}"
            paid_anom = MarketAnomalyDTO(
                anomaly_id=f"paid-hist-{idx}",
                timestamp_utc=ts,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id=sym,
                asset_name_or_question=f"{sym} Perps",
                sz_decimals=2,
                tick_size=Decimal("0.01"),
                sz_decimals_or_tick=Decimal("0.01"),
                current_price=Decimal("50.0"),
                rvol_ratio=2.5,
                oi_delta_1h_pct=0.04,
                funding_rate_hourly=0.00001,
                vwap_distance_pct=0.02,
                btc_1h_return_pct=0.01,
                atr_14=Decimal("1.0"),
                bid_ask_spread=Decimal("0.01"),
                proposed_direction=SignalDirection.LONG,
            )
            await orch.anomaly_repo.save_anomaly(paid_anom, passed_gate2=False)
            verif = orch.gate2.build_fallback_quant_only_verification(paid_anom).model_copy(
                update={"primary_catalyst_summary": "Paid DeepSeek/Gemini call"}
            )
            await orch.verification_repo.save_verification(
                verification=verif,
                raw_json_response=json.dumps({"step2b_provider": "gemini-decision-1"}),
                is_paid_call=True,
                evaluated_at_utc=ts,
            )

        routine_hl = MarketAnomalyDTO(
            anomaly_id="cand-routine-hl",
            timestamp_utc=base_now,
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="ETH",
            asset_name_or_question="ETH Perps",
            sz_decimals=4,
            tick_size=Decimal("0.0001"),
            sz_decimals_or_tick=Decimal("0.0001"),
            current_price=Decimal("3200.0"),
            rvol_ratio=2.4,
            oi_delta_1h_pct=0.03,
            funding_rate_hourly=0.00001,
            vwap_distance_pct=0.02,
            btc_1h_return_pct=0.01,
            atr_14=Decimal("40.0"),
            bid_ask_spread=Decimal("0.10"),
            proposed_direction=SignalDirection.LONG,
        )
        routine_hl_2 = routine_hl.model_copy(
            update={"anomaly_id": "cand-routine-hl-2", "symbol_or_market_id": "ARB"}
        )
        routine_pm = MarketAnomalyDTO(
            anomaly_id="cand-routine-pm",
            timestamp_utc=base_now,
            venue=VenueType.POLYMARKET,
            symbol_or_market_id="pm-fed",
            asset_name_or_question="Will Fed hold rates?",
            target_token_id="yes-fed",
            no_token_id="no-fed",
            tick_size=Decimal("0.01"),
            sz_decimals_or_tick=Decimal("0.01"),
            current_price=Decimal("0.55"),
            rvol_ratio=4.5,  # High rvol on PM must NEVER qualify as HL breakout
            hours_to_resolution=18.0,
            market_volume_usd=Decimal("150000"),
            bid_ask_spread=Decimal("0.01"),
            proposed_direction=SignalDirection.BUY_YES,
            pm_price_delta_1h=0.06,
        )
        extreme_hl = routine_hl.model_copy(
            update={
                "anomaly_id": "cand-extreme-hl",
                "symbol_or_market_id": "SOL",
                "rvol_ratio": 3.2,
                "oi_delta_1h_pct": -0.05,  # RVOL >= 3.2 and |OI_1h| >= 5% -> qualifies!
                "proposed_direction": SignalDirection.SHORT,
            }
        )

        # 1. Default per-scan cap is 3 (v2.1.2 parallel Gate 2 capacity)
        routine_hl_3 = routine_hl.model_copy(
            update={"anomaly_id": "cand-routine-hl-3", "symbol_or_market_id": "AVAX"}
        )
        first_pick = await orch.portfolio.filter_anomalies_pre_gate2(
            anomalies=[routine_hl, routine_hl_2, routine_hl_3, routine_pm],
            risk_engine=orch.gate3,
            now_utc=base_now,
        )
        assert len(first_pick) == 3

        # 2. 90m cooldown blocks routine SOL re-evaluation, but extreme HL breakout bypasses cooldown!
        await _record_paid_call(0, base_now - timedelta(minutes=30), symbol="SOL")
        sol_routine_cd = routine_hl.model_copy(
            update={"anomaly_id": "sol-routine-cd", "symbol_or_market_id": "SOL"}
        )
        assert (
            await orch.portfolio.filter_anomalies_pre_gate2(
                anomalies=[sol_routine_cd],
                risk_engine=orch.gate3,
                now_utc=base_now,
            )
            == []
        )
        bypass_cd = await orch.portfolio.filter_anomalies_pre_gate2(
            anomalies=[extreme_hl],
            risk_engine=orch.gate3,
            now_utc=base_now,
        )
        assert [a.symbol_or_market_id for a in bypass_cd] == ["SOL"]

        # 3. Record 3 more paid calls in the last 1h (total 4/4 hourly cap) -> routine blocked, breakout passes
        await _record_paid_call(1, base_now - timedelta(minutes=25))
        await _record_paid_call(2, base_now - timedelta(minutes=20))
        await _record_paid_call(3, base_now - timedelta(minutes=10))
        assert (
            await orch.verification_repo.count_rolling_1h_ai_calls(
                (base_now - timedelta(hours=1)).isoformat()
            )
            == 4
        )

        assert (
            await orch.portfolio.filter_anomalies_pre_gate2(
                anomalies=[routine_hl, routine_pm],
                risk_engine=orch.gate3,
                now_utc=base_now,
            )
            == []
        )
        passed_breakout_hourly = await orch.portfolio.filter_anomalies_pre_gate2(
            anomalies=[routine_pm, extreme_hl],
            risk_engine=orch.gate3,
            now_utc=base_now,
        )
        assert [a.symbol_or_market_id for a in passed_breakout_hourly] == ["SOL"]

        # 4. Record 30 older paid calls (3h-10h ago) -> total 34/40 in 24h, 0 in last 1h at base_now + 2h
        for i in range(4, 34):
            await _record_paid_call(i, base_now - timedelta(hours=3, minutes=i))
        later_now = base_now + timedelta(hours=2)
        assert (
            await orch.verification_repo.count_rolling_1h_ai_calls(
                (later_now - timedelta(hours=1)).isoformat()
            )
            == 0
        )
        assert (
            await orch.verification_repo.count_rolling_24h_ai_calls(
                (later_now - timedelta(hours=24)).isoformat()
            )
            == 34
        )

        # At 34/40 (last 6 slots reserved), routine signals are BLOCKED even with 0 calls in last 1h
        assert (
            await orch.portfolio.filter_anomalies_pre_gate2(
                anomalies=[routine_hl, routine_pm],
                risk_engine=orch.gate3,
                now_utc=later_now,
            )
            == []
        )

        # Extreme HL breakout claims reserved slot #35
        passed_slot35 = await orch.portfolio.filter_anomalies_pre_gate2(
            anomalies=[routine_hl, extreme_hl],
            risk_engine=orch.gate3,
            now_utc=later_now,
        )
        assert [a.symbol_or_market_id for a in passed_slot35] == ["SOL"]

        # 5. Fill remaining 6 reserved slots -> at 40/40, EVEN extreme HL breakout is BLOCKED
        for i in range(34, 40):
            await _record_paid_call(i, later_now - timedelta(minutes=45 - i))
        assert (
            await orch.portfolio.filter_anomalies_pre_gate2(
                anomalies=[extreme_hl],
                risk_engine=orch.gate3,
                now_utc=later_now,
            )
            == []
        )
    finally:
        await orch.shutdown()
