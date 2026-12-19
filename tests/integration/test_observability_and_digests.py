import csv
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List
import httpx
import pytest

from main import (
    ROTATING_LOG_BACKUP_COUNT,
    ROTATING_LOG_MAX_BYTES,
    BoltEngineOrchestrator,
    configure_rotating_file_logging,
)
from src.config.settings import Settings
from src.domain.dtos import (
    MarketAnomalyDTO,
)
from src.domain.enums import ExecutionMode, OrderStatus, SignalDirection, VenueType
from src.infrastructure.db.audit_exporter import export_audit_report_csv
from src.infrastructure.db.sqlite_client import SQLiteClient


def _make_hl_anomaly(
    anomaly_id: str,
    symbol: str = "SOL",
    ts: datetime | None = None,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=ts or datetime(2026, 11, 22, 10, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id=symbol,
        asset_name_or_question=f"{symbol} Hyperliquid Perpetuals",
        sz_decimals=2,
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=Decimal("100.0"),
        rvol_ratio=3.4,
        oi_delta_1h_pct=0.075,
        funding_rate_hourly=0.000012,
        vwap_distance_pct=0.021,
        btc_1h_return_pct=0.008,
        atr_14=Decimal("1.0"),
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=SignalDirection.LONG,
        spot_perp_basis_pct=0.14,
        funding_rate_1h_delta=0.000003,
        vwap_zscore=1.45,
        clv_ratio=0.82,
    )


def _make_pm_anomaly(
    anomaly_id: str,
    market_id: str = "mkt-obs-1",
    ts: datetime | None = None,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=ts or datetime(2026, 11, 22, 10, 5, 0, tzinfo=timezone.utc),
        venue=VenueType.POLYMARKET,
        symbol_or_market_id=market_id,
        asset_name_or_question="Will CPI print below 2.5%?",
        target_token_id=f"yes-{market_id}",
        no_token_id=f"no-{market_id}",
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=Decimal("0.32"),
        rvol_ratio=2.7,
        hours_to_resolution=18.5,
        market_volume_usd=Decimal("125000"),
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=SignalDirection.BUY_YES,
        pm_price_delta_1h=0.042,
    )


def test_rotating_file_logging_creation_and_secret_redaction(tmp_path: Path) -> None:
    """Section 1: RotatingFileHandler creates logs/bolt.log (5MB x 5) and scrubs all secrets."""
    logs_dir = tmp_path / "logs"
    fake_tg_token = "987654321:AAFakeSecretTelegramTokenValueXYZ"
    fake_pk = "0x" + "cd" * 32
    fake_xai = "xai-super-secret-api-key-9999"

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        LOGS_DIR=str(logs_dir),
        TELEGRAM_BOT_TOKEN=fake_tg_token,
        HYPERLIQUID_PRIVATE_KEY=fake_pk,
        XAI_API_KEY=fake_xai,
    )

    handler = configure_rotating_file_logging(settings)
    try:
        assert handler.maxBytes == ROTATING_LOG_MAX_BYTES == 5_242_880
        assert handler.backupCount == ROTATING_LOG_BACKUP_COUNT == 5
        log_path = logs_dir / "bolt.log"
        assert log_path.exists()

        test_logger = logging.getLogger("bolt.test.redaction")
        test_logger.info(
            "Testing secrets: url=https://api.telegram.org/bot%s/sendMessage pk=%s xai=%s",
            fake_tg_token,
            fake_pk,
            fake_xai,
        )
        handler.flush()

        content = log_path.read_text(encoding="utf-8")
        assert "Testing secrets:" in content
        assert fake_tg_token not in content
        assert fake_pk not in content
        assert fake_xai not in content
        assert "bot<REDACTED>" in content
        assert "<REDACTED_KEY>" in content
        assert "<REDACTED>" in content
    finally:
        root_logger = logging.getLogger()
        if handler in root_logger.handlers:
            root_logger.removeHandler(handler)
        handler.close()


@pytest.mark.asyncio
async def test_funnel_metrics_ai_latency_vetoed_csv_export_and_legacy_migration(
    tmp_path: Path,
) -> None:
    """
    Section 1 & 3:
    1. Legacy DB without ai_verifications.ai_latency_ms or risk_state digest columns migrates cleanly.
    2. Gate 2 records real ai_latency_ms on both approved and vetoed anomalies.
    3. funnel_metrics atomically tracks scan/shield/gate2/trade counts by UTC date.
    4. Audit CSV (`INNER JOIN ai_verifications`, `LEFT JOIN trades`) exports BOTH executed trades
       AND Gate 2 vetoed anomalies with ai_latency_ms and honors since_utc/until_utc date filtering.
    """
    db_path = tmp_path / "obs_metrics.db"
    reports_dir = tmp_path / "reports"
    logs_dir = tmp_path / "logs"

    # Pre-seed a legacy v1.1.2 DB without ai_latency_ms or risk_state digest columns
    raw = sqlite3.connect(str(db_path))
    try:
        raw.executescript(
            """
            CREATE TABLE ai_verifications (
                anomaly_id TEXT PRIMARY KEY,
                primary_catalyst_summary TEXT NOT NULL,
                source_timestamps_verified INTEGER NOT NULL,
                bull_thesis_score INTEGER NOT NULL,
                red_team_veto INTEGER NOT NULL,
                red_team_penalty INTEGER NOT NULL,
                estimated_win_probability REAL NOT NULL,
                final_confidence_score INTEGER NOT NULL,
                raw_json_response TEXT NOT NULL,
                is_paid_call INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'COMPLETED',
                evaluated_at_utc TEXT
            );
            CREATE TABLE risk_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                circuit_breaker_until_utc TEXT,
                circuit_breaker_reason TEXT DEFAULT '',
                last_loss_streak_closed_at_utc TEXT,
                daily_equity_anchor_usd TEXT NOT NULL,
                daily_equity_anchor_date_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            );
            """
        )
        raw.commit()
    finally:
        raw.close()

    # Verify idempotent migration adds ai_latency_ms, digest columns, and funnel_metrics
    mig_client = SQLiteClient(str(db_path))
    await mig_client.initialize()
    try:
        conn = await mig_client.get_connection()
        async with conn.execute("PRAGMA table_info(ai_verifications)") as cur:
            assert "ai_latency_ms" in {str(r[1]) for r in await cur.fetchall()}
        async with conn.execute("PRAGMA table_info(risk_state)") as cur:
            rs_cols = {str(r[1]) for r in await cur.fetchall()}
            assert {"last_weekly_digest_utc", "last_monthly_digest_utc"}.issubset(rs_cols)
        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='funnel_metrics'"
        ) as cur:
            assert await cur.fetchone() is not None
    finally:
        await mig_client.close()

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        REPORTS_DIR=str(reports_dir),
        LOGS_DIR=str(logs_dir),
        XAI_API_KEY="test-xai-key",
        GEMINI_API_KEY="test-gemini-key",
    )

    def llm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        if url.endswith("/v1/responses"):
            user_text = body["input"][1]["content"]
            if "VETO" in user_text:
                return httpx.Response(
                    200,
                    json={
                        "output_text": json.dumps(
                            {
                                "catalyst_found": True,
                                "primary_catalyst_summary": "Influencer shill pump with CEX inflow",
                                "bull_arguments": ["Volume spike"],
                                "bear_flaws_detected": ["$150M CEX whale inflow"],
                                "audit_reasoning_trace": "Checked whale tracker",
                                "earliest_post_timestamp_utc": "2026-11-22T09:50:00Z",
                                "age_in_minutes": 10,
                                "verifiable_source_urls": ["https://x.com/whale/1"],
                                "is_recycled_or_old_news": False,
                            }
                        )
                    },
                )
            return httpx.Response(
                200,
                json={
                    "output_text": json.dumps(
                        {
                            "catalyst_found": True,
                            "primary_catalyst_summary": "Mainnet fee burn upgrade live",
                            "bull_arguments": ["Official release"],
                            "bear_flaws_detected": [],
                            "audit_reasoning_trace": "Verified official channel",
                            "earliest_post_timestamp_utc": "2026-11-22T09:50:00Z",
                            "age_in_minutes": 10,
                            "verifiable_source_urls": ["https://x.com/protocol/1"],
                            "is_recycled_or_old_news": False,
                        }
                    )
                },
            )
        if url.endswith("/v1beta/decisions"):
            inp = json.loads(body["input"])
            sym = inp["gate1_metrics_price_masked"]["symbol_or_market_id"]
            if sym == "VETO":
                return httpx.Response(
                    200,
                    json={
                        "answers": {
                            "is_fresh_and_verifiable": {"probability": 0.85},
                            "is_bull_trap_or_manipulation": {"probability": 0.72},
                            "win_probability": {"probability": 0.25},
                            "thesis_quality_rubric": {"score": 40.0},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "is_fresh_and_verifiable": {"probability": 0.92},
                        "is_bull_trap_or_manipulation": {"probability": 0.08},
                        "win_probability": {"probability": 0.74},
                        "thesis_quality_rubric": {"score": 90.0},
                    }
                },
            )
        return httpx.Response(404)

    def hl_sol_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 20}]},
                [
                    {
                        "dayNtlVlm": "50000000",
                        "funding": "0.00001",
                        "openInterest": "100000",
                        "markPx": "100.00",
                        "midPx": "100.00",
                        "oraclePx": "100.00",
                        "prevDayPx": "99.00",
                    }
                ],
            ],
        )

    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)) as llm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(hl_sol_handler)) as hl_http,
        ):
            orch.llm_router._client = llm_http
            orch.llm_router._external_client = True
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True

            day1 = datetime(2026, 11, 21, 12, 0, 0, tzinfo=timezone.utc)
            day2 = datetime(2026, 11, 22, 10, 0, 0, tzinfo=timezone.utc)

            # Save an un-evaluated (shield-blocked) anomaly on day 1 -> must NOT appear in CSV INNER JOIN
            uneval = _make_hl_anomaly("anom-uneval", symbol="SKIP", ts=day1)
            await orch.anomaly_repo.save_anomaly(uneval, passed_gate2=False)

            # Day 1: approved + executed trade
            anom_ok = _make_hl_anomaly("anom-ok-day1", symbol="SOL", ts=day1)
            ord_ok = await orch.process_anomaly_through_funnel(anom_ok)
            assert ord_ok is not None

            # Day 2: Gate 2 vetoed anomaly (no trade row, but MUST appear in CSV!)
            anom_veto = _make_hl_anomaly("anom-veto-day2", symbol="VETO", ts=day2)
            ord_veto = await orch.process_anomaly_through_funnel(anom_veto)
            assert ord_veto is None

            # Record scan counters on both days
            await orch._record_funnel_metrics(
                now_utc=day1, hl_scanned=180, hl_passed_gate1=3, pm_scanned=40, pm_passed_gate1=1
            )
            await orch._record_funnel_metrics(
                now_utc=day2, hl_scanned=179, hl_passed_gate1=2, pre_gate2_shield_blocked=1
            )

            m_day1 = await orch.funnel_metrics_repo.get_metrics_for_date("2026-11-21")
            assert m_day1 is not None
            assert m_day1.hl_scanned == 180
            assert m_day1.hl_passed_gate1 == 3
            assert m_day1.gate2_approved == 1
            assert m_day1.trades_opened == 1

            m_day2 = await orch.funnel_metrics_repo.get_metrics_for_date("2026-11-22")
            assert m_day2 is not None
            assert m_day2.hl_scanned == 179
            assert m_day2.pre_gate2_shield_blocked == 1
            assert m_day2.gate2_vetoed == 1
            assert m_day2.trades_opened == 0

            agg = await orch.funnel_metrics_repo.get_aggregated_metrics(
                "2026-11-21", "2026-11-22"
            )
            assert agg.hl_scanned == 359
            assert agg.gate2_approved == 1
            assert agg.gate2_vetoed == 1
            assert agg.trades_opened == 1

            # Verify ai_latency_ms persisted in SQLite
            verif_ok = await orch.verification_repo.get_verification("anom-ok-day1")
            verif_veto = await orch.verification_repo.get_verification("anom-veto-day2")
            assert verif_ok is not None and verif_ok.ai_latency_ms is not None and verif_ok.ai_latency_ms >= 0
            assert verif_veto is not None and verif_veto.ai_latency_ms is not None and verif_veto.ai_latency_ms >= 0

            # Full CSV export: includes BOTH approved trade AND Gate 2 vetoed row (excludes un-evaluated)
            full_csv, full_cnt = await export_audit_report_csv(
                db_path=str(db_path),
                output_csv_path=str(reports_dir / "full.csv"),
            )
            assert full_cnt == 2
            with full_csv.open("r", encoding="utf-8") as fh:
                full_rows = list(csv.DictReader(fh))
            by_id = {r["anomaly_id"]: r for r in full_rows}
            assert set(by_id.keys()) == {"anom-ok-day1", "anom-veto-day2"}
            assert by_id["anom-ok-day1"]["order_id"] == ord_ok.order_id
            assert by_id["anom-ok-day1"]["ai_latency_ms"] != ""
            assert by_id["anom-veto-day2"]["order_id"] == ""
            assert by_id["anom-veto-day2"]["red_team_veto"] == "1"
            assert by_id["anom-veto-day2"]["ai_latency_ms"] != ""

            # Windowed CSV export (Day 2 only): includes ONLY anom-veto-day2
            day2_csv, day2_cnt = await export_audit_report_csv(
                db_path=str(db_path),
                output_csv_path=str(reports_dir / "day2_only.csv"),
                since_utc=datetime(2026, 11, 22, 0, 0, 0, tzinfo=timezone.utc),
                until_utc=datetime(2026, 11, 22, 23, 59, 59, tzinfo=timezone.utc),
            )
            assert day2_cnt == 1
            with day2_csv.open("r", encoding="utf-8") as fh:
                d2_rows = list(csv.DictReader(fh))
            assert d2_rows[0]["anomaly_id"] == "anom-veto-day2"
    finally:
        await orch.shutdown()


@pytest.mark.asyncio
async def test_telegram_per_trade_notifications_send_document_and_digest_idempotency(
    tmp_path: Path,
) -> None:
    """
    Section 2 & 3:
    1. Trade Open and Trade Close immediately deliver rich structured Telegram summaries (zero emojis).
    2. TelegramBotC2.send_document() uploads multipart/form-data CSV and redacts bot token on error;
       `/export` sends the CSV document directly into Telegram.
    3. Weekly Digest (Sunday >= 23:55 UTC) and Monthly Digest (1st >= 00:05 UTC) export windowed CSVs,
       deliver summary + document attachment, persist timestamps in risk_state across restarts,
       never duplicate within the same slot, and catch up cleanly after a missed restart boundary.
    """
    db_path = tmp_path / "digests.db"
    reports_dir = tmp_path / "reports"
    logs_dir = tmp_path / "logs"
    secret_token = "555666777:AAObsSecretTokenForDigestTest"

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=True,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        REPORTS_DIR=str(reports_dir),
        LOGS_DIR=str(logs_dir),
        XAI_API_KEY="MOCK",
        TELEGRAM_BOT_TOKEN=secret_token,
        TELEGRAM_CHAT_ID="555001",
        TELEGRAM_ALLOWED_USER_ID="777001",
    )

    sent_messages: List[str] = []
    sent_documents: List[Dict[str, Any]] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/sendMessage"):
            payload = json.loads(request.content.decode("utf-8"))
            sent_messages.append(str(payload["text"]))
            return httpx.Response(200, json={"ok": True})
        if url.endswith("/sendDocument"):
            content_type = request.headers.get("content-type", "")
            assert "multipart/form-data" in content_type
            raw_body = request.content.decode("utf-8", errors="replace")
            sent_documents.append(
                {
                    "content_type": content_type,
                    "body": raw_body,
                }
            )
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    def hl_quote_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 20}]},
                [
                    {
                        "dayNtlVlm": "50000000",
                        "funding": "0.00001",
                        "openInterest": "100000",
                        "markPx": "100.00",
                        "midPx": "100.00",
                        "oraclePx": "100.00",
                        "prevDayPx": "99.00",
                    }
                ],
            ],
        )

    def pm_quote_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/midpoints"):
            return httpx.Response(200, json={"yes-mkt-obs-1": "0.32"})
        return httpx.Response(404)

    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
            httpx.AsyncClient(transport=httpx.MockTransport(hl_quote_handler)) as hl_http,
            httpx.AsyncClient(transport=httpx.MockTransport(pm_quote_handler)) as pm_http,
        ):
            orch.telegram_c2._client = tg_http
            orch.telegram_c2._external_client = True
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            orch.pm_client._client = pm_http
            orch.pm_client._external_client = True

            # 1. Open and close a Hyperliquid trade + open a Polymarket trade -> verify rich Telegram messages
            nov_trade_ts = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
            hl_anom = _make_hl_anomaly("anom-tg-hl-1", symbol="SOL", ts=nov_trade_ts)
            hl_ord = await orch.process_anomaly_through_funnel(hl_anom)
            assert hl_ord is not None

            assert len(sent_messages) == 1
            open_hl_msg = sent_messages[-1]
            for expected_field in (
                "[ORDER] TRADE OPENED (PAPER)",
                hl_ord.order_id,
                "HYPERLIQUID",
                "SOL",
                "LONG",
                "RVOL=3.40x",
                "OI_1h=+7.50%",
                "CLV=0.82",
                "VWAP_z=+1.45",
                "Catalyst:",
                "Bull=",
                "Penalty=",
                "Final=",
                "WinProb=",
                "AI_Latency=0ms",
                "Equity=$",
                "AvailMargin=$",
            ):
                assert expected_field in open_hl_msg

            # Open Polymarket trade -> verify PM_1h_Shift formatting
            pm_anom = _make_pm_anomaly("anom-tg-pm-1", market_id="mkt-obs-1", ts=nov_trade_ts)
            pm_ord = await orch.process_anomaly_through_funnel(pm_anom)
            assert pm_ord is not None
            open_pm_msg = sent_messages[-1]
            assert "POLYMARKET" in open_pm_msg
            assert "PM_1h_Shift=+0.0420" in open_pm_msg

            # Close HL trade at 4.0R TP ceiling ($119.2) -> verify rich Trade Close Telegram message
            await orch.portfolio.reconcile_open_positions(
                live_prices={"SOL": Decimal("120.00")},
                now_utc=nov_trade_ts + timedelta(hours=1),
            )
            close_msg = sent_messages[-1]
            for expected_close in (
                "[ORDER] TRADE CLOSED (PAPER)",
                hl_ord.order_id,
                "SOL",
                "CLOSED_TP (TAKE_PROFIT_HIT)",
                "Entry vs Exit:",
                "Net PnL:",
                "Fees:",
                "Slippage:",
                "MFE=",
                "MAE=",
                "Updated Equity:",
                "Rolling Mean Brier:",
            ):
                assert expected_close in close_msg

            # 2. `/export` sends actual .csv document via multipart sendDocument
            export_reply = await orch.telegram_c2.handle_command(
                "/export",
                now_utc=nov_trade_ts + timedelta(hours=2),
                chat_id="555001",
                user_id="777001",
            )
            assert "[INFO] BOLT AUDIT REPORT EXPORTED" in export_reply
            assert len(sent_documents) == 1
            assert "bolt_audit_report.csv" in sent_documents[0]["body"]
            assert "anom-tg-hl-1" in sent_documents[0]["body"]

            # 3. Weekly & Monthly Digest scheduling & idempotency
            # Seed anchor date in mid-Nov so Wednesday does NOT falsely trigger
            rs_init = await orch.risk_state_repo.get_or_init_risk_state(now_utc=nov_trade_ts)
            await orch.risk_state_repo.save_risk_state(
                rs_init.model_copy(
                    update={
                        "daily_equity_anchor_date_utc": "2026-11-20",
                        "last_weekly_digest_utc": None,
                        "last_monthly_digest_utc": None,
                    }
                )
            )

            # Sunday 2026-11-22 23:54 UTC -> 1 minute BEFORE weekly trigger -> must NOT fire
            before_sun = datetime(2026, 11, 22, 23, 54, 0, tzinfo=timezone.utc)
            res_early = await orch.check_and_send_digests_once(now_utc=before_sun)
            assert res_early == {"weekly": False, "monthly": False}

            # Sunday 2026-11-22 23:55 UTC -> Weekly Digest MUST fire and attach bolt_weekly_20261122.csv
            msg_cnt_before = len(sent_messages)
            doc_cnt_before = len(sent_documents)
            sun_trigger = datetime(2026, 11, 22, 23, 55, 0, tzinfo=timezone.utc)
            res_weekly = await orch.check_and_send_digests_once(now_utc=sun_trigger)
            assert res_weekly == {"weekly": True, "monthly": False}
            assert (reports_dir / "bolt_weekly_20261122.csv").exists()
            assert len(sent_messages) == msg_cnt_before + 1
            assert len(sent_documents) == doc_cnt_before + 1
            weekly_msg = sent_messages[-1]
            for expected_weekly in (
                "[INFO] BOLT WEEKLY PERFORMANCE DIGEST",
                "Total Closed Trades: 1",
                "Win Rate: 100.0%",
                "Profit Factor: INF",
                "Net PnL:",
                "Total Fees:",
                "Mean Brier Score:",
                "Paid AI Calls Used:",
                "Funnel Counts:",
            ):
                assert expected_weekly in weekly_msg
            assert "bolt_weekly_20261122.csv" in sent_documents[-1]["body"]

            # Immediate retry 2 minutes later (Sunday 23:57 UTC) -> MUST NOT duplicate!
            res_dup = await orch.check_and_send_digests_once(
                now_utc=datetime(2026, 11, 22, 23, 57, 0, tzinfo=timezone.utc)
            )
            assert res_dup == {"weekly": False, "monthly": False}

            # 1st of month 2026-12-01 00:04 UTC -> 1 minute before monthly trigger (but catches up missed Sun Nov 29!)
            # First mark Nov 29 weekly already sent so we isolate the monthly boundary cleanly
            rs_mid = await orch.risk_state_repo.get_or_init_risk_state(now_utc=sun_trigger)
            await orch.risk_state_repo.save_risk_state(
                rs_mid.model_copy(
                    update={
                        "last_weekly_digest_utc": datetime(
                            2026, 11, 29, 23, 56, 0, tzinfo=timezone.utc
                        )
                    }
                )
            )
            res_before_month = await orch.check_and_send_digests_once(
                now_utc=datetime(2026, 12, 1, 0, 4, 0, tzinfo=timezone.utc)
            )
            assert res_before_month == {"weekly": False, "monthly": False}

            # 1st of month 2026-12-01 00:05 UTC -> Monthly Digest MUST fire for November (202611)!
            res_monthly = await orch.check_and_send_digests_once(
                now_utc=datetime(2026, 12, 1, 0, 5, 0, tzinfo=timezone.utc)
            )
            assert res_monthly == {"weekly": False, "monthly": True}
            monthly_csv = reports_dir / "bolt_monthly_202611.csv"
            assert monthly_csv.exists()
            assert "[INFO] BOLT MONTHLY PERFORMANCE DIGEST" in sent_messages[-1]
            assert "bolt_monthly_202611.csv" in sent_documents[-1]["body"]

            # Verify send_document HTTP error NEVER leaks TELEGRAM_BOT_TOKEN
            def doc_fail_handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(500, request=request)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(doc_fail_handler)
            ) as fail_http:
                orch.telegram_c2._client = fail_http
                err_doc = await orch.telegram_c2.send_document(
                    monthly_csv, caption="test"
                )
                assert err_doc["ok"] is False
                assert secret_token not in str(err_doc.get("error", ""))
    finally:
        await orch.shutdown()

    # 4. Simulate container restart: fresh orchestrator reads SQLite risk_state -> NEVER duplicates!
    #    AND advancing to Monday 2026-12-07 00:10 UTC (missed Sunday Dec 6 23:55) catches up cleanly!
    orch_restarted = BoltEngineOrchestrator(settings=settings)
    await orch_restarted.initialize()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http2:
            orch_restarted.telegram_c2._client = tg_http2
            orch_restarted.telegram_c2._external_client = True

            # Same Dec 1 00:10 UTC after restart -> zero duplicate!
            res_after_restart = await orch_restarted.check_and_send_digests_once(
                now_utc=datetime(2026, 12, 1, 0, 10, 0, tzinfo=timezone.utc)
            )
            assert res_after_restart == {"weekly": False, "monthly": False}

            # Restarted on Monday 2026-12-07 00:10 UTC after missing Sunday Dec 6 23:55 -> catches up once!
            res_catchup = await orch_restarted.check_and_send_digests_once(
                now_utc=datetime(2026, 12, 7, 0, 10, 0, tzinfo=timezone.utc)
            )
            assert res_catchup == {"weekly": True, "monthly": False}
            assert (reports_dir / "bolt_weekly_20261206.csv").exists()

            # Second call on Monday 00:15 -> does not duplicate catch-up!
            res_catchup_dup = await orch_restarted.check_and_send_digests_once(
                now_utc=datetime(2026, 12, 7, 0, 15, 0, tzinfo=timezone.utc)
            )
            assert res_catchup_dup == {"weekly": False, "monthly": False}
    finally:
        await orch_restarted.shutdown()


@pytest.mark.asyncio
async def test_v113_initial_digest_timestamps_and_batch_shield_deduplication(
    tmp_path: Path,
) -> None:
    """
    LOW-NEW-01 & LOW-NEW-03 regressions:
    1. `get_or_init_risk_state()` initializes `last_weekly_digest_utc` and `last_monthly_digest_utc`
       to `ref_now` (non-NULL) so first-week missed Sunday digest catches up on Monday morning
       even if `check_circuit_breaker()` has already rolled `daily_equity_anchor_date_utc` to Monday.
    2. `process_anomalies_batch()` passes `now_utc=anomalies[0].timestamp_utc` and skips the
       duplicate per-item shield query for `idx == 0` while still re-checking `idx >= 1`.
    """
    db_path = tmp_path / "v113_digest_and_batch.db"
    reports_dir = tmp_path / "reports"
    logs_dir = tmp_path / "logs"

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        MAX_GATE2_CALLS_PER_SCAN=2,
        SQLITE_DB_PATH=str(db_path),
        REPORTS_DIR=str(reports_dir),
        LOGS_DIR=str(logs_dir),
        XAI_API_KEY="MOCK",
    )

    orch = BoltEngineOrchestrator(settings=settings)
    await orch.db_client.initialize()
    try:
        wed_boot = datetime(2026, 11, 18, 10, 0, 0, tzinfo=timezone.utc)
        await orch.ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=wed_boot)
        rs0 = await orch.risk_state_repo.get_or_init_risk_state(
            Decimal("100.00"), now_utc=wed_boot
        )
        assert rs0.last_weekly_digest_utc == wed_boot
        assert rs0.last_monthly_digest_utc == wed_boot
        orch._initialized = True

        # Does not fire prematurely on Wednesday startup
        res_wed = await orch.check_and_send_digests_once(
            now_utc=wed_boot + timedelta(minutes=5)
        )
        assert res_wed == {"weekly": False, "monthly": False}

        # Simulate downtime across Sunday 2026-11-22 23:55..23:59 UTC, restarting Monday 00:05 UTC,
        # where check_circuit_breaker() runs FIRST and rolls daily_equity_anchor_date_utc to Monday!
        mon_morning = datetime(2026, 11, 23, 0, 5, 0, tzinfo=timezone.utc)
        await orch.gate3.check_circuit_breaker(now_utc=mon_morning)
        rs_mon = await orch.risk_state_repo.get_or_init_risk_state(now_utc=mon_morning)
        assert rs_mon.daily_equity_anchor_date_utc == "2026-11-23"

        res_mon_catchup = await orch.check_and_send_digests_once(now_utc=mon_morning)
        assert res_mon_catchup == {"weekly": True, "monthly": False}
        assert (reports_dir / "bolt_weekly_20261122.csv").exists()

        # Verify process_anomalies_batch calls filter_anomalies_pre_gate2 ONCE atomically per batch
        # (passing batch_now_utc) before parallel Gate 2 execution.
        def batch_hl_handler(request: httpx.Request) -> httpx.Response:
            syms = ("SOL", "ETH", "SUI")
            return httpx.Response(
                200,
                json=[
                    {"universe": [{"name": s, "szDecimals": 2, "maxLeverage": 20} for s in syms]},
                    [
                        {
                            "dayNtlVlm": "50000000",
                            "funding": "0.00001",
                            "openInterest": "100000",
                            "markPx": "100.00",
                            "midPx": "100.00",
                            "oraclePx": "100.00",
                            "prevDayPx": "99.00",
                        }
                        for _ in syms
                    ],
                ],
            )

        shield_calls: List[datetime | None] = []
        orig_filter = orch.portfolio.filter_anomalies_pre_gate2

        async def _spy_filter(*args: Any, **kwargs: Any) -> Any:
            shield_calls.append(kwargs.get("now_utc"))
            return await orig_filter(*args, **kwargs)

        orch.portfolio.filter_anomalies_pre_gate2 = _spy_filter  # type: ignore[method-assign]

        async with httpx.AsyncClient(transport=httpx.MockTransport(batch_hl_handler)) as hl_http:
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True

            batch_ts = datetime(2026, 11, 23, 1, 0, 0, tzinfo=timezone.utc)
            a1 = _make_hl_anomaly("anom-batch-1", symbol="SOL", ts=batch_ts)
            await orch.process_anomalies_batch([a1])
            assert shield_calls == [batch_ts]

            shield_calls.clear()
            a2 = _make_hl_anomaly("anom-batch-2", symbol="ETH", ts=batch_ts + timedelta(minutes=5))
            a3 = _make_hl_anomaly("anom-batch-3", symbol="SUI", ts=batch_ts + timedelta(minutes=5))
            await orch.process_anomalies_batch([a2, a3])
            # v2.1.2 atomic batch shield + parallel Gate 2 calls filter_anomalies_pre_gate2 ONCE per batch!
            assert len(shield_calls) == 1
            assert shield_calls[0] == a2.timestamp_utc
    finally:
        await orch.shutdown()
