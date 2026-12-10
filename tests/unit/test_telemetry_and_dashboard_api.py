import asyncio
import json
import logging
import socket
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import List

import aiosqlite
import httpx
import pytest
import uvicorn
from fastapi.routing import APIRoute

from dashboard.api.auth import (
    DashboardConfig,
    TokenQueryRedactingFilter,
)
from dashboard.api.db_reader import ReadOnlyTelemetryReader
from dashboard.api.main import create_app
from main import BoltEngineOrchestrator
from src.config.settings import Settings
from src.domain.dtos import (
    AIVerificationResultDTO,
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
from src.infrastructure.db.repositories import (
    AIVerificationRepository,
    AccountLedgerRepository,
    AnomalyRepository,
    BrierRepository,
    FunnelMetricsRepository,
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.infrastructure.telemetry.event_bus import (
    TELEMETRY_SCHEMA_VERSION,
    TelemetryEventBus,
)


def test_telemetry_event_bus_ring_buffer_schema_and_fail_safe(tmp_path: Path) -> None:
    events_file = tmp_path / "telemetry_events.jsonl"
    bus = TelemetryEventBus(events_path=events_file, max_events=500)

    # Emit 540 events and verify ring buffer strictly caps on-disk lines at <= 500
    for idx in range(540):
        evt = bus.emit(
            venue=VenueType.HYPERLIQUID.value,
            symbol=f"SYM{idx}",
            strategy=StrategyType.MOMENTUM_BREAKOUT.value,
            stage="GATE1_FILTER",
            outcome="PASS" if idx % 2 == 0 else "DROP",
            direction=SignalDirection.LONG.value,
            reason="X" * 200,  # Must truncate cleanly to <= 140 chars
            metrics={
                "rvol": Decimal("3.45"),
                "nan_guard": float("nan"),
                "seq": idx,
            },
        )
        assert evt is not None
        assert evt["schema_version"] == TELEMETRY_SCHEMA_VERSION == "1.0"
        assert evt["event_id"].startswith("evt-")
        assert len(evt["reason"]) <= 140
        assert evt["metrics"]["rvol"] == pytest.approx(3.45)
        assert evt["metrics"]["nan_guard"] is None

    raw_lines = [
        ln.strip()
        for ln in events_file.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(raw_lines) == 500
    first_kept = json.loads(raw_lines[0])
    last_kept = json.loads(raw_lines[-1])
    assert first_kept["symbol"] == "SYM40"
    assert last_kept["symbol"] == "SYM539"
    assert last_kept["schema_version"] == "1.0"

    # Fail-safe guarantee: pointing events_path at an existing directory must NEVER raise
    bad_dir = tmp_path / "unwritable_dir"
    bad_dir.mkdir()
    failing_bus = TelemetryEventBus(events_path=bad_dir, max_events=50)
    res = failing_bus.emit(
        venue="HYPERLIQUID",
        symbol="SOL",
        strategy="MOMENTUM_BREAKOUT",
        stage="SHIELD",
        outcome="DROP",
        reason="Simulated IO failure must be swallowed cleanly",
    )
    assert res is None


@pytest.mark.asyncio
async def test_dashboard_readonly_sqlite_enforcement_and_schema_resilience(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "bolt_ro_test.db"
    events_file = tmp_path / "telemetry_events.jsonl"

    # Create a minimal legacy SQLite DB missing v2.0 columns (schema resilience check)
    async with aiosqlite.connect(str(db_file)) as raw_conn:
        await raw_conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE account_ledger (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                equity_usd TEXT NOT NULL,
                available_margin_usd TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            );
            INSERT INTO account_ledger VALUES (1, '105.00', '95.00', '2026-12-03T01:00:00Z');
            CREATE TABLE anomalies (
                anomaly_id TEXT PRIMARY KEY,
                timestamp_utc TEXT NOT NULL,
                venue TEXT NOT NULL,
                symbol_or_market_id TEXT NOT NULL,
                proposed_direction TEXT NOT NULL,
                passed_gate2 INTEGER DEFAULT 0
            );
            CREATE TABLE ai_verifications (
                anomaly_id TEXT PRIMARY KEY,
                primary_catalyst_summary TEXT NOT NULL,
                red_team_veto INTEGER NOT NULL,
                estimated_win_probability REAL NOT NULL,
                final_confidence_score INTEGER NOT NULL,
                raw_json_response TEXT NOT NULL
            );
            CREATE TABLE trades (
                order_id TEXT PRIMARY KEY,
                anomaly_id TEXT NOT NULL,
                venue TEXT NOT NULL,
                symbol_or_market_id TEXT NOT NULL,
                execution_mode TEXT NOT NULL,
                direction TEXT NOT NULL,
                status TEXT NOT NULL,
                entry_price TEXT NOT NULL,
                exit_price TEXT,
                stop_loss_price TEXT NOT NULL,
                take_profit_price TEXT NOT NULL,
                position_size_usd TEXT NOT NULL,
                position_size_units TEXT NOT NULL,
                realized_pnl_usd TEXT DEFAULT '0.0',
                opened_at_utc TEXT NOT NULL,
                closed_at_utc TEXT
            );
            """
        )
        await raw_conn.commit()

    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(events_file),
        access_token="",
        cors_origins=[],
    )
    reader = ReadOnlyTelemetryReader(cfg)

    # Hard read-only verification: any write MUST fail with OperationalError
    ro_conn = reader.open_readonly_connection()
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute(
                "UPDATE account_ledger SET equity_usd = '999999' WHERE id = 1"
            )
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("CREATE TABLE forbidden_write (id INTEGER)")
    finally:
        ro_conn.close()

    # FastAPI app MUST expose strictly GET routes (zero POST/PUT/PATCH/DELETE)
    app = create_app(config=cfg)
    for route in app.routes:
        if isinstance(route, APIRoute):
            non_read_methods = set(route.methods or set()) - {"GET", "HEAD", "OPTIONS"}
            assert not non_read_methods, f"Write HTTP methods found on {route.path}: {non_read_methods}"

    # Schema-resilient snapshot succeeds cleanly against legacy table lacking v2.0 columns
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/api/v1/snapshot")
        assert resp.status_code == 200
        body = resp.json()
        assert body["db_connected"] is True
        assert body["summary"]["equity_usd"] == pytest.approx(105.0)


@pytest.mark.asyncio
async def test_dashboard_auth_401_and_access_log_token_redaction(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "bolt_auth.db"
    events_file = tmp_path / "telemetry_events.jsonl"
    hb_file = tmp_path / ".bolt_heartbeat"
    hb_file.write_text(f"{int(time.time())}\n", encoding="utf-8")

    db_client = SQLiteClient(str(db_file))
    await db_client.initialize()
    await db_client.close()

    secret_token = "bolt-super-secret-ro-token-98765"
    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(events_file),
        access_token=secret_token,
        cors_origins=["https://bolt-ui.example.com"],
    )
    app = create_app(config=cfg)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Health endpoint stays accessible without auth and reports auth_required=True
        health = await client.get("/api/v1/health")
        assert health.status_code == 200
        h_json = health.json()
        assert h_json["db_connected"] is True
        assert h_json["read_only_enforced"] is True
        assert h_json["engine_alive"] is True
        assert h_json["auth_required"] is True
        assert h_json["schema_version"] == "1.0"

        # Snapshot without token -> 401
        r_no_auth = await client.get("/api/v1/snapshot")
        assert r_no_auth.status_code == 401

        # Snapshot with wrong token -> 401
        r_bad_auth = await client.get(
            "/api/v1/snapshot",
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert r_bad_auth.status_code == 401

        # Stream without token -> 401
        r_stream_no_auth = await client.get("/api/v1/stream")
        assert r_stream_no_auth.status_code == 401

        # Valid Bearer token -> 200
        r_ok = await client.get(
            "/api/v1/snapshot",
            headers={"Authorization": f"Bearer {secret_token}"},
        )
        assert r_ok.status_code == 200

    # Verify access log filter redacts `?token=...` cleanly
    filt = TokenQueryRedactingFilter()
    rec = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1", "GET", f"/api/v1/stream?token={secret_token}", "1.1", 200),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    formatted = rec.getMessage()
    assert secret_token not in formatted
    assert "token=<REDACTED>" in formatted


@pytest.mark.asyncio
async def test_dashboard_snapshot_top10_winners_losers_strategy_and_equity_curve(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "bolt_snapshot.db"
    events_file = tmp_path / "telemetry_events.jsonl"
    hb_file = tmp_path / ".bolt_heartbeat"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    hb_file.write_text(f"{int(now.timestamp())}\n", encoding="utf-8")

    db_client = SQLiteClient(str(db_file))
    await db_client.initialize()
    try:
        ledger_repo = AccountLedgerRepository(db_client)
        anom_repo = AnomalyRepository(db_client)
        verif_repo = AIVerificationRepository(db_client)
        trade_repo = TradeRepository(db_client)
        brier_repo = BrierRepository(db_client)
        funnel_repo = FunnelMetricsRepository(db_client)

        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now - timedelta(hours=12))

        strategies_cycle = [
            (VenueType.HYPERLIQUID, StrategyType.MOMENTUM_BREAKOUT, SignalDirection.LONG),
            (VenueType.HYPERLIQUID, StrategyType.MEAN_REVERSION_SQUEEZE, SignalDirection.SHORT),
            (VenueType.POLYMARKET, StrategyType.POLY_EVENT_SNIPER, SignalDirection.BUY_YES),
        ]

        total_pnl = Decimal("0.00")
        seq_min = 0

        # Seed 12 profitable symbols (WIN01 = +$1 .. WIN12 = +$12)
        for i in range(1, 13):
            seq_min += 10
            venue, strat, direction = strategies_cycle[i % len(strategies_cycle)]
            aid = f"anom-win-{i:02d}"
            sym = f"WIN{i:02d}"
            opened = now - timedelta(hours=10) + timedelta(minutes=seq_min)
            closed = opened + timedelta(minutes=5)
            pnl = Decimal(f"{i}.00")
            total_pnl += pnl

            anom = MarketAnomalyDTO(
                anomaly_id=aid,
                timestamp_utc=opened,
                venue=venue,
                symbol_or_market_id=sym,
                asset_name_or_question=f"{sym} Test",
                current_price=Decimal("100.0") if venue == VenueType.HYPERLIQUID else Decimal("0.50"),
                rvol_ratio=2.8,
                bid_ask_spread=Decimal("0.01"),
                proposed_direction=direction,
                strategy_type=strat,
                quant_composite_score=Decimal("82.0"),
            )
            await anom_repo.save_anomaly(anom, passed_gate2=True)
            verif = AIVerificationResultDTO(
                anomaly_id=aid,
                primary_catalyst_summary=f"Clean breakout on {sym}",
                source_timestamps_verified=True,
                bull_thesis_score=80,
                red_team_flaws_detected=[],
                red_team_veto=False,
                red_team_penalty=4,
                estimated_win_probability=0.70,
                final_confidence_score=76,
                ev_r=0.80,
                conviction_tier="TIER_3_HIGH",
                risk_multiplier=Decimal("1.25"),
                ai_latency_ms=420,
            )
            await verif_repo.save_verification(
                verif,
                raw_json_response=json.dumps({"red_team_flaws_detected": []}),
                is_paid_call=True,
                evaluated_at_utc=opened,
                ai_latency_ms=420,
            )
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"ord-win-{i:02d}",
                    anomaly_id=aid,
                    venue=venue,
                    symbol_or_market_id=sym,
                    execution_mode=ExecutionMode.PAPER,
                    direction=direction,
                    status=OrderStatus.CLOSED_TP,
                    entry_price=Decimal("100.0"),
                    exit_price=Decimal("108.0"),
                    stop_loss_price=Decimal("96.0"),
                    take_profit_price=Decimal("108.0"),
                    position_size_usd=Decimal("30.00"),
                    position_size_units=Decimal("0.30"),
                    realized_pnl_usd=pnl,
                    fees_paid_usd=Decimal("0.02"),
                    slippage_est_usd=Decimal("0.01"),
                    max_favorable_excursion_pct=8.0,
                    max_adverse_excursion_pct=0.5,
                    close_reason="TAKE_PROFIT_HIT",
                    opened_at_utc=opened,
                    closed_at_utc=closed,
                    strategy_type=strat,
                )
            )
            await brier_repo.record_prediction(
                BrierTrackingDTO(
                    prediction_id=f"brier-win-{i:02d}",
                    anomaly_id=aid,
                    predicted_prob=0.70,
                    actual_outcome=None,
                    brier_score_component=None,
                    recorded_at_utc=opened,
                )
            )
            await brier_repo.resolve_prediction(f"brier-win-{i:02d}", actual_outcome=1)

        # Seed 12 losing symbols (LOSS01 = -$0.50 .. LOSS12 = -$6.00)
        for i in range(1, 13):
            seq_min += 10
            venue, strat, direction = strategies_cycle[i % len(strategies_cycle)]
            aid = f"anom-loss-{i:02d}"
            sym = f"LOSS{i:02d}"
            opened = now - timedelta(hours=10) + timedelta(minutes=seq_min)
            closed = opened + timedelta(minutes=5)
            pnl = Decimal(f"-{i * 0.5:.2f}")
            total_pnl += pnl

            anom = MarketAnomalyDTO(
                anomaly_id=aid,
                timestamp_utc=opened,
                venue=venue,
                symbol_or_market_id=sym,
                asset_name_or_question=f"{sym} Test",
                current_price=Decimal("100.0") if venue == VenueType.HYPERLIQUID else Decimal("0.50"),
                rvol_ratio=2.3,
                bid_ask_spread=Decimal("0.01"),
                proposed_direction=direction,
                strategy_type=strat,
                quant_composite_score=Decimal("77.0"),
            )
            await anom_repo.save_anomaly(anom, passed_gate2=True)
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"ord-loss-{i:02d}",
                    anomaly_id=aid,
                    venue=venue,
                    symbol_or_market_id=sym,
                    execution_mode=ExecutionMode.PAPER,
                    direction=direction,
                    status=OrderStatus.CLOSED_SL,
                    entry_price=Decimal("100.0"),
                    exit_price=Decimal("96.0"),
                    stop_loss_price=Decimal("96.0"),
                    take_profit_price=Decimal("108.0"),
                    position_size_usd=Decimal("30.00"),
                    position_size_units=Decimal("0.30"),
                    realized_pnl_usd=pnl,
                    fees_paid_usd=Decimal("0.02"),
                    slippage_est_usd=Decimal("0.01"),
                    max_favorable_excursion_pct=1.0,
                    max_adverse_excursion_pct=4.0,
                    close_reason="STOP_LOSS_HIT",
                    opened_at_utc=opened,
                    closed_at_utc=closed,
                    strategy_type=strat,
                )
            )

        # Seed 1 active OPEN position + 1 Gate 2 VETO decision
        open_anom = MarketAnomalyDTO(
            anomaly_id="anom-open-sol",
            timestamp_utc=now - timedelta(minutes=20),
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="SOL",
            asset_name_or_question="SOL Hyperliquid Perpetuals",
            current_price=Decimal("150.0"),
            rvol_ratio=3.1,
            bid_ask_spread=Decimal("0.01"),
            proposed_direction=SignalDirection.LONG,
            strategy_type=StrategyType.MOMENTUM_BREAKOUT,
            quant_composite_score=Decimal("88.0"),
        )
        await anom_repo.save_anomaly(open_anom, passed_gate2=True)
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-open-sol",
                anomaly_id="anom-open-sol",
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="SOL",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.OPEN,
                entry_price=Decimal("150.0"),
                stop_loss_price=Decimal("145.0"),
                take_profit_price=Decimal("160.0"),
                position_size_usd=Decimal("40.00"),
                position_size_units=Decimal("0.26"),
                margin_locked_usd=Decimal("20.00"),
                max_favorable_excursion_pct=3.5,
                max_adverse_excursion_pct=0.8,
                opened_at_utc=now - timedelta(minutes=20),
                strategy_type=StrategyType.MOMENTUM_BREAKOUT,
            )
        )

        veto_anom = MarketAnomalyDTO(
            anomaly_id="anom-veto-xpl",
            timestamp_utc=now - timedelta(minutes=5),
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="XPL",
            asset_name_or_question="XPL Hyperliquid Perpetuals",
            current_price=Decimal("1.20"),
            rvol_ratio=4.1,
            bid_ask_spread=Decimal("0.001"),
            proposed_direction=SignalDirection.SHORT,
            strategy_type=StrategyType.MEAN_REVERSION_SQUEEZE,
        )
        await anom_repo.save_anomaly(veto_anom, passed_gate2=False)
        await verif_repo.save_verification(
            AIVerificationResultDTO(
                anomaly_id="anom-veto-xpl",
                primary_catalyst_summary="Exchange listing squeeze hazard detected",
                source_timestamps_verified=True,
                bull_thesis_score=55,
                red_team_flaws_detected=["Active CEX listing short-squeeze trap"],
                red_team_veto=True,
                red_team_penalty=45,
                estimated_win_probability=0.25,
                final_confidence_score=10,
                ev_r=-0.32,
                conviction_tier="NONE",
                risk_multiplier=Decimal("0.00"),
                ai_latency_ms=510,
            ),
            raw_json_response=json.dumps(
                {"red_team_flaws_detected": ["Active CEX listing short-squeeze trap"]}
            ),
            is_paid_call=True,
            evaluated_at_utc=now - timedelta(minutes=5),
            ai_latency_ms=510,
        )

        # Update ledger to reflect total_pnl ($78.00 - $39.00 = +$39.00 -> equity $139.00)
        await ledger_repo.release_margin_and_settle_pnl(
            margin_unlocked_usd=Decimal("0.00"),
            net_realized_pnl_usd=total_pnl,
            exit_fee_usd=Decimal("0.48"),
            entry_fee_already_deducted_usd=Decimal("0.00"),
            now_utc=now,
        )
        await funnel_repo.increment_metrics(
            metric_date_utc=now.strftime("%Y-%m-%d"),
            hl_scanned=179,
            hl_passed_gate1=5,
            pm_scanned=42,
            pm_passed_gate1=2,
            pre_gate2_shield_blocked=3,
            gate2_approved=3,
            gate2_vetoed=1,
            trades_opened=2,
        )

        bus = TelemetryEventBus(events_path=events_file, max_events=500)
        bus.emit(
            venue="HYPERLIQUID",
            symbol="XPL",
            strategy="MEAN_REVERSION_SQUEEZE",
            stage="GATE2_STEP2B",
            outcome="VETO",
            direction="SHORT",
            reason="Active CEX listing short-squeeze trap",
            metrics={"ev_r": -0.32, "score": 10},
        )
    finally:
        await db_client.close()

    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(events_file),
        access_token="",
        cors_origins=[],
    )
    app = create_app(config=cfg)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/api/v1/snapshot")
        assert resp.status_code == 200
        snap = resp.json()

    # Verify Top 10 Winners (WIN12 .. WIN03) & Top 10 Losers (LOSS12 .. LOSS03)
    winners = snap["top_winners"]
    losers = snap["top_losers"]
    assert len(winners) == 10
    assert winners[0]["symbol"] == "WIN12"
    assert winners[0]["total_pnl_usd"] == pytest.approx(12.0)
    assert winners[-1]["symbol"] == "WIN03"
    assert all(w["total_pnl_usd"] > 0 for w in winners)

    assert len(losers) == 10
    assert losers[0]["symbol"] == "LOSS12"
    assert losers[0]["total_pnl_usd"] == pytest.approx(-6.0)
    assert losers[-1]["symbol"] == "LOSS03"
    assert all(l["total_pnl_usd"] < 0 for l in losers)

    # Verify summary math: Gross Profit = $78, Gross Loss = $39 -> PF = 2.00, WR = 50.0%
    summary = snap["summary"]
    assert summary["total_closed_trades"] == 24
    assert summary["wins"] == 12
    assert summary["losses"] == 12
    assert summary["win_rate_pct"] == pytest.approx(50.0)
    assert summary["profit_factor"] == pytest.approx(2.0)
    assert summary["open_positions_count"] == 1
    assert summary["ai_calls_24h_used"] == 13
    assert summary["mean_brier_score"] == pytest.approx(0.09, abs=0.001)

    # Verify equity curve monotonicity & strategy breakdown presence
    curve = snap["equity_curve"]
    assert len(curve) == 26  # start + 24 closed + current mark
    for prev_pt, next_pt in zip(curve, curve[1:]):
        assert next_pt["time"] > prev_pt["time"]

    strats = {s["strategy"] for s in snap["strategy_breakdown"]}
    assert {"MOMENTUM_BREAKOUT", "MEAN_REVERSION_SQUEEZE", "POLY_EVENT_SNIPER"}.issubset(strats)
    assert len(snap["open_positions"]) == 1
    assert snap["open_positions"][0]["symbol"] == "SOL"
    assert snap["funnel_24h"]["hl_scanned"] == 179
    assert len(snap["recent_decisions"]) == 13
    assert snap["recent_decisions"][0]["outcome"] == "VETO"
    assert len(snap["recent_events"]) == 1


@pytest.mark.asyncio
async def test_dashboard_sse_stream_delivers_live_telemetry_and_survives_compaction(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "bolt_sse.db"
    events_file = tmp_path / "telemetry_events.jsonl"
    db_client = SQLiteClient(str(db_file))
    await db_client.initialize()
    await db_client.close()

    # Small ring buffer (max_events=3) to prove SSE survives atomic file compaction!
    bus = TelemetryEventBus(events_path=events_file, max_events=3)
    bus.emit(
        venue="HYPERLIQUID",
        symbol="PRE0",
        strategy="MOMENTUM_BREAKOUT",
        stage="GATE1_FILTER",
        outcome="PASS",
        reason="Pre-existing before stream connect",
    )

    token = "sse-test-token-42"
    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(events_file),
        access_token=token,
        cors_origins=[],
    )
    app = create_app(config=cfg, sse_poll_interval_sec=0.04, sse_pulse_interval_sec=10.0)

    # Bind an ephemeral localhost port and run real Uvicorn ASGI server to verify true TCP SSE streaming
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    port = sock.getsockname()[1]

    uv_config = uvicorn.Config(
        app=app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    server_task = asyncio.create_task(server.serve(sockets=[sock]))

    for _ in range(50):
        if server.started:
            break
        await asyncio.sleep(0.02)
    assert server.started is True

    received_payloads: List[dict] = []

    async def _producer() -> None:
        await asyncio.sleep(0.15)
        for sym in ("LIVE1", "LIVE2", "LIVE3", "LIVE4"):
            bus.emit(
                venue="HYPERLIQUID",
                symbol=sym,
                strategy="MEAN_REVERSION_SQUEEZE",
                stage="GATE2_STEP2B",
                outcome="PASS" if sym != "LIVE2" else "VETO",
                direction="SHORT",
                reason=f"Live event for {sym}",
                metrics={"ev_r": 0.62},
            )
            await asyncio.sleep(0.10)

    producer_task = asyncio.create_task(_producer())
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            async with client.stream(
                "GET", f"http://127.0.0.1:{port}/api/v1/stream?token={token}"
            ) as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in resp.headers.get("content-type", "")
                async for line in resp.aiter_lines():
                    if line.startswith("data: "):
                        payload = json.loads(line[6:])
                        if payload.get("event_id"):
                            received_payloads.append(payload)
                            if len(received_payloads) >= 4:
                                break
    finally:
        await producer_task
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=5.0)
        sock.close()

    symbols = [p["symbol"] for p in received_payloads]
    assert symbols == ["LIVE1", "LIVE2", "LIVE3", "LIVE4"]
    assert received_payloads[1]["outcome"] == "VETO"


@pytest.mark.asyncio
async def test_engine_pipeline_emits_telemetry_events_end_to_end(tmp_path: Path) -> None:
    db_file = tmp_path / "bolt_e2e_tel.db"
    events_file = tmp_path / "telemetry_events.jsonl"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_file),
        TELEMETRY_EVENTS_PATH=str(events_file),
        LOGS_DIR=str(tmp_path / "logs"),
        DEEPSEEK_API_KEY="MOCK",
    )
    def _hl_quote_handler(request: httpx.Request) -> httpx.Response:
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
        async with httpx.AsyncClient(transport=httpx.MockTransport(_hl_quote_handler)) as hl_http:
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            now = datetime.now(timezone.utc)
            anom = MarketAnomalyDTO(
                anomaly_id="anom-e2e-tel-1",
                timestamp_utc=now,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="SOL",
                asset_name_or_question="SOL Hyperliquid Perpetuals",
                sz_decimals=2,
                current_price=Decimal("100.00"),
                rvol_ratio=3.1,
                oi_delta_1h_pct=0.05,
                atr_14=Decimal("2.00"),
                bid_ask_spread=Decimal("0.01"),
                proposed_direction=SignalDirection.LONG,
                strategy_type=StrategyType.MOMENTUM_BREAKOUT,
                quant_composite_score=Decimal("84.0"),
            )
            passed_shield = await orch.portfolio.filter_anomalies_pre_gate2(
                [anom], risk_engine=orch.gate3, now_utc=now
            )
            assert len(passed_shield) == 1
            order = await orch.process_anomaly_through_funnel(passed_shield[0])
            assert order is not None

            # Close trade at 4.0R TP ceiling ($119.20)
            closed = await orch.portfolio.reconcile_open_positions(
                live_prices={"SOL": Decimal("120.00")},
                now_utc=now + timedelta(minutes=15),
            )
            assert len(closed) == 1
    finally:
        await orch.shutdown()

    lines = [
        json.loads(ln)
        for ln in events_file.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    stage_outcomes = [(e["stage"], e["outcome"]) for e in lines]
    assert ("SHIELD", "PASS") in stage_outcomes
    assert ("GATE2_STEP2B", "PASS") in stage_outcomes
    assert ("GATE3_RISK", "PASS") in stage_outcomes
    assert ("EXECUTION", "EXECUTE") in stage_outcomes
    assert ("EXECUTION", "CLOSE") in stage_outcomes
    assert all(e["schema_version"] == "1.0" for e in lines)
