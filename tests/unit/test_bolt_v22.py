import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import time
from typing import Any, Dict, List
from fastapi.testclient import TestClient
import pytest

from dashboard.api.auth import DashboardConfig
from dashboard.api.main import create_app
from main import BoltEngineOrchestrator
from src.config.settings import Settings
from src.domain.dtos import (
    AIVerificationResultDTO,
    BrierTrackingDTO,
    BtcMacroRegimeDTO,
    CandleDTO,
    MarketAnomalyDTO,
    PolymarketCandidateDTO,
    PolymarketSnapshotDTO,
    RiskStateDTO,
    TradeRecordDTO,
)
from src.domain.enums import (
    BtcRegimeState,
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
    PolymarketSnapshotRepository,
    RiskStateRepository,
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.infrastructure.telemetry.event_bus import TelemetryEventBus
from src.use_cases.gate1_quant_filter import (
    Gate1QuantFilter,
    aggregate_1h_to_4h_candles,
    compute_btc_macro_regime,
)
from src.use_cases.gate3_risk_engine import Gate3RiskEngine
from src.use_cases.portfolio_manager import PortfolioManager


def _hl_anom(
    anomaly_id: str = "v22-hl-1",
    symbol: str = "SOL",
    price: Decimal = Decimal("100.00"),
    atr_14: Decimal = Decimal("1.50"),
    direction: SignalDirection = SignalDirection.LONG,
    strategy: StrategyType = StrategyType.MOMENTUM_BREAKOUT,
    now: datetime | None = None,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=now or datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id=symbol,
        asset_name_or_question=f"{symbol} Hyperliquid Perpetuals",
        sz_decimals=2,
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=price,
        rvol_ratio=2.8,
        oi_delta_1h_pct=0.045,
        funding_rate_hourly=0.00001,
        vwap_distance_pct=0.015,
        btc_1h_return_pct=0.005,
        atr_14=atr_14,
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=direction,
        strategy_type=strategy,
    )


def _pm_anom(
    anomaly_id: str = "v22-pm-1",
    market_id: str = "mkt-btc-40k",
    question: str = "Will Bitcoin dip to $40k before Friday?",
    price: Decimal = Decimal("0.30"),
    direction: SignalDirection = SignalDirection.BUY_YES,
    now: datetime | None = None,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=now or datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.POLYMARKET,
        symbol_or_market_id=market_id,
        asset_name_or_question=question,
        target_token_id=f"yes-{market_id}",
        no_token_id=f"no-{market_id}",
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=price,
        rvol_ratio=2.6,
        hours_to_resolution=24.0,
        market_volume_usd=Decimal("150000"),
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=direction,
        strategy_type=StrategyType.POLY_EVENT_SNIPER,
    )


def _verif(
    anomaly_id: str = "v22-hl-1",
    prob: float = 0.65,
    score: int = 80,
    tier: str = "TIER_2_FULL",
    mult: Decimal = Decimal("1.00"),
) -> AIVerificationResultDTO:
    return AIVerificationResultDTO(
        anomaly_id=anomaly_id,
        primary_catalyst_summary="Verified institutional flow catalyst",
        source_timestamps_verified=True,
        bull_thesis_score=84,
        red_team_flaws_detected=[],
        red_team_veto=False,
        red_team_penalty=4,
        estimated_win_probability=prob,
        final_confidence_score=score,
        ev_r=0.95,
        conviction_tier=tier,
        risk_multiplier=mult,
    )


@pytest.mark.asyncio
async def test_v22_hard_risk_caps_and_self_calibrating_tier3_unlock(tmp_path: Path) -> None:
    """
    BOLT v2.2 Section 1.1:
    - TIER_1_HALF capped strictly at 1.00% equity, TIER_2_FULL at 1.50%.
    - TIER_3_HIGH stays locked at 1.50% (1.00x) when closed_trades < 20 OR mean Brier >= 0.22.
    - TIER_3_HIGH auto-unlocks 1.875% (1.25x) ONLY when closed_trades >= 20 AND mean Brier < 0.22.
    """
    engine = Gate3RiskEngine()
    anom = _hl_anom(price=Decimal("100.00"), atr_14=Decimal("1.50"))  # SL dist = 3.60%
    equity = Decimal("1000.00")

    v_t1 = _verif(tier="TIER_1_HALF", mult=Decimal("0.50"))
    v_t2 = _verif(tier="TIER_2_FULL", mult=Decimal("1.00"))
    v_t3 = _verif(tier="TIER_3_HIGH", mult=Decimal("1.25"))

    o1 = engine.size_hyperliquid_order(anom, v_t1, equity)
    o2 = engine.size_hyperliquid_order(anom, v_t2, equity)
    o3_few_trades = engine.size_hyperliquid_order(
        anom, v_t3, equity, closed_trades_count=19, rolling_mean_brier=0.15
    )
    o3_bad_brier = engine.size_hyperliquid_order(
        anom, v_t3, equity, closed_trades_count=25, rolling_mean_brier=0.22
    )
    o3_unlocked = engine.size_hyperliquid_order(
        anom, v_t3, equity, closed_trades_count=20, rolling_mean_brier=0.19
    )

    assert o1 is not None and o1.risk_amount_usd <= Decimal("10.00")
    assert o2 is not None and o2.risk_amount_usd <= Decimal("15.00")
    assert o3_few_trades is not None and o3_few_trades.risk_amount_usd == o2.risk_amount_usd
    assert o3_few_trades.risk_multiplier == Decimal("1.00")
    assert o3_bad_brier is not None and o3_bad_brier.risk_amount_usd == o2.risk_amount_usd
    assert o3_bad_brier.risk_multiplier == Decimal("1.00")
    assert o3_unlocked is not None
    assert o3_unlocked.risk_multiplier == Decimal("1.25")
    assert Decimal("18.00") <= o3_unlocked.risk_amount_usd <= Decimal("18.75")

    # End-to-end DB check via evaluate_and_size reading live closed_trades + brier_tracking
    client = SQLiteClient(str(tmp_path / "tier3_unlock.db"))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        brier_repo = BrierRepository(client)
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("1000.00"), now_utc=now)
        await anom_repo.save_anomaly(anom, passed_gate2=True)

        # Seed 20 closed trades + well-calibrated Brier scores (predicted 0.70, actual 1 -> 0.09 < 0.22)
        for i in range(20):
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"hist-{i}",
                    anomaly_id=anom.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id="BTC",
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.CLOSED_TP,
                    entry_price=Decimal("100.00"),
                    exit_price=Decimal("107.20"),
                    stop_loss_price=Decimal("96.40"),
                    take_profit_price=Decimal("107.20"),
                    position_size_usd=Decimal("100.00"),
                    position_size_units=Decimal("1.00"),
                    realized_pnl_usd=Decimal("7.00"),
                    opened_at_utc=now - timedelta(days=5, minutes=i),
                    closed_at_utc=now - timedelta(days=4, minutes=i),
                )
            )
            await brier_repo.record_prediction(
                BrierTrackingDTO(
                    prediction_id=f"brier-hist-{i}",
                    anomaly_id=anom.anomaly_id,
                    predicted_prob=0.70,
                    recorded_at_utc=now - timedelta(days=5, minutes=i),
                )
            )
            await brier_repo.resolve_prediction(f"brier-hist-{i}", actual_outcome=1)

        db_engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            brier_repo=brier_repo,
            starting_daily_equity_usd=Decimal("1000.00"),
        )
        unlocked_db_order = await db_engine.evaluate_and_size(anom, v_t3, now_utc=now)
        assert unlocked_db_order is not None
        assert unlocked_db_order.risk_multiplier == Decimal("1.25")
        assert Decimal("18.00") <= unlocked_db_order.risk_amount_usd <= Decimal("18.75")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v22_hl_volatility_cliff_guard_and_portfolio_open_risk_cap(tmp_path: Path) -> None:
    """
    BOLT v2.2 Section 1.1:
    - HL_MAX_SL_DISTANCE_PCT (4.0%) rejects extreme ATR wicks pre-Gate-2 ($0 AI cost) & Gate 3.
    - MAX_PORTFOLIO_OPEN_RISK_PCT (4.5%): down-scales cleanly when remaining room >= 0.75%,
      drops with PORTFOLIO_RISK_CAP_REACHED when remaining room < 0.75%.
    """
    client = SQLiteClient(str(tmp_path / "risk_cap.db"))
    await client.initialize()
    tel_file = tmp_path / "tel_risk.jsonl"
    tel_bus = TelemetryEventBus(str(tel_file))
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)

        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            SQLITE_DB_PATH=str(tmp_path / "risk_cap.db"),
            HL_MAX_SL_DISTANCE_PCT=Decimal("0.040"),
            MAX_PORTFOLIO_OPEN_RISK_PCT=Decimal("0.045"),
        )
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("100.00"),
            hl_max_sl_distance_pct=Decimal("0.040"),
            max_portfolio_open_risk_pct=Decimal("0.045"),
            telemetry_bus=tel_bus,
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
            telemetry_bus=tel_bus,
        )

        # 1. Wide ATR stop (2.4 * 2.0 / 100 = 4.80% > 4.00%) rejected pre-Gate-2 AND Gate 3
        wide_anom = _hl_anom("wide-1", symbol="HYPE", price=Decimal("100.00"), atr_14=Decimal("2.00"), now=now)
        assert await pmgr.filter_anomalies_pre_gate2([wide_anom], risk_engine=engine, now_utc=now) == []
        assert await engine.evaluate_and_size(wide_anom, _verif("wide-1"), now_utc=now) is None
        assert engine.last_rejection_code == "WIDE_SL"

        # 2. Seed open position with $3.50 open risk (remaining room = $1.00 >= $0.75 -> scale down!)
        base_open = _hl_anom("open-btc", symbol="BTC", price=Decimal("100.00"), atr_14=Decimal("1.50"), now=now)
        await anom_repo.save_anomaly(base_open, passed_gate2=True)
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-open-350",
                anomaly_id=base_open.anomaly_id,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="BTC",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.SHORT,
                status=OrderStatus.OPEN,
                entry_price=Decimal("100.00"),
                stop_loss_price=Decimal("103.50"),
                initial_stop_loss_price=Decimal("103.50"),
                take_profit_price=Decimal("93.00"),
                position_size_usd=Decimal("100.00"),
                position_size_units=Decimal("1.00"),
                margin_locked_usd=Decimal("20.00"),
                opened_at_utc=now,
            )
        )
        # New LONG ETH with 2.4% SL (atr=1.0) wants $1.50 risk, but scales cleanly to <= $1.00!
        eth_anom = _hl_anom("eth-scale", symbol="ETH", price=Decimal("100.00"), atr_14=Decimal("1.00"), now=now)
        scaled_ord = await engine.evaluate_and_size(eth_anom, _verif("eth-scale"), now_utc=now)
        assert scaled_ord is not None
        assert Decimal("0.75") <= scaled_ord.risk_amount_usd <= Decimal("1.00")

        # 3. Push open risk to $4.00 (remaining room = $0.50 < $0.75 -> PORTFOLIO_RISK_CAP_REACHED!)
        await trade_repo.update_stop_loss("ord-open-350", Decimal("104.00"), trailing_be_activated=False)
        blocked_ord = await engine.evaluate_and_size(eth_anom, _verif("eth-scale"), now_utc=now)
        assert blocked_ord is None
        assert engine.last_rejection_code == "RISK_CAP"
        assert "PORTFOLIO_RISK_CAP_REACHED" in engine.last_rejection_reason
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v22_stepped_ratchet_sl_monotonicity_and_closed_be_tp_trail_brier_hygiene(
    tmp_path: Path,
) -> None:
    """
    BOLT v2.2 Section 1.2:
    - Engine A: >= 1.25R -> entry +/- 0.10R (stage 1); >= 1.60R -> entry +/- 0.80R (stage 2).
    - Engine B: >= 1.00R -> entry +/- 0.10R (stage 1); >= 1.35R -> entry +/- 0.65R (stage 2).
    - Strict monotonicity (pullback never widens SL).
    - Step 1 SL hit -> CLOSED_BE (TRAILING_BE_HIT) excluded from Brier penalty & win rate!
    - Step 2 SL hit -> CLOSED_TP_TRAIL (TRAILING_PROFIT_LOCK_HIT) resolved as win (outcome=1)!
    """
    # Unit math check for Engine B SHORT
    mr_s1 = Gate3RiskEngine.compute_stepped_ratchet_stop(
        entry_price=Decimal("100.00"),
        current_price=Decimal("96.40"),  # +1.00R favorable for SHORT (init R = 3.60)
        current_stop_loss=Decimal("103.60"),
        initial_r_distance=Decimal("3.60"),
        direction=SignalDirection.SHORT,
        strategy_type=StrategyType.MEAN_REVERSION_SQUEEZE,
        current_ratchet_stage=0,
        sz_decimals=2,
    )
    assert mr_s1 == (Decimal("99.64"), 1)
    mr_s2 = Gate3RiskEngine.compute_stepped_ratchet_stop(
        entry_price=Decimal("100.00"),
        current_price=Decimal("95.14"),  # +1.35R favorable (4.86 / 3.60 = 1.35)
        current_stop_loss=Decimal("99.64"),
        initial_r_distance=Decimal("3.60"),
        direction=SignalDirection.SHORT,
        strategy_type=StrategyType.MEAN_REVERSION_SQUEEZE,
        current_ratchet_stage=1,
        sz_decimals=2,
    )
    assert mr_s2 == (Decimal("97.66"), 2)  # 100.00 - 0.65 * 3.60 = 97.66
    # Strict monotonicity: already at stage 2 -> never moves again or widens
    assert (
        Gate3RiskEngine.compute_stepped_ratchet_stop(
            entry_price=Decimal("100.00"),
            current_price=Decimal("98.50"),
            current_stop_loss=Decimal("97.66"),
            initial_r_distance=Decimal("3.60"),
            direction=SignalDirection.SHORT,
            strategy_type=StrategyType.MEAN_REVERSION_SQUEEZE,
            current_ratchet_stage=2,
            sz_decimals=2,
        )
        is None
    )

    # Full SQLite + PortfolioManager lifecycle for BOTH CLOSED_BE (Step 1) & CLOSED_TP_TRAIL (Step 2)
    client = SQLiteClient(str(tmp_path / "ratchet_lifecycle.db"))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        brier_repo = BrierRepository(client)
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            SQLITE_DB_PATH=str(tmp_path / "ratchet_lifecycle.db"),
            PARTIAL_TP_MIN_NOTIONAL_USD=Decimal("999.00"),
        )
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            brier_repo=brier_repo,
            starting_daily_equity_usd=Decimal("100.00"),
            partial_tp_min_notional_usd=Decimal("999.00"),
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            brier_repo=brier_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )

        # Trade 1: Engine A LONG hits Step 1 (+1.25R = $104.50 -> SL $100.36), then stops out -> CLOSED_BE
        a1 = _hl_anom("ratchet-be", symbol="SOL", price=Decimal("100.00"), atr_14=Decimal("1.50"), now=now)
        v1 = _verif("ratchet-be", prob=0.70)
        await anom_repo.save_anomaly(a1, passed_gate2=True)
        o1 = await engine.evaluate_and_size(a1, v1, now_utc=now)
        assert o1 is not None
        t1 = await pmgr.execute_approved_order(o1, verification=v1, now_utc=now)
        assert t1.initial_stop_loss_price == Decimal("96.4")
        assert t1.ratchet_stage == 0

        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("104.60")}, now_utc=now + timedelta(minutes=10)
        )
        t1_s1 = await trade_repo.get_trade(t1.order_id)
        assert t1_s1 is not None and t1_s1.ratchet_stage == 1
        assert t1_s1.stop_loss_price == Decimal("100.36")

        # Pullback to $102.00 must NOT widen SL
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("102.00")}, now_utc=now + timedelta(minutes=12)
        )
        t1_hold = await trade_repo.get_trade(t1.order_id)
        assert t1_hold is not None and t1_hold.stop_loss_price == Decimal("100.36")

        # Stop hit at $100.36 -> CLOSED_BE, excluded from Brier penalty!
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("100.36")}, now_utc=now + timedelta(minutes=15)
        )
        t1_closed = await trade_repo.get_trade(t1.order_id)
        assert t1_closed is not None
        assert t1_closed.status == OrderStatus.CLOSED_BE
        assert t1_closed.close_reason == "TRAILING_BE_HIT"
        assert t1_closed.realized_pnl_usd >= Decimal("0")
        assert await brier_repo.get_mean_brier_score() is None  # Neutral BE excluded from Brier!

        # Trade 2: Engine A LONG hits Step 2 (+1.60R = $105.76 -> SL $102.88), then stops out -> CLOSED_TP_TRAIL
        a2 = _hl_anom("ratchet-trail", symbol="ETH", price=Decimal("100.00"), atr_14=Decimal("1.50"), now=now)
        v2 = _verif("ratchet-trail", prob=0.70)
        await anom_repo.save_anomaly(a2, passed_gate2=True)
        o2 = await engine.evaluate_and_size(a2, v2, now_utc=now + timedelta(minutes=20))
        assert o2 is not None
        t2 = await pmgr.execute_approved_order(o2, verification=v2, now_utc=now + timedelta(minutes=20))

        await pmgr.reconcile_open_positions(
            live_prices={"ETH": Decimal("105.80")}, now_utc=now + timedelta(minutes=25)
        )
        t2_s2 = await trade_repo.get_trade(t2.order_id)
        assert t2_s2 is not None and t2_s2.ratchet_stage == 2
        assert t2_s2.stop_loss_price == Decimal("102.88")

        await pmgr.reconcile_open_positions(
            live_prices={"ETH": Decimal("102.88")}, now_utc=now + timedelta(minutes=30)
        )
        t2_closed = await trade_repo.get_trade(t2.order_id)
        assert t2_closed is not None
        assert t2_closed.status == OrderStatus.CLOSED_TP_TRAIL
        assert t2_closed.close_reason == "TRAILING_PROFIT_LOCK_HIT"
        assert t2_closed.realized_pnl_usd > Decimal("0")
        # Brier resolved as actual_outcome = 1 -> (0.70 - 1.0)^2 = 0.09!
        mean_brier = await brier_repo.get_mean_brier_score()
        assert mean_brier == pytest.approx(0.09, abs=0.0001)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v22_polymarket_guardrails_rr_max_entry_esports_stale_cooldown_and_corr_lock(
    tmp_path: Path,
) -> None:
    """
    BOLT v2.2 Section 1.3:
    1. PM_MAX_ENTRY_PRICE (0.58) & PM_MIN_RR_RATIO (0.45) reject suicidal 0.65->0.74 bets
       while preserving asymmetric 0.275->0.576 winners.
    2. Risk-based Polymarket sizing preserves wide -75% binary SL with max SL loss <= $1.50-$2.00.
    3. eSports/sports/pop-culture blacklist filters Counter-Strike, CS2, BO3, mention, etc.
    4. Adaptive 240m cooldown on step2a-short-circuit rejections vs 90m normal cooldown.
    5. Cross-Venue Macro Theme Correlation Lock blocks twin BTC PM bets (Rule A) and 3rd
       same-direction crypto bet across HL+PM (Rule B).
    """
    gate1 = Gate1QuantFilter()
    for bad_q in (
        "Counter-Strike 2: FaZe vs NAVI (BO3)",
        "Will CS2 Major finals go to BO5?",
        "Will Elon Musk mention Dogecoin in a tweet?",
        "Will Lakers win the NBA Finals?",
        "Premier League: Arsenal vs Chelsea",
    ):
        assert gate1.is_polymarket_noise(bad_q) is True
    assert gate1.is_polymarket_noise("Will Bitcoin dip to $40k before Friday?") is False
    assert gate1.is_polymarket_noise("Will the Fed cut interest rates by 25 bps?") is False

    client = SQLiteClient(str(tmp_path / "pm_v22.db"))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        verif_repo = AIVerificationRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)

        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            SQLITE_DB_PATH=str(tmp_path / "pm_v22.db"),
            ENABLE_POLYMARKET=True,
        )
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("100.00"),
            max_concurrent_open_positions=4,
            max_same_direction_positions=2,
            enable_polymarket=True,
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
            verification_repo=verif_repo,
        )

        # 1. Pre-Gate-2 Max Entry Price Cap (0.65 > 0.58)
        pm_expensive = _pm_anom("pm-exp", market_id="mkt-exp", price=Decimal("0.65"), now=now)
        assert await pmgr.filter_anomalies_pre_gate2([pm_expensive], risk_engine=engine, now_utc=now) == []

        # 2. Gate-3 Min R:R Floor (< 0.45 rejected; 0.28 -> 0.54 approved with wide -75% SL & capped risk!)
        pm_low_rr = _pm_anom("pm-lowrr", market_id="mkt-lowrr", price=Decimal("0.50"), now=now)
        assert engine.size_polymarket_order(pm_low_rr, _verif("pm-lowrr", prob=0.62), Decimal("100.00")) is None
        assert engine.last_rejection_code == "PM_MIN_RR"

        pm_asym = _pm_anom(
            "pm-btc-40k",
            market_id="mkt-btc-40k",
            question="Will Bitcoin dip to $40k before Friday?",
            price=Decimal("0.28"),
            now=now,
        )
        ord_btc_40k = await engine.evaluate_and_size(pm_asym, _verif("pm-btc-40k", prob=0.58), now_utc=now)
        assert ord_btc_40k is not None
        assert ord_btc_40k.stop_loss_price == Decimal("0.07")  # Wide -75% SL preserved!
        assert ord_btc_40k.risk_amount_usd <= Decimal("2.00")
        assert ord_btc_40k.position_size_usd <= Decimal("3.00")
        assert ord_btc_40k.macro_theme == "BTC:BEAR"

        # Open the BTC $40k bearish PM bet
        await anom_repo.save_anomaly(pm_asym, passed_gate2=True)
        await pmgr.execute_approved_order(ord_btc_40k, verification=_verif("pm-btc-40k", prob=0.58), now_utc=now)

        # 3. Rule A (Polymarket Theme Lock): Twin BTC PM bet ("dip to $39k") MUST be blocked with CORR_LOCK!
        pm_btc_39k = _pm_anom(
            "pm-btc-39k",
            market_id="mkt-btc-39k",
            question="Will Bitcoin dip to $39k before Friday?",
            price=Decimal("0.25"),
            now=now,
        )
        blocked_twin = await engine.evaluate_and_size(pm_btc_39k, _verif("pm-btc-39k", prob=0.55), now_utc=now)
        assert blocked_twin is None
        assert engine.last_rejection_code == "CORR_LOCK"

        # 4. Rule B (Cross-Venue Directional Cap): Open 1 HL SHORT (now 2 bearish crypto bets: PM BTC:BEAR + HL SOL SHORT)
        hl_short_1 = _hl_anom("hl-s1", symbol="SOL", direction=SignalDirection.SHORT, now=now)
        await anom_repo.save_anomaly(hl_short_1, passed_gate2=True)
        ord_s1 = await engine.evaluate_and_size(hl_short_1, _verif("hl-s1"), now_utc=now)
        assert ord_s1 is not None
        await pmgr.execute_approved_order(ord_s1, verification=_verif("hl-s1"), now_utc=now)

        # 3rd concurrent bearish crypto bet (HL ETH SHORT) MUST be blocked by Rule B Directional Cap!
        hl_short_2 = _hl_anom("hl-s2", symbol="ETH", direction=SignalDirection.SHORT, now=now)
        blocked_3rd_bear = await engine.evaluate_and_size(hl_short_2, _verif("hl-s2"), now_utc=now)
        assert blocked_3rd_bear is None
        assert engine.last_rejection_code in ("CORR_LOCK", "DIR_CAP")

        # 5. Adaptive 240m cooldown on step2a-short-circuit vs 90m normal cooldown
        pm_stale = _pm_anom("pm-stale-0", market_id="mkt-stale-1", question="Will Fed cut rates?", price=Decimal("0.30"), now=now)
        await anom_repo.save_anomaly(pm_stale, passed_gate2=False)
        await verif_repo.save_verification(
            AIVerificationResultDTO(
                anomaly_id=pm_stale.anomaly_id,
                primary_catalyst_summary="Recycled stale news",
                source_timestamps_verified=False,
                bull_thesis_score=0,
                red_team_flaws_detected=["Stale catalyst"],
                red_team_veto=True,
                red_team_penalty=100,
                estimated_win_probability=0.0,
                final_confidence_score=0,
            ),
            raw_json_response='{"model": "step2a-short-circuit", "status": "veto"}',
            is_paid_call=True,
            evaluated_at_utc=now,
        )
        # At +150m (< 240m): STILL blocked by adaptive stale cooldown!
        pm_stale_150 = pm_stale.model_copy(
            update={"anomaly_id": "pm-stale-150", "timestamp_utc": now + timedelta(minutes=150)}
        )
        assert (
            await pmgr.filter_anomalies_pre_gate2(
                [pm_stale_150], risk_engine=engine, now_utc=now + timedelta(minutes=150)
            )
            == []
        )
        # At +245m (>= 240m): ALLOWED again!
        pm_stale_245 = pm_stale.model_copy(
            update={"anomaly_id": "pm-stale-245", "timestamp_utc": now + timedelta(minutes=245)}
        )
        allowed_245 = await pmgr.filter_anomalies_pre_gate2(
            [pm_stale_245], risk_engine=engine, now_utc=now + timedelta(minutes=245)
        )
        assert len(allowed_245) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v22_adaptive_btc_htf_regime_filter_and_telemetry(tmp_path: Path) -> None:
    """
    BOLT v2.2 Section 1.4:
    - Computes SEVERE_BEAR, NEUTRAL, SEVERE_BULL deterministically from BTC 1h/4h candles.
    - SEVERE_BEAR blocks MOMENTUM_BREAKOUT LONG pre-Gate-2 (REGIME_COUNTER_TREND_BLOCK),
      scales MEAN_REVERSION_SQUEEZE LONG to 0.5x risk, and leaves SHORT unrestricted.
    - SEVERE_BULL is symmetric; NEUTRAL allows both directions at full risk.
    - Emits REGIME_STATUS telemetry event via fetch_btc_macro_regime().
    """
    base_ms = int(datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

    def _build_btc_1h_series(start_px: float, end_px: float, count: int = 216) -> List[CandleDTO]:
        candles: List[CandleDTO] = []
        for i in range(count):
            # Keep flat until last 24h, then trend smoothly to end_px so 6h/24h changes exceed thresholds cleanly
            if i < count - 25:
                px = start_px
            else:
                frac = (i - (count - 25)) / 24.0
                px = start_px + (end_px - start_px) * frac
            d_px = Decimal(f"{px:.2f}")
            t_open = base_ms + i * 3_600_000
            candles.append(
                CandleDTO(
                    timestamp_open_ms=t_open,
                    timestamp_close_ms=t_open + 3_600_000,
                    symbol="BTC",
                    interval="1h",
                    open=d_px,
                    high=d_px + Decimal("50"),
                    low=d_px - Decimal("50"),
                    close=d_px,
                    volume=Decimal("1000"),
                )
            )
        return candles

    bear_candles = _build_btc_1h_series(100_000.0, 93_000.0)  # -7% 24h, < EMA20_4H
    bull_candles = _build_btc_1h_series(100_000.0, 107_000.0)  # +7% 24h, > EMA20_4H
    flat_candles = _build_btc_1h_series(100_000.0, 100_500.0)  # +0.5% 24h -> NEUTRAL

    assert len(aggregate_1h_to_4h_candles(bear_candles)) >= 50
    bear_regime = compute_btc_macro_regime(bear_candles)
    bull_regime = compute_btc_macro_regime(bull_candles)
    neutral_regime = compute_btc_macro_regime(flat_candles)

    assert bear_regime.state == BtcRegimeState.SEVERE_BEAR
    assert bear_regime.btc_24h_chg_pct is not None and bear_regime.btc_24h_chg_pct <= -5.0
    assert bull_regime.state == BtcRegimeState.SEVERE_BULL
    assert bull_regime.btc_24h_chg_pct is not None and bull_regime.btc_24h_chg_pct >= 5.0
    assert neutral_regime.state == BtcRegimeState.NEUTRAL

    # Telemetry emission from Gate1QuantFilter.fetch_btc_macro_regime
    class _MockHL:
        async def fetch_candles(self, *args: Any, **kwargs: Any) -> List[CandleDTO]:
            return bear_candles

    tel_file = tmp_path / "regime_tel.jsonl"
    tel_bus = TelemetryEventBus(str(tel_file))
    g1 = Gate1QuantFilter(hyperliquid_client=_MockHL(), telemetry_bus=tel_bus)  # type: ignore[arg-type]
    fetched = await g1.fetch_btc_macro_regime()
    assert fetched.state == BtcRegimeState.SEVERE_BEAR
    assert "REGIME_STATUS" in tel_file.read_text(encoding="utf-8")

    # Verify adaptive policy in Pre-Gate-2 Shield & Gate 3
    client = SQLiteClient(str(tmp_path / "regime_db.db"))
    await client.initialize()
    try:
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("1000.00"), now_utc=now)
        settings = Settings(_env_file=None, SQLITE_DB_PATH=str(tmp_path / "regime_db.db"))  # type: ignore[call-arg]
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("1000.00"),
        )
        pmgr = PortfolioManager(settings=settings, trade_repo=trade_repo, ledger_repo=ledger_repo)

        mom_long = _hl_anom("mom-l", direction=SignalDirection.LONG, strategy=StrategyType.MOMENTUM_BREAKOUT, now=now)
        mr_long = _hl_anom("mr-l", direction=SignalDirection.LONG, strategy=StrategyType.MEAN_REVERSION_SQUEEZE, now=now)
        mom_short = _hl_anom("mom-s", direction=SignalDirection.SHORT, strategy=StrategyType.MOMENTUM_BREAKOUT, now=now)

        # SEVERE_BEAR: blocks MOM LONG pre-Gate-2 & Gate 3; scales MR LONG to 0.5x; allows SHORT at 1.0x
        assert await pmgr.filter_anomalies_pre_gate2([mom_long], risk_engine=engine, now_utc=now, btc_regime=bear_regime) == []
        assert await engine.evaluate_and_size(mom_long, _verif("mom-l"), now_utc=now, btc_regime=bear_regime) is None
        assert engine.last_rejection_code == "REGIME_COUNTER_TREND_BLOCK"

        mr_bear_ord = await engine.evaluate_and_size(mr_long, _verif("mr-l"), now_utc=now, btc_regime=bear_regime)
        mr_neut_ord = await engine.evaluate_and_size(mr_long, _verif("mr-l"), now_utc=now, btc_regime=neutral_regime)
        assert mr_bear_ord is not None and mr_neut_ord is not None
        assert mr_bear_ord.risk_amount_usd <= (mr_neut_ord.risk_amount_usd * Decimal("0.55"))

        short_bear_ord = await engine.evaluate_and_size(mom_short, _verif("mom-s"), now_utc=now, btc_regime=bear_regime)
        assert short_bear_ord is not None

        # SEVERE_BULL: symmetric block on MOM SHORT; MOM LONG unrestricted
        assert await pmgr.filter_anomalies_pre_gate2([mom_short], risk_engine=engine, now_utc=now, btc_regime=bull_regime) == []
        long_bull_ord = await engine.evaluate_and_size(mom_long, _verif("mom-l"), now_utc=now, btc_regime=bull_regime)
        assert long_bull_ord is not None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v22_parallel_gate2_semaphore_and_live_requote_chase_guard(tmp_path: Path) -> None:
    """
    BOLT v2.2 Section 1.5:
    - Multiple shielded anomalies evaluate concurrently in Gate 2 via Semaphore(3), cutting
      wall-clock latency from 3x sequential to ~1x parallel while preserving atomic quota lock.
    - Post-Gate-2 Live Re-Quote aborts (`STALE_PRICE_ABORT`) when HL adverse drift > min(0.30R, 0.60%)
      or PM adverse drift > 3c, and fills realistically at the fresh quote with rebased SL/TP when within bounds.
    """
    db_file = tmp_path / "parallel_chase.db"
    tel_file = tmp_path / "parallel_tel.jsonl"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("1000.00"),
        SQLITE_DB_PATH=str(db_file),
        TELEMETRY_EVENTS_PATH=str(tel_file),
        LOGS_DIR=str(tmp_path / "logs"),
        MAX_GATE2_CALLS_PER_SCAN=3,
        MAX_HOURLY_AI_CALLS=6,
        MAX_DAILY_AI_CALLS=20,
        XAI_API_KEY="MOCK",
        LEGACY_SYNC_GATE2_ENABLED=True,
        ENABLE_POLYMARKET=True,
        PARTIAL_TP_MIN_NOTIONAL_USD=Decimal("999.00"),
    )
    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)

        # 1. Parallel Gate-2 timing check (3 candidates * 0.25s delay -> concurrent < 0.65s vs 0.75s sequential)
        orig_verify = orch.gate2.verify_anomaly
        in_flight = 0
        max_concurrent = 0

        async def _slow_verify(anom: MarketAnomalyDTO) -> Any:
            nonlocal in_flight, max_concurrent
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            await asyncio.sleep(0.25)
            try:
                return await orig_verify(anom)
            finally:
                in_flight -= 1

        orch.gate2.verify_anomaly = _slow_verify  # type: ignore[method-assign]

        # Quote map: SOL slight favorable/acceptable +0.20% drift ($100.20); ETH excessive +0.90% adverse ($100.90 -> ABORT!)
        quote_map = {
            "SOL": Decimal("100.20"),
            "ETH": Decimal("100.90"),
            "SUI": Decimal("100.10"),
        }

        async def _mock_quote(order: Any) -> Decimal | None:
            return quote_map.get(order.symbol_or_market_id)

        orch.fetch_live_price_for_order = _mock_quote  # type: ignore[method-assign]

        cands = [
            _hl_anom("par-sol", symbol="SOL", price=Decimal("100.00"), atr_14=Decimal("1.50"), direction=SignalDirection.LONG, now=now),
            _hl_anom("par-eth", symbol="ETH", price=Decimal("100.00"), atr_14=Decimal("1.50"), direction=SignalDirection.LONG, now=now),
            _hl_anom("par-sui", symbol="SUI", price=Decimal("100.00"), atr_14=Decimal("1.50"), direction=SignalDirection.SHORT, now=now),
        ]
        t0 = time.monotonic()
        approved = await orch.process_anomalies_batch(cands)
        elapsed = time.monotonic() - t0

        assert max_concurrent >= 2
        assert elapsed < 0.65  # Strictly faster than 3 * 0.25s sequential!

        # ETH (+0.90% > 0.60% max chase) MUST have been aborted with STALE_PRICE_ABORT!
        approved_syms = {o.symbol_or_market_id for o in approved}
        assert "ETH" not in approved_syms
        assert "SOL" in approved_syms
        assert "SUI" in approved_syms
        assert "STALE_PRICE_ABORT" in tel_file.read_text(encoding="utf-8")

        # SOL realistic PAPER fill MUST use fresh live quote $100.20 with rebased SL ($96.60) & v3.0 2.2R fallback TP ($108.12)!
        sol_order = next(o for o in approved if o.symbol_or_market_id == "SOL")
        assert sol_order.entry_price_limit == Decimal("100.2")
        assert sol_order.stop_loss_price == Decimal("96.6")
        assert sol_order.take_profit_price == Decimal("108.12")
        assert sol_order.quote_drift_pct == pytest.approx(0.20, abs=0.01)
        assert sol_order.total_exec_delay_ms is not None and sol_order.total_exec_delay_ms >= 100

        sol_trade = await orch.trade_repo.get_trade(sol_order.order_id)
        assert sol_trade is not None
        assert sol_trade.entry_price == Decimal("100.2")
        assert sol_trade.quote_drift_pct == pytest.approx(0.20, abs=0.01)

        # Polymarket > 3 cents adverse drift -> STALE_PRICE_ABORT
        pm_cand = _pm_anom("pm-chase", market_id="mkt-chase", price=Decimal("0.30"), now=now)
        pm_ord = orch.gate3.size_polymarket_order(pm_cand, _verif("pm-chase", prob=0.60), Decimal("1000.00"))
        assert pm_ord is not None
        pm_rebased, pm_reason = orch.gate3.evaluate_chase_drift_and_rebase(
            pm_cand, pm_ord, execution_quote_price=Decimal("0.35")
        )
        assert pm_rebased is None
        assert "STALE_PRICE_ABORT" in pm_reason
    finally:
        await orch.shutdown()


@pytest.mark.asyncio
async def test_v22_dashboard_position_candles_cache_auth_and_overview_endpoint(
    tmp_path: Path,
) -> None:
    """
    BOLT v2.2 Section 2:
    - GET /api/v1/positions/{order_id}/candles requires valid Bearer token (401), returns 404
      on unknown order_id, 400 on invalid interval, serves cached HL candles + ratchet triggers
      (30s TTL cache avoids duplicate upstream requests), and handles Polymarket BINARY_BRACKET fallback.
    - GET /api/v1/overview returns circuit_breaker, btc_regime, portfolio_open_risk_usd/max_risk_usd,
      closed_be_count, closed_tp_trail_count, and BE-excluded win rate.
    """
    db_file = tmp_path / "dash_v22.db"
    events_file = tmp_path / "telemetry_events.jsonl"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        now = datetime.now(timezone.utc)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        pm_snap_repo = PolymarketSnapshotRepository(client)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)
        await risk_repo.save_risk_state(
            RiskStateDTO(
                daily_equity_anchor_usd=Decimal("100.00"),
                daily_equity_anchor_date_utc=now.strftime("%Y-%m-%d"),
                circuit_breaker_until_utc=now + timedelta(hours=12),
                circuit_breaker_reason="CIRCUIT_BREAKER_ACTIVE: 3 consecutive losses",
                updated_at_utc=now,
            )
        )

        a_hl = _hl_anom("dash-hl", symbol="SOL", price=Decimal("100.00"), atr_14=Decimal("1.50"), now=now)
        a_pm = _pm_anom("dash-pm", market_id="mkt-dash-1", price=Decimal("0.32"), now=now)
        await anom_repo.save_anomaly(a_hl, passed_gate2=True)
        await anom_repo.save_anomaly(a_pm, passed_gate2=True)

        # Open HL position (risk = $1.44), Open PM position (risk = $1.20), plus closed TP_TRAIL, BE, SL
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-open-hl",
                anomaly_id=a_hl.anomaly_id,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="SOL",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.OPEN,
                entry_price=Decimal("100.00"),
                stop_loss_price=Decimal("96.40"),
                initial_stop_loss_price=Decimal("96.40"),
                take_profit_price=Decimal("107.20"),
                position_size_usd=Decimal("40.00"),
                position_size_units=Decimal("0.40"),
                margin_locked_usd=Decimal("20.00"),
                initial_atr_14=Decimal("1.50"),
                ratchet_stage=0,
                opened_at_utc=now - timedelta(minutes=30),
            )
        )
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-open-pm",
                anomaly_id=a_pm.anomaly_id,
                venue=VenueType.POLYMARKET,
                symbol_or_market_id="mkt-dash-1",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.BUY_YES,
                status=OrderStatus.OPEN,
                entry_price=Decimal("0.32"),
                stop_loss_price=Decimal("0.08"),
                initial_stop_loss_price=Decimal("0.08"),
                take_profit_price=Decimal("0.55"),
                position_size_usd=Decimal("1.60"),
                position_size_units=Decimal("5.00"),
                margin_locked_usd=Decimal("1.60"),
                target_token_id="yes-mkt-dash-1",
                strategy_type=StrategyType.POLY_EVENT_SNIPER,
                opened_at_utc=now - timedelta(minutes=20),
            )
        )
        for oid, st, pnl in (
            ("ord-c-trail", OrderStatus.CLOSED_TP_TRAIL, Decimal("1.10")),
            ("ord-c-be", OrderStatus.CLOSED_BE, Decimal("0.04")),
            ("ord-c-sl", OrderStatus.CLOSED_SL, Decimal("-1.40")),
        ):
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=oid,
                    anomaly_id=a_hl.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id="BTC",
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=st,
                    entry_price=Decimal("100.00"),
                    exit_price=Decimal("102.00"),
                    stop_loss_price=Decimal("96.40"),
                    take_profit_price=Decimal("107.20"),
                    position_size_usd=Decimal("40.00"),
                    position_size_units=Decimal("0.40"),
                    realized_pnl_usd=pnl,
                    opened_at_utc=now - timedelta(hours=3),
                    closed_at_utc=now - timedelta(hours=1),
                )
            )

        await pm_snap_repo.insert_snapshots_bulk(
            [
                PolymarketSnapshotDTO(
                    market_id="mkt-dash-1",
                    timestamp_epoch_ms=int((now - timedelta(minutes=20)).timestamp() * 1000),
                    yes_midpoint=0.30,
                    volume_24h=50000.0,
                ),
                PolymarketSnapshotDTO(
                    market_id="mkt-dash-1",
                    timestamp_epoch_ms=int((now - timedelta(minutes=10)).timestamp() * 1000),
                    yes_midpoint=0.34,
                    volume_24h=55000.0,
                ),
            ]
        )
    finally:
        await client.close()

    # Emit REGIME_STATUS telemetry event
    tel_bus = TelemetryEventBus(str(events_file))
    tel_bus.emit(
        venue="HYPERLIQUID",
        symbol="BTC",
        strategy="REGIME_FILTER",
        stage="REGIME_STATUS",
        outcome="SEVERE_BEAR",
        direction="NONE",
        reason="BTC Regime SEVERE_BEAR",
        metrics={"state": "SEVERE_BEAR", "btc_6h_chg_pct": -3.8, "btc_24h_chg_pct": -6.2},
    )

    fetch_calls = 0

    def _mock_candle_fetcher(sym: str, interval: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        nonlocal fetch_calls
        fetch_calls += 1
        base_t = end_ms - 10 * 900_000
        return [
            {
                "t": base_t + i * 900_000,
                "o": str(99.0 + i * 0.2),
                "h": str(99.8 + i * 0.2),
                "l": str(98.5 + i * 0.2),
                "c": str(99.5 + i * 0.2),
                "v": "500.0",
            }
            for i in range(10)
        ]

    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(events_file),
        access_token="secret-v22-token",
        cors_origins=[],
        max_portfolio_open_risk_pct=0.045,
    )
    app = create_app(config=cfg, candle_fetcher=_mock_candle_fetcher)
    headers = {"Authorization": "Bearer secret-v22-token"}

    with TestClient(app) as tc:
        # 1. Auth guards (401)
        assert tc.get("/api/v1/overview").status_code == 401
        assert tc.get("/api/v1/positions/ord-open-hl/candles").status_code == 401
        assert tc.get("/api/v1/positions/ord-open-hl/candles", headers={"Authorization": "Bearer wrong"}).status_code == 401

        # 2. GET /api/v1/overview exposes v2.2 guardrails, BTC regime, open risk, and W/L/BE breakdown
        ov_resp = tc.get("/api/v1/overview", headers=headers)
        assert ov_resp.status_code == 200
        ov = ov_resp.json()
        assert ov["circuit_breaker"]["active"] is True
        assert "3 consecutive losses" in ov["circuit_breaker"]["reason"]
        assert ov["circuit_breaker"]["resume_at_utc"] is not None
        assert ov["btc_regime"]["state"] == "SEVERE_BEAR"
        assert ov["btc_regime"]["btc_6h_chg_pct"] == pytest.approx(-3.8)
        assert ov["btc_regime"]["btc_24h_chg_pct"] == pytest.approx(-6.2)
        assert ov["portfolio_open_risk_usd"] == pytest.approx(2.64, abs=0.05)  # 1.44 HL + 1.20 PM
        assert ov["portfolio_max_risk_usd"] == pytest.approx(4.50, abs=0.05)
        assert ov["wins"] == 1
        assert ov["losses"] == 1
        assert ov["closed_be_count"] == 1
        assert ov["closed_tp_trail_count"] == 1
        assert ov["win_rate_pct"] == pytest.approx(50.0)  # 1W / (1W + 1L), excluding BE!

        # 3. GET /api/v1/positions/{order_id}/candles — validation & 404
        assert tc.get("/api/v1/positions/does-not-exist/candles", headers=headers).status_code == 404
        assert tc.get("/api/v1/positions/ord-open-hl/candles?interval=2m", headers=headers).status_code == 400

        # 4. Hyperliquid candles + exact ratchet triggers + 30s TTL cache hit
        r1 = tc.get("/api/v1/positions/ord-open-hl/candles?interval=15m&limit=60", headers=headers)
        assert r1.status_code == 200
        j1 = r1.json()
        assert j1["chart_mode"] == "CANDLES"
        assert j1["cached"] is False
        assert len(j1["candles"]) == 10
        assert j1["ratchet_step1_price"] == pytest.approx(103.42, abs=0.01)
        assert j1["ratchet_step2_price"] == pytest.approx(105.76, abs=0.01)
        assert fetch_calls == 1

        r2 = tc.get("/api/v1/positions/ord-open-hl/candles?interval=15m&limit=60", headers=headers)
        assert r2.status_code == 200
        assert r2.json()["cached"] is True
        assert fetch_calls == 1  # Strictly served from 30s in-memory cache!

        # 5. Polymarket position returns clean BINARY_BRACKET fallback + snapshot series
        r_pm = tc.get("/api/v1/positions/ord-open-pm/candles?interval=15m&limit=60", headers=headers)
        assert r_pm.status_code == 200
        j_pm = r_pm.json()
        assert j_pm["chart_mode"] == "BINARY_BRACKET"
        assert len(j_pm["candles"]) == 2
        assert j_pm["entry_price"] == pytest.approx(0.32)
        assert j_pm["take_profit_price"] == pytest.approx(0.55)
