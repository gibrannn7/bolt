import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List
import httpx
import pytest

from dashboard.api.auth import DashboardConfig
from dashboard.api.main import create_app
from main import BoltEngineOrchestrator
from src.config.settings import Settings
from src.domain.dtos import (
    AIVerificationResultDTO,
    CatalystExtractionDTO,
    GeminiDecisionOutputDTO,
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
    RiskStateRepository,
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.use_cases.gate2_ai_verifier import Gate2AIVerifier
from src.use_cases.gate3_risk_engine import (
    Gate3RiskEngine,
    extract_polymarket_macro_theme,
)
from src.use_cases.portfolio_manager import PortfolioManager


def _make_hl_anomaly(
    anomaly_id: str = "anom-v212-hl",
    symbol: str = "SOL",
    price: Decimal = Decimal("100.0"),
    atr_14: Decimal = Decimal("1.0"),
    direction: SignalDirection = SignalDirection.LONG,
    strategy: StrategyType = StrategyType.MOMENTUM_BREAKOUT,
    daily_vwap_price: Decimal | None = None,
    now_utc: datetime | None = None,
    rvol: float = 3.2,
    oi_1h: float = 0.06,
    sz_decimals: int = 2,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=now_utc or datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id=symbol,
        asset_name_or_question=f"{symbol} Hyperliquid Perpetuals",
        sz_decimals=sz_decimals,
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=price,
        rvol_ratio=rvol,
        oi_delta_1h_pct=oi_1h,
        funding_rate_hourly=0.00001,
        vwap_distance_pct=0.02,
        btc_1h_return_pct=0.01,
        atr_14=atr_14,
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=direction,
        strategy_type=strategy,
        daily_vwap_price=daily_vwap_price,
        quant_composite_score=Decimal("85.0"),
    )


def _make_pm_anomaly(
    anomaly_id: str = "anom-v212-pm",
    market_id: str = "mkt-btc-1",
    question: str = "Will Bitcoin exceed $120k by Friday?",
    price: Decimal = Decimal("0.45"),
    direction: SignalDirection = SignalDirection.BUY_YES,
    now_utc: datetime | None = None,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=now_utc or datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.POLYMARKET,
        symbol_or_market_id=market_id,
        asset_name_or_question=question,
        target_token_id=f"yes-{market_id}",
        no_token_id=f"no-{market_id}",
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=price,
        rvol_ratio=2.8,
        hours_to_resolution=18.0,
        market_volume_usd=Decimal("150000"),
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=direction,
        strategy_type=StrategyType.POLY_EVENT_SNIPER,
        quant_composite_score=Decimal("82.0"),
    )


def _make_verif(
    anomaly_id: str,
    prob: float = 0.65,
    score: int = 82,
    tier: str = "TIER_2_FULL",
    mult: Decimal = Decimal("1.00"),
) -> AIVerificationResultDTO:
    return AIVerificationResultDTO(
        anomaly_id=anomaly_id,
        primary_catalyst_summary="Verified momentum breakout",
        source_timestamps_verified=True,
        bull_thesis_score=score + 4,
        red_team_flaws_detected=[],
        red_team_veto=False,
        red_team_penalty=4,
        estimated_win_probability=prob,
        final_confidence_score=score,
        ev_r=0.58,
        conviction_tier=tier,
        risk_multiplier=mult,
    )


@pytest.mark.asyncio
async def test_v212_engine_a_3stage_monotonic_ratchet_and_runner_long_short(
    tmp_path: Path,
) -> None:
    """
    Verifies Engine A (MOMENTUM_BREAKOUT) 3-stage monotonic stepped ratchet + runner:
    - Order protective TP ceiling is 4.0R (RUNNER_MAX_TP_R=4.0), while initial_stop_loss_price
      persists invariant 1R = 4.80 (entry=100, atr=2.0, sl_mult=2.4).
    - Stage 1 (>= +1.00R): SL locks at entry +/- 0.10R (100.48 LONG / 99.52 SHORT).
    - Stage 2 (>= +1.45R): SL locks at entry +/- 0.70R (103.36 LONG / 96.64 SHORT).
    - Stage 3 (>= +1.85R): floor at entry +/- 1.35R (106.48), tracks runner_peak_price,
      trails dynamically by 0.50R behind peak, and NEVER widens on pullback.
    - Active Stage 2/3 positions are exempt from 18-hour stagnation time-stop.
    """
    db_file = tmp_path / "v212_ratchet_a.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            SQLITE_DB_PATH=str(db_file),
            PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        )
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        brier_repo = BrierRepository(client)
        await ledger_repo.initialize_ledger(Decimal("100.00"))

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            runner_max_tp_r=settings.runner_max_tp_r,
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            brier_repo=brier_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )
        t0 = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)

        # 1. LONG Engine A trade: entry=100, SL=97.6 (1R=2.4), TP ceiling=109.6 (4.0R)
        anom_long = _make_hl_anomaly("a-long", symbol="SOL", price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0)
        await anom_repo.save_anomaly(anom_long, passed_gate2=True)
        verif_long = _make_verif("a-long", prob=0.65)
        ord_long = await engine.evaluate_and_size(anom_long, verif_long, now_utc=t0)
        assert ord_long is not None
        assert ord_long.stop_loss_price == Decimal("97.6")
        assert ord_long.take_profit_price == Decimal("109.6")

        opened = await pmgr.execute_approved_order(ord_long, verification=verif_long, now_utc=t0)
        assert opened.initial_stop_loss_price == Decimal("97.6")
        assert opened.ratchet_stage == 0

        # Below +1.00R (+0.95R = 102.28) -> stays stage 0
        res0 = await pmgr.reconcile_open_positions({"SOL": Decimal("102.28")}, now_utc=t0 + timedelta(minutes=5))
        assert res0 == []
        t_chk0 = await trade_repo.get_trade(opened.order_id)
        assert t_chk0 is not None and t_chk0.ratchet_stage == 0 and t_chk0.stop_loss_price == Decimal("97.6")

        # Stage 1 (+1.00R = 102.40) -> SL locks to 100.0 + max(0.15*2.4, 20 bps) = 100.36
        await pmgr.reconcile_open_positions({"SOL": Decimal("102.40")}, now_utc=t0 + timedelta(minutes=10))
        t_s1 = await trade_repo.get_trade(opened.order_id)
        assert t_s1 is not None
        assert t_s1.ratchet_stage == 1
        assert t_s1.trailing_be_activated is True
        assert t_s1.stop_loss_price == Decimal("100.36")
        assert t_s1.initial_stop_loss_price == Decimal("97.6")

        # Stage 2 (+1.45R = 103.48) -> SL locks to 100.0 + 0.70*2.4 = 101.68
        await pmgr.reconcile_open_positions({"SOL": Decimal("103.48")}, now_utc=t0 + timedelta(minutes=15))
        t_s2 = await trade_repo.get_trade(opened.order_id)
        assert t_s2 is not None
        assert t_s2.ratchet_stage == 2
        assert t_s2.stop_loss_price == Decimal("101.68")

        # Stagnation Time-Stop exemption at 20h while in Stage 2!
        await pmgr.reconcile_open_positions({"SOL": Decimal("101.90")}, now_utc=t0 + timedelta(hours=20))
        t_still_s2 = await trade_repo.get_trade(opened.order_id)
        assert t_still_s2 is not None and t_still_s2.status == OrderStatus.OPEN

        # Stage 3 (+1.85R = 104.44) -> Floor 100 + 1.35*2.4 = 103.24, peak = 104.44
        await pmgr.reconcile_open_positions({"SOL": Decimal("104.44")}, now_utc=t0 + timedelta(hours=21))
        t_s3 = await trade_repo.get_trade(opened.order_id)
        assert t_s3 is not None
        assert t_s3.ratchet_stage == 3
        assert t_s3.runner_peak_price == Decimal("104.44")
        assert t_s3.stop_loss_price == Decimal("103.24")

        # Runner continues to +2.50R (106.00) -> peak=106.00, trail=106.00 - 0.50*2.4 = 104.80
        await pmgr.reconcile_open_positions({"SOL": Decimal("106.00")}, now_utc=t0 + timedelta(hours=22))
        t_run = await trade_repo.get_trade(opened.order_id)
        assert t_run is not None
        assert t_run.runner_peak_price == Decimal("106.00")
        assert t_run.stop_loss_price == Decimal("104.8")

        # Pullback to 105.20 -> STRICT MONOTONICITY: SL stays 104.8, peak stays 106.00, stage stays 3!
        await pmgr.reconcile_open_positions({"SOL": Decimal("105.20")}, now_utc=t0 + timedelta(hours=23))
        t_pb = await trade_repo.get_trade(opened.order_id)
        assert t_pb is not None
        assert t_pb.stop_loss_price == Decimal("104.8")
        assert t_pb.runner_peak_price == Decimal("106.00")
        assert t_pb.ratchet_stage == 3

        # Stops out at 104.70 (<= 104.8) -> CLOSED_TP_TRAIL ("TRAILING_PROFIT_LOCK_HIT"), Brier outcome = 1!
        closed = await pmgr.reconcile_open_positions({"SOL": Decimal("104.70")}, now_utc=t0 + timedelta(hours=24))
        assert len(closed) == 1
        assert closed[0].status == OrderStatus.CLOSED_TP_TRAIL
        assert closed[0].close_reason == "TRAILING_PROFIT_LOCK_HIT"
        assert closed[0].realized_pnl_usd > Decimal("0")
        # Brier resolved as 1: (0.65 - 1.0)^2 = 0.1225
        mean_brier = await brier_repo.get_mean_brier_score()
        assert mean_brier == pytest.approx(0.1225, abs=1e-4)

        # 2. Symmetric SHORT Engine A trade: entry=100, SL=102.4, TP=90.4
        anom_short = _make_hl_anomaly(
            "a-short",
            symbol="ETH",
            price=Decimal("100.0"),
            atr_14=Decimal("1.0"),
            direction=SignalDirection.SHORT,
            now_utc=t0 + timedelta(hours=25),
        )
        await anom_repo.save_anomaly(anom_short, passed_gate2=True)
        ord_short = await engine.evaluate_and_size(anom_short, _make_verif("a-short"), now_utc=t0 + timedelta(hours=25))
        assert ord_short is not None
        assert ord_short.stop_loss_price == Decimal("102.4")
        assert ord_short.take_profit_price == Decimal("90.4")
        opened_s = await pmgr.execute_approved_order(ord_short, verification=_make_verif("a-short"), now_utc=t0 + timedelta(hours=25))

        # Jump straight to +2.50R short (94.00) -> Stage 3, peak=94.00, trail=94.00 + 1.20 = 95.20
        await pmgr.reconcile_open_positions({"ETH": Decimal("94.00")}, now_utc=t0 + timedelta(hours=26))
        t_s_run = await trade_repo.get_trade(opened_s.order_id)
        assert t_s_run is not None
        assert t_s_run.ratchet_stage == 3
        assert t_s_run.runner_peak_price == Decimal("94.00")
        assert t_s_run.stop_loss_price == Decimal("95.2")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v212_engine_b_2stage_ratchet_and_fixed_vwap_tp(tmp_path: Path) -> None:
    """
    Verifies Engine B (MEAN_REVERSION_SQUEEZE) 2-stage stepped ratchet:
    - Fixed TP preserved at closer of 1.6R or daily_vwap_price.
    - Stage 1 (>= +0.85R): SL -> entry +/- 0.10R.
    - Stage 2 (>= +1.25R): SL -> entry +/- 0.65R.
    """
    db_file = tmp_path / "v212_ratchet_b.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            SQLITE_DB_PATH=str(db_file),
            PAPER_INITIAL_EQUITY_USD=Decimal("200.00"),
        )
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        await ledger_repo.initialize_ledger(Decimal("200.00"))

        engine = Gate3RiskEngine(trade_repo=trade_repo, ledger_repo=ledger_repo)
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )
        t0 = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)

        # Engine B LONG: entry=100, atr=1.0 -> 1R=2.4, 1.6R=103.84, VWAP=103.50 (closer -> TP=103.50)
        anom_mr = _make_hl_anomaly(
            "mr-long",
            symbol="AVAX",
            price=Decimal("100.0"),
            atr_14=Decimal("1.0"),
            direction=SignalDirection.LONG,
            strategy=StrategyType.MEAN_REVERSION_SQUEEZE,
            daily_vwap_price=Decimal("103.5"),
            now_utc=t0,
        )
        await anom_repo.save_anomaly(anom_mr, passed_gate2=True)
        ord_mr = await engine.evaluate_and_size(anom_mr, _make_verif("mr-long", prob=0.65), now_utc=t0)
        assert ord_mr is not None
        assert ord_mr.take_profit_price == Decimal("103.5")
        opened = await pmgr.execute_approved_order(ord_mr, verification=_make_verif("mr-long"), now_utc=t0)

        # Stage 1 (+0.85R = 102.04) -> SL moves to 100 + max(0.15*2.4, 20 bps) = 100.36
        await pmgr.reconcile_open_positions({"AVAX": Decimal("102.04")}, now_utc=t0 + timedelta(minutes=10))
        t1 = await trade_repo.get_trade(opened.order_id)
        assert t1 is not None and t1.ratchet_stage == 1 and t1.stop_loss_price == Decimal("100.36")

        # Stage 2 (+1.25R = 103.00) -> SL moves to 100 + 0.65*2.4 = 101.56
        await pmgr.reconcile_open_positions({"AVAX": Decimal("103.00")}, now_utc=t0 + timedelta(minutes=20))
        t2 = await trade_repo.get_trade(opened.order_id)
        assert t2 is not None and t2.ratchet_stage == 2 and t2.stop_loss_price == Decimal("101.56")

        # Pullback to 101.50 -> CLOSED_TP_TRAIL
        closed = await pmgr.reconcile_open_positions({"AVAX": Decimal("101.50")}, now_utc=t0 + timedelta(minutes=30))
        assert len(closed) == 1
        assert closed[0].status == OrderStatus.CLOSED_TP_TRAIL
        assert closed[0].close_reason == "TRAILING_PROFIT_LOCK_HIT"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v212_closed_be_brier_cb_exclusion_and_dashboard_accounting(
    tmp_path: Path,
) -> None:
    """
    Verifies:
    1. Stage 1 stop-out closes as CLOSED_BE ('TRAILING_BE_HIT'), leaves brier_tracking
       actual_outcome=None / brier_score_component=None, and is excluded from Gate 3 Rule 1
       consecutive-loss Circuit Breaker streak.
    2. Read-only dashboard API counts CLOSED_TP_TRAIL as Win, excludes CLOSED_BE from Win Rate
       denominator (W / L / BE), and exposes ratchet_stage / initial_stop_loss_price / runner_peak_price.
    """
    db_file = tmp_path / "v212_be_dashboard.db"
    events_file = tmp_path / "events.jsonl"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            SQLITE_DB_PATH=str(db_file),
            PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        )
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        brier_repo = BrierRepository(client)
        await ledger_repo.initialize_ledger(Decimal("100.00"))

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("100.00"),
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            brier_repo=brier_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )
        t0 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)

        # Open SOL, advance to Stage 1 (+1.00R = 102.40 -> SL 100.36), then stop out at 100.36 -> CLOSED_BE
        anom1 = _make_hl_anomaly("be-1", symbol="SOL", price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0)
        await anom_repo.save_anomaly(anom1, passed_gate2=True)
        ord1 = await engine.evaluate_and_size(anom1, _make_verif("be-1", prob=0.70), now_utc=t0)
        assert ord1 is not None
        tr1 = await pmgr.execute_approved_order(ord1, verification=_make_verif("be-1", prob=0.70), now_utc=t0)

        await pmgr.reconcile_open_positions({"SOL": Decimal("102.40")}, now_utc=t0 + timedelta(minutes=5))
        closed_be = await pmgr.reconcile_open_positions({"SOL": Decimal("100.36")}, now_utc=t0 + timedelta(minutes=10))
        assert len(closed_be) == 1
        assert closed_be[0].status == OrderStatus.CLOSED_BE
        assert closed_be[0].close_reason == "TRAILING_BE_HIT"

        # CRITICAL: Brier must NOT have resolved CLOSED_BE (actual_outcome=None, brier_score_component=None)
        conn = await client.get_connection()
        cur = await conn.execute(
            "SELECT actual_outcome, brier_score_component FROM brier_tracking WHERE prediction_id = ?",
            (f"brier-{tr1.order_id}",),
        )
        b_row = await cur.fetchone()
        await cur.close()
        assert b_row is not None
        assert b_row["actual_outcome"] is None
        assert b_row["brier_score_component"] is None
        assert await brier_repo.get_mean_brier_score() is None

        # CRITICAL: 3 CLOSED_BE rows (even with negative slippage PnL < -0.2% equity) MUST NOT trigger CB!
        for i in range(3):
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"be-neg-{i}",
                    anomaly_id="be-1",
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id="SOL",
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.CLOSED_BE,
                    entry_price=Decimal("100.0"),
                    exit_price=Decimal("99.5"),
                    stop_loss_price=Decimal("100.48"),
                    initial_stop_loss_price=Decimal("95.2"),
                    take_profit_price=Decimal("119.2"),
                    position_size_usd=Decimal("40.0"),
                    position_size_units=Decimal("0.40"),
                    realized_pnl_usd=Decimal("-0.35"),
                    close_reason="TRAILING_BE_HIT",
                    ratchet_stage=1,
                    opened_at_utc=t0 + timedelta(minutes=15 + i * 2),
                    closed_at_utc=t0 + timedelta(minutes=16 + i * 2),
                )
            )
        cb_be = await engine.check_circuit_breaker(now_utc=t0 + timedelta(minutes=25))
        assert cb_be.is_active is False
        assert cb_be.consecutive_losses == 0

        # Add 1 CLOSED_TP_TRAIL (Win), 1 CLOSED_SL (Loss), and 1 OPEN Stage-3 runner for Dashboard snapshot test
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="trail-win-1",
                anomaly_id="be-1",
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="ETH",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.CLOSED_TP_TRAIL,
                entry_price=Decimal("3000.0"),
                exit_price=Decimal("3150.0"),
                stop_loss_price=Decimal("3150.0"),
                initial_stop_loss_price=Decimal("2900.0"),
                take_profit_price=Decimal("3400.0"),
                position_size_usd=Decimal("30.0"),
                position_size_units=Decimal("0.01"),
                realized_pnl_usd=Decimal("1.50"),
                close_reason="TRAILING_PROFIT_LOCK_HIT",
                ratchet_stage=3,
                opened_at_utc=t0 + timedelta(minutes=30),
                closed_at_utc=t0 + timedelta(minutes=40),
            )
        )
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="loss-sl-1",
                anomaly_id="be-1",
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="ARB",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.CLOSED_SL,
                entry_price=Decimal("1.00"),
                exit_price=Decimal("0.95"),
                stop_loss_price=Decimal("0.95"),
                initial_stop_loss_price=Decimal("0.95"),
                take_profit_price=Decimal("1.20"),
                position_size_usd=Decimal("20.0"),
                position_size_units=Decimal("20.0"),
                realized_pnl_usd=Decimal("-1.00"),
                close_reason="STOP_LOSS_HIT",
                ratchet_stage=0,
                opened_at_utc=t0 + timedelta(minutes=45),
                closed_at_utc=t0 + timedelta(minutes=50),
            )
        )
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="open-runner-1",
                anomaly_id="be-1",
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="HYPE",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.OPEN,
                entry_price=Decimal("20.00"),
                stop_loss_price=Decimal("22.00"),
                initial_stop_loss_price=Decimal("19.00"),
                take_profit_price=Decimal("24.00"),
                position_size_usd=Decimal("40.0"),
                position_size_units=Decimal("2.0"),
                margin_locked_usd=Decimal("20.0"),
                trailing_be_activated=True,
                ratchet_stage=3,
                runner_peak_price=Decimal("22.50"),
                opened_at_utc=t0 + timedelta(minutes=55),
            )
        )
    finally:
        await client.close()

    # Verify read-only dashboard snapshot: 1 Win (CLOSED_TP_TRAIL), 1 Loss (CLOSED_SL), 4 BE -> WR = 50.0% (NOT 1/6!)
    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(events_file),
        access_token="",
        cors_origins=[],
    )
    app = create_app(config=cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http_client:
        resp = await http_client.get("/api/v1/snapshot")
        assert resp.status_code == 200
        snap = resp.json()

    summary = snap["summary"]
    assert summary["max_concurrent_positions"] == 5
    assert summary["ai_calls_24h_cap"] == 40
    assert summary["total_closed_trades"] == 6
    assert summary["wins"] == 1
    assert summary["losses"] == 1
    assert summary["breakevens"] == 4
    assert summary["win_rate_pct"] == pytest.approx(50.0)

    assert len(snap["open_positions"]) == 1
    pos = snap["open_positions"][0]
    assert pos["symbol"] == "HYPE"
    assert pos["stop_loss_price"] == pytest.approx(22.0)
    assert pos["initial_stop_loss_price"] == pytest.approx(19.0)
    assert pos["ratchet_stage"] == 3
    assert pos["runner_peak_price"] == pytest.approx(22.5)


def test_v212_gate2_and_gate3_ev_strictly_anchored_to_2r() -> None:
    """
    Verifies Gate 2 AND Gate 3 EV math stays strictly anchored to TP_SL_RATIO=2.0
    even though Engine A orders set protective TP ceiling at RUNNER_MAX_TP_R=4.0.
    """
    anom = _make_hl_anomaly("ev-anchor-1", symbol="SOL", price=Decimal("100.0"), atr_14=Decimal("1.0"))
    cat = CatalystExtractionDTO(
        catalyst_found=False,
        primary_catalyst_summary="Clean breakout",
        earliest_post_timestamp_utc="",
        age_in_minutes=0,
        verifiable_source_urls=[],
        is_recycled_or_old_news=False,
        is_hazard_or_trap=False,
    )
    # p=0.55 at 2.0R net of 0.07R friction: 0.55*(2.0-0.07) - 0.45*1.07 = 1.0615 - 0.4815 = 0.5800
    dec = GeminiDecisionOutputDTO(
        is_fresh_and_verifiable_prob=0.50,
        is_bull_trap_or_manipulation_prob=0.10,
        win_probability=0.55,
        thesis_quality_score=70.0,
    )
    verdict = Gate2AIVerifier.score_gemini_decision(anom, cat, dec, tp_sl_ratio=2.0)
    assert verdict.ev_r == pytest.approx(0.5800, abs=1e-4)

    # Gate 3 MUST reject p_win=0.30 (0.30*2.0 - 0.70 = -0.10 <= 0) even with RUNNER_MAX_TP_R=4.0!
    engine = Gate3RiskEngine(tp_sl_ratio=Decimal("2.0"), runner_max_tp_r=Decimal("4.0"))
    low_p_verif = _make_verif("ev-anchor-1", prob=0.30)
    assert engine.size_hyperliquid_order(anom, low_p_verif, Decimal("1000.0")) is None

    # Passing p_win=0.55 -> TP ceiling at 4.0R (109.6), EV ratio anchored at 2.0R (0.55*2.0 - 0.45 = 0.65)
    order = engine.size_hyperliquid_order(anom, verdict, Decimal("1000.0"))
    assert order is not None
    assert order.take_profit_price == Decimal("109.6")
    assert order.expected_value_ratio == pytest.approx(0.65, abs=1e-4)


@pytest.mark.asyncio
async def test_v212_five_slot_beast_capacity_without_margin_starvation(
    tmp_path: Path,
) -> None:
    """
    Verifies 5 concurrent open positions (3 HL + 2 PM) on $100 equity without margin
    starvation under MAX_CONCURRENT_OPEN_POSITIONS=5 and MAX_MARGIN_ALLOCATION_PER_TRADE_PCT=0.25,
    and verifies the 6th position is blocked.
    """
    db_file = tmp_path / "v212_5slots.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            ENABLE_POLYMARKET=True,
            SQLITE_DB_PATH=str(db_file),
            PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        )
        assert settings.max_concurrent_open_positions == 5
        assert settings.max_margin_allocation_per_trade_pct == Decimal("0.25")
        assert settings.max_gate2_calls_per_scan == 3
        assert settings.max_hourly_ai_calls == 4
        assert settings.max_daily_ai_calls == 40

        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        await ledger_repo.initialize_ledger(Decimal("100.00"))

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("100.00"),
            enable_polymarket=True,
            max_margin_allocation_per_trade_pct=settings.max_margin_allocation_per_trade_pct,
            max_concurrent_open_positions=settings.max_concurrent_open_positions,
            max_portfolio_open_risk_pct=Decimal("0.15"),
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )
        t0 = datetime(2026, 12, 10, 11, 0, 0, tzinfo=timezone.utc)

        # Open 3 concurrent Hyperliquid positions (each uses <= 25% margin = $25 -> fits inside 70% HL cap = $70!)
        for idx, sym in enumerate(("BTC", "ETH", "SOL")):
            a = _make_hl_anomaly(
                f"hl-5s-{idx}",
                symbol=sym,
                price=Decimal("100.0"),
                atr_14=Decimal("1.0"),  # Tight ATR hits 25% margin cap ($50 notional / $25 margin)
                now_utc=t0 + timedelta(seconds=idx),
            )
            await anom_repo.save_anomaly(a, passed_gate2=True)
            allowed = await pmgr.filter_anomalies_pre_gate2([a], risk_engine=engine, now_utc=t0 + timedelta(seconds=idx))
            assert len(allowed) == 1
            order = await engine.evaluate_and_size(a, _make_verif(a.anomaly_id, prob=0.70), now_utc=t0 + timedelta(seconds=idx))
            assert order is not None
            await pmgr.execute_approved_order(order, now_utc=t0 + timedelta(seconds=idx))

        # Open 2 concurrent Polymarket positions with distinct themes (fits inside 30% PM cap = $30!)
        pm_specs = [
            ("pm-5s-1", "mkt-btc-up", "Will Bitcoin close above $110k?"),
            ("pm-5s-2", "mkt-fed-cut", "Will the Fed cut rates at FOMC?"),
        ]
        for idx, (aid, mid, q) in enumerate(pm_specs):
            pma = _make_pm_anomaly(aid, market_id=mid, question=q, price=Decimal("0.45"), now_utc=t0 + timedelta(minutes=1, seconds=idx))
            await anom_repo.save_anomaly(pma, passed_gate2=True)
            allowed = await pmgr.filter_anomalies_pre_gate2([pma], risk_engine=engine, now_utc=t0 + timedelta(minutes=1, seconds=idx))
            assert len(allowed) == 1
            order = await engine.evaluate_and_size(pma, _make_verif(aid, prob=0.75), now_utc=t0 + timedelta(minutes=1, seconds=idx))
            assert order is not None
            await pmgr.execute_approved_order(order, now_utc=t0 + timedelta(minutes=1, seconds=idx))

        open_trades = await trade_repo.list_open_trades()
        assert len(open_trades) == 5

        # 6th position MUST be blocked by both Pre-Gate-2 Shield and Gate 3
        sixth = _make_pm_anomaly("pm-5s-6", market_id="mkt-eth-6", question="Will Ethereum reach $5k?", price=Decimal("0.40"), now_utc=t0 + timedelta(minutes=2))
        assert await pmgr.filter_anomalies_pre_gate2([sixth], risk_engine=engine, now_utc=t0 + timedelta(minutes=2)) == []
        assert await engine.evaluate_and_size(sixth, _make_verif("pm-5s-6", prob=0.70), now_utc=t0 + timedelta(minutes=2)) is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v212_polymarket_risk_sizing_sanity_floor_and_same_theme_lock(
    tmp_path: Path,
) -> None:
    """
    Verifies all 3 surgical Polymarket risk hygiene guards:
    1. Risk-based sizing: preserves wide -75% binary SL (0.25 * entry), caps stake at
       min(quarter_kelly, 2% equity / sl_distance_pct, 3% equity), respects 5-share floor.
    2. Pre-Gate-2 ($0 AI cost) and Gate 3 light entry (> 0.65) and R:R (< 0.40) sanity floor.
    3. Same-Theme Polymarket Lock: max 1 active PM position per macro_theme (blocks 2nd BTC
       PM bet, allows ETH PM bet, and NEVER restricts Hyperliquid BTC positions).
    """
    db_file = tmp_path / "v212_pm_hygiene.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            ENABLE_POLYMARKET=True,
            SQLITE_DB_PATH=str(db_file),
            PAPER_INITIAL_EQUITY_USD=Decimal("1000.00"),
        )
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        await ledger_repo.initialize_ledger(Decimal("1000.00"))

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            starting_daily_equity_usd=Decimal("1000.00"),
            enable_polymarket=True,
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )
        t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

        # Theme normalization check
        assert extract_polymarket_macro_theme("Will BTC dip below $85k today?", "m1") == "BTC"
        assert extract_polymarket_macro_theme("Will Bitcoin reach $120k?", "m2") == "BTC"
        assert extract_polymarket_macro_theme("Will Fed cut rates at FOMC?", "m3") == "MACRO_FED"
        assert extract_polymarket_macro_theme("Will unusual niche event happen?", "custom-slug-42") == "MKT_CUSTOM_SLUG_42"

        # 1. Pre-Gate-2 Entry > 0.65 rejected at $0 AI cost
        expensive_pm = _make_pm_anomaly("pm-exp", market_id="mkt-exp", question="Will SOL hit $300?", price=Decimal("0.68"), now_utc=t0)
        assert await pmgr.filter_anomalies_pre_gate2([expensive_pm], risk_engine=engine, now_utc=t0) == []
        assert await engine.evaluate_and_size(expensive_pm, _make_verif("pm-exp", prob=0.85), now_utc=t0) is None

        # 2. Pre-Gate-2 Implied R:R < 0.40 rejected even if PM_MAX_ENTRY_PRICE were raised
        ok_rr, reason_rr = Gate3RiskEngine.check_polymarket_entry_and_rr_sanity(
            entry_price=Decimal("0.78"),
            max_entry_price=Decimal("0.90"),
            min_rr_ratio=Decimal("0.40"),
        )
        assert ok_rr is False
        assert "PM_MIN_RR_RATIO" in reason_rr

        # 3. Risk-based sizing on $1000 equity: entry=0.50, wide SL=0.12 (-76%), 2% risk=$20 -> max stake=$26.31 <= 3% ($30)
        btc_pm_1 = _make_pm_anomaly("pm-btc-1", market_id="mkt-btc-dip", question="Will BTC dip below $85k?", price=Decimal("0.50"), now_utc=t0)
        await anom_repo.save_anomaly(btc_pm_1, passed_gate2=True)
        assert len(await pmgr.filter_anomalies_pre_gate2([btc_pm_1], risk_engine=engine, now_utc=t0)) == 1
        ord_btc1 = await engine.evaluate_and_size(btc_pm_1, _make_verif("pm-btc-1", prob=0.80), now_utc=t0)
        assert ord_btc1 is not None
        assert ord_btc1.stop_loss_price == Decimal("0.12")  # wide -75% SL preserved!
        assert ord_btc1.position_size_usd <= Decimal("30.00")  # <= 3.0% equity
        assert ord_btc1.risk_amount_usd <= Decimal("20.00")  # <= 2.0% equity max SL risk
        assert ord_btc1.position_size_units >= Decimal("5.0")
        assert ord_btc1.macro_theme == "BTC"
        opened_pm = await pmgr.execute_approved_order(ord_btc1, now_utc=t0)
        assert opened_pm.macro_theme == "BTC"

        # 4. Same-Theme Polymarket Lock blocks 2nd correlated BTC Polymarket bet!
        btc_pm_2 = _make_pm_anomaly("pm-btc-2", market_id="mkt-btc-rise", question="Will Bitcoin rise above $105k?", price=Decimal("0.45"), now_utc=t0 + timedelta(minutes=1))
        assert await pmgr.filter_anomalies_pre_gate2([btc_pm_2], risk_engine=engine, now_utc=t0 + timedelta(minutes=1)) == []
        assert await engine.evaluate_and_size(btc_pm_2, _make_verif("pm-btc-2", prob=0.75), now_utc=t0 + timedelta(minutes=1)) is None

        # 5. Distinct PM theme (ETH) IS allowed AND Hyperliquid BTC perp is NOT restricted by PM BTC lock!
        eth_pm = _make_pm_anomaly("pm-eth-1", market_id="mkt-eth-up", question="Will Ethereum reach $4500?", price=Decimal("0.45"), now_utc=t0 + timedelta(minutes=2))
        assert await engine.evaluate_and_size(eth_pm, _make_verif("pm-eth-1", prob=0.75), now_utc=t0 + timedelta(minutes=2)) is not None

        hl_btc = _make_hl_anomaly("hl-btc-1", symbol="BTC", price=Decimal("95000.0"), atr_14=Decimal("1000.0"), sz_decimals=5, now_utc=t0 + timedelta(minutes=2))
        assert len(await pmgr.filter_anomalies_pre_gate2([hl_btc], risk_engine=engine, now_utc=t0 + timedelta(minutes=2))) == 1
        assert await engine.evaluate_and_size(hl_btc, _make_verif("hl-btc-1", prob=0.70), now_utc=t0 + timedelta(minutes=2)) is not None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v212_parallel_gate2_semaphore3_live_requote_honest_fill_and_spike_abort(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 4:
    1. Multiple anomalies passing Gate 1 + Pre-Gate-2 Shield execute Gate 2 concurrently via
       asyncio.gather bounded by asyncio.Semaphore(3) (max concurrency == 3, > 1 proving real parallelism)
       with atomic Cost Shield quota reservation and serialized Gate 3 + execution under _funnel_lock.
    2. Post-Gate-2 Live Re-Quote + Loose Flash-Spike Guard:
       - Moderate HL drift (+0.8% <= max(0.75 * 4.8%, 1.5%) = 3.6%) passes and produces an Honest Paper Fill
         at execution_quote_price with rebased SL/TP, persisted quote_drift_pct and total_exec_delay_ms.
       - Extreme HL flash spike (+5.0% > 3.6%) aborts with STALE_PRICE_ABORT (no trade opened).
       - Extreme PM adverse move (+0.07 > 0.05) or live > 0.65 aborts with STALE_PRICE_ABORT.
    """
    db_file = tmp_path / "v212_parallel_requote.db"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=True,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_file),
        LOGS_DIR=str(tmp_path / "logs"),
        TELEMETRY_EVENTS_PATH=str(tmp_path / "telemetry_events.jsonl"),
        DEEPSEEK_API_KEY="sk-mock-live-test",
        GEMINI_API_KEY="gem-mock-live-test",
        MAX_GATE2_CALLS_PER_SCAN=3,
    )

    live_hl_quotes: Dict[str, str] = {
        "SOL": "100.80",   # +0.80% adverse drift (within 3.6% loose guard -> HONEST FILL & REBASE)
        "ETH": "105.00",   # +5.00% extreme flash spike (> 3.6% -> STALE_PRICE_ABORT!)
        "AVAX": "99.50",   # -0.50% favorable improvement -> HONEST FILL & REBASE
    }
    live_pm_quotes: Dict[str, str] = {
        "yes-mkt-spike": "0.52",  # +0.07 > 0.05 -> STALE_PRICE_ABORT!
        "yes-mkt-ok": "0.47",     # +0.02 <= 0.05 and <= 0.65 -> HONEST FILL & REBASE
    }

    def hl_handler(request: httpx.Request) -> httpx.Response:
        universe = [
            {"name": sym, "szDecimals": 2, "maxLeverage": 20}
            for sym in live_hl_quotes
        ]
        ctxs = [
            {
                "dayNtlVlm": "50000000",
                "funding": "0.00001",
                "openInterest": "100000",
                "markPx": px,
                "midPx": px,
                "oraclePx": px,
                "prevDayPx": "100.0",
            }
            for px in live_hl_quotes.values()
        ]
        return httpx.Response(200, json=[{"universe": universe}, ctxs])

    def pm_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/midpoints"):
            return httpx.Response(200, json=live_pm_quotes)
        return httpx.Response(404)

    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(hl_handler)) as hl_http,
            httpx.AsyncClient(transport=httpx.MockTransport(pm_handler)) as pm_http,
        ):
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            orch.pm_client._client = pm_http
            orch.pm_client._external_client = True

            # Instrument Gate 2 verifier with simulated async latency to prove true parallel Semaphore(3) execution
            in_flight = 0
            peak_in_flight = 0

            async def _fake_verify(anom: MarketAnomalyDTO) -> tuple[AIVerificationResultDTO, bool]:
                nonlocal in_flight, peak_in_flight
                in_flight += 1
                peak_in_flight = max(peak_in_flight, in_flight)
                try:
                    await asyncio.sleep(0.06)
                    verif = _make_verif(anom.anomaly_id, prob=0.78, score=84)
                    await orch.verification_repo.save_verification(
                        verification=verif,
                        raw_json_response=json.dumps({"step2b_provider": "gemini-decision-1"}),
                        is_paid_call=True,
                        evaluated_at_utc=anom.timestamp_utc,
                        ai_latency_ms=60,
                    )
                    await orch.anomaly_repo.mark_passed_gate2(anom.anomaly_id, passed=True)
                    return verif, True
                finally:
                    in_flight -= 1

            orch.gate2.verify_anomaly = _fake_verify  # type: ignore[method-assign]

            t0 = datetime(2026, 12, 10, 14, 0, 0, tzinfo=timezone.utc)
            batch = [
                _make_hl_anomaly("par-sol", symbol="SOL", price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0, rvol=4.0, oi_1h=0.09),
                _make_hl_anomaly("par-eth", symbol="ETH", price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0, rvol=3.8, oi_1h=0.08),
                _make_hl_anomaly("par-avax", symbol="AVAX", price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0, rvol=3.5, oi_1h=0.07),
                _make_hl_anomaly("par-doge", symbol="DOGE", price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0, rvol=2.5, oi_1h=0.02),
            ]
            orders = await orch.process_anomalies_batch(batch)

            # Proves parallel execution bounded by Semaphore(3) (top 3 ran concurrently, 4th shielded)
            assert peak_in_flight == 3
            # ETH (+5.0% flash spike) MUST have aborted with STALE_PRICE_ABORT; SOL and AVAX filled honestly!
            opened_symbols = {o.symbol_or_market_id for o in orders}
            assert opened_symbols == {"SOL", "AVAX"}

            sol_trade = next(
                t for t in await orch.trade_repo.list_open_trades() if t.symbol_or_market_id == "SOL"
            )
            # Honest Paper Fill at 100.80 with rebased SL (100.80 - 2.40 = 98.4) and TP (100.80 + 9.60 = 110.4)
            assert sol_trade.entry_price == Decimal("100.8")
            assert sol_trade.stop_loss_price == Decimal("98.4")
            assert sol_trade.initial_stop_loss_price == Decimal("98.4")
            assert sol_trade.take_profit_price == Decimal("110.4")
            assert sol_trade.quote_drift_pct == pytest.approx(0.8, abs=0.01)
            assert sol_trade.total_exec_delay_ms is not None and sol_trade.total_exec_delay_ms >= 50

            # Polymarket flash-spike abort (+0.07 > 0.05) vs honest paper fill (+0.02 <= 0.05)
            pm_spike = _make_pm_anomaly("pm-spk", market_id="mkt-spike", question="Will XRP hit $5?", price=Decimal("0.45"), now_utc=t0 + timedelta(minutes=1))
            res_spike = await orch.process_anomaly_through_funnel(pm_spike)
            assert res_spike is None

            # Advance 2 hours so the 4/4 rolling 1h AI quota from the 3 HL + 1 PM spike calls resets
            pm_ok = _make_pm_anomaly("pm-ok", market_id="mkt-ok", question="Will Fed cut rates?", price=Decimal("0.45"), now_utc=t0 + timedelta(hours=2))
            res_ok = await orch.process_anomaly_through_funnel(pm_ok)
            assert res_ok is not None
            assert res_ok.entry_price_limit == Decimal("0.47")
            assert res_ok.stop_loss_price == Decimal("0.11")  # 0.47 * 0.25 = 0.1175 -> 0.11
            assert res_ok.quote_drift_pct == pytest.approx((0.02 / 0.45) * 100.0, abs=0.05)
    finally:
        await orch.shutdown()


@pytest.mark.asyncio
async def test_v212_backward_compatible_sqlite_migration(tmp_path: Path) -> None:
    """
    Verifies SQLiteClient.initialize() cleanly adds all 6 new v2.1.2 `trades` columns
    onto a legacy v2.1.1 database without OperationalError or data loss.
    """
    db_file = tmp_path / "legacy_v211.db"
    raw = sqlite3.connect(str(db_file))
    try:
        raw.executescript(
            """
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
            INSERT INTO trades (
                order_id, anomaly_id, venue, symbol_or_market_id, execution_mode,
                direction, status, entry_price, stop_loss_price, take_profit_price,
                position_size_usd, position_size_units, opened_at_utc
            ) VALUES (
                'leg-ord-1', 'leg-anom-1', 'HYPERLIQUID', 'SOL', 'PAPER',
                'LONG', 'OPEN', '150.0', '145.0', '160.0', '30.0', '0.20',
                '2026-12-09T12:00:00+00:00'
            );
            """
        )
        raw.commit()
    finally:
        raw.close()

    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        conn = await client.get_connection()
        cur = await conn.execute("PRAGMA table_info(trades);")
        cols = {str(r["name"]) for r in await cur.fetchall()}
        await cur.close()
        expected_v212 = {
            "initial_stop_loss_price",
            "ratchet_stage",
            "runner_peak_price",
            "macro_theme",
            "quote_drift_pct",
            "total_exec_delay_ms",
        }
        assert expected_v212.issubset(cols)

        trade_repo = TradeRepository(client)
        legacy_trade = await trade_repo.get_trade("leg-ord-1")
        assert legacy_trade is not None
        assert legacy_trade.ratchet_stage == 0
        assert legacy_trade.initial_stop_loss_price is None
    finally:
        await client.close()
