from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import pytest

from src.domain.dtos import (
    AIVerificationResultDTO,
    MarketAnomalyDTO,
    TradeRecordDTO,
)
from src.domain.enums import ExecutionMode, OrderStatus, SignalDirection, VenueType
from src.domain.precision import round_hyperliquid_price
from src.infrastructure.db.repositories import (
    AccountLedgerRepository,
    AnomalyRepository,
    RiskStateRepository,
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.infrastructure.venues.hyperliquid_client import HyperliquidClient
from src.use_cases.gate3_risk_engine import Gate3RiskEngine


def _make_hl_anomaly(
    price: Decimal = Decimal("100.0"),
    atr_14: Decimal = Decimal("1.5"),
    direction: SignalDirection = SignalDirection.LONG,
    sz_decimals: int = 2,
    symbol: str = "SOL",
) -> MarketAnomalyDTO:
    sz_step = Decimal("1") if sz_decimals == 0 else Decimal("10") ** (-sz_decimals)
    return MarketAnomalyDTO(
        anomaly_id="anom-hl-risk-1",
        timestamp_utc=datetime(2026, 11, 16, 8, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id=symbol,
        asset_name_or_question=f"{symbol} Hyperliquid Perpetuals",
        sz_decimals=sz_decimals,
        tick_size=sz_step,
        sz_decimals_or_tick=sz_step,
        current_price=price,
        rvol_ratio=3.1,
        oi_delta_1h_pct=0.07,
        funding_rate_hourly=0.00001,
        vwap_distance_pct=0.02,
        btc_1h_return_pct=0.01,
        atr_14=atr_14,
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=direction,
    )


def _make_verification(
    anomaly_id: str = "anom-hl-risk-1",
    prob: float = 0.72,
    score: int = 84,
    veto: bool = False,
) -> AIVerificationResultDTO:
    return AIVerificationResultDTO(
        anomaly_id=anomaly_id,
        primary_catalyst_summary="Verified institutional inflow catalyst",
        source_timestamps_verified=True,
        bull_thesis_score=90,
        red_team_flaws_detected=[],
        red_team_veto=veto,
        red_team_penalty=90 - score,
        estimated_win_probability=prob,
        final_confidence_score=score,
    )


def test_hyperliquid_price_5_sig_fig_and_sz_decimals_zero_precision() -> None:
    """CRIT-03 & CRIT-04 regressions: szDecimals=0 integer lots & HL 5-sig-fig / (6-szDecimals) prices."""
    # BTC (szDecimals=5 -> max 1 decimal, max 5 sig figs -> integers for 60k+)
    assert round_hyperliquid_price(Decimal("64739.5"), sz_decimals=5) == Decimal("64740")
    assert round_hyperliquid_price(Decimal("64312.514285"), sz_decimals=5) == Decimal("64313")
    assert round_hyperliquid_price(Decimal("105432.78"), sz_decimals=5) == Decimal("105433")
    # ETH (szDecimals=4 -> max 2 decimals, 5 sig figs -> 1 decimal for 2986.x)
    assert round_hyperliquid_price(Decimal("2986.3456"), sz_decimals=4) == Decimal("2986.3")
    # SOL (szDecimals=2 -> max 4 decimals, 5 sig figs -> 2 decimals for 103.xx)
    assert round_hyperliquid_price(Decimal("103.123456"), sz_decimals=2) == Decimal("103.12")
    # kPEPE (szDecimals=0 -> max 6 decimals, 5 sig figs)
    assert round_hyperliquid_price(Decimal("0.01234567"), sz_decimals=0) == Decimal("0.012346")

    # DOGE / HPOS with szDecimals=0 must quantize strictly to whole integers, NEVER 0.1!
    assert HyperliquidClient.quantize_size(Decimal("142.78"), Decimal("1"), sz_decimals=0) == 142.0
    assert HyperliquidClient.quantize_size(Decimal("142.78"), Decimal("1")) == 142.0

    engine = Gate3RiskEngine()
    doge_anom = _make_hl_anomaly(
        price=Decimal("0.213456"),
        atr_14=Decimal("0.0030"),
        sz_decimals=0,
        symbol="DOGE",
    )
    verif = _make_verification(prob=0.68, score=84)
    order = engine.size_hyperliquid_order(doge_anom, verif, account_equity_usd=Decimal("100.00"))
    assert order is not None
    assert order.position_size_units == order.position_size_units.to_integral_value()
    assert order.sz_decimals == 0
    # Prices must respect 5 sig figs
    assert order.entry_price_limit == Decimal("0.21346")


def test_hyperliquid_atr_sizing_and_2x_leverage_cap() -> None:
    engine = Gate3RiskEngine()
    equity = Decimal("10000.0")

    anom = _make_hl_anomaly(price=Decimal("100.0"), atr_14=Decimal("1.5"))
    verif = _make_verification(prob=0.65, score=82)
    order = engine.size_hyperliquid_order(anom, verif, account_equity_usd=equity)

    assert order is not None
    # v2.2 calibrated: SL = entry - 2.4 * ATR_14 = 100.0 - 3.6 = 96.4 (3.6% <= 4.0% cap)
    assert order.stop_loss_price == Decimal("96.4")
    # v3.1 Partial-TP Eligible ($4,166 >= $24): TP1 = entry + 1.00 * (2.4 * ATR_14) = 100.0 + 3.60 = 103.60
    assert order.partial_tp_eligible is True
    assert order.take_profit_price == Decimal("103.6")
    assert order.expected_value_ratio == pytest.approx(0.65 * 2.0 - 0.35 * 1.0)
    # Tier 2 hard cap = 1.50% ($150 on $10,000) / $3.60 SL dist = 41.66 units ($4,166.00)
    assert order.position_size_units == Decimal("41.66")
    assert order.position_size_usd == Decimal("4166.00")
    assert order.risk_amount_usd <= Decimal("150.00")

    # Symmetric SHORT TP1 = 100.0 - 3.60 = 96.40
    anom_short = _make_hl_anomaly(
        price=Decimal("100.0"), atr_14=Decimal("1.5"), direction=SignalDirection.SHORT
    )
    order_short = engine.size_hyperliquid_order(anom_short, verif, account_equity_usd=equity)
    assert order_short is not None
    assert order_short.stop_loss_price == Decimal("103.6")
    assert order_short.take_profit_price == Decimal("96.4")

    # Volatility Cliff Guard: SL > 4.0% (2.4 * 2.0 = 4.8%) MUST reject!
    anom_wide_sl = _make_hl_anomaly(price=Decimal("100.0"), atr_14=Decimal("2.0"))
    assert engine.size_hyperliquid_order(anom_wide_sl, verif, account_equity_usd=equity) is None
    assert engine.last_rejection_code == "WIDE_SL"

    # Tight Noise-Stop Guard: SL < 0.5% (2.4 * 0.10 = 0.24%) MUST reject!
    anom_too_tight = _make_hl_anomaly(price=Decimal("100.0"), atr_14=Decimal("0.10"))
    assert engine.size_hyperliquid_order(anom_too_tight, verif, account_equity_usd=equity) is None
    assert engine.last_rejection_code == "TIGHT_SL"

    # EV guard calibrated to 2R: p_win = 0.30 -> EV = 0.30*2.0 - 0.70 = -0.10 <= 0 -> REJECT!
    verif_neg_ev = _make_verification(prob=0.30, score=84)
    assert engine.size_hyperliquid_order(anom, verif_neg_ev, account_equity_usd=equity) is None

    # Tight-but-valid ATR (0.25 -> 0.60% SL >= 0.50% min): tests 35% margin cap * BASE 2.5x leverage!
    anom_tight = _make_hl_anomaly(price=Decimal("100.0"), atr_14=Decimal("0.25"))
    order_capped = engine.size_hyperliquid_order(
        anom_tight, verif, account_equity_usd=equity
    )
    assert order_capped is not None
    assert order_capped.position_size_usd == Decimal("8750.00")
    assert order_capped.position_size_units == Decimal("87.50")

    order_capped_100 = engine.size_hyperliquid_order(
        anom_tight, verif, account_equity_usd=Decimal("100.00")
    )
    assert order_capped_100 is not None
    assert order_capped_100.position_size_usd == Decimal("87.00")
    assert order_capped_100.position_size_units == Decimal("0.87")

    engine_full_margin = Gate3RiskEngine(max_margin_allocation_per_trade_pct=Decimal("1.0"))
    order_global_cap = engine_full_margin.size_hyperliquid_order(
        anom_tight, verif, account_equity_usd=equity
    )
    assert order_global_cap is not None
    assert order_global_cap.position_size_usd == Decimal("25000.00")
    assert order_global_cap.position_size_units == Decimal("250.00")

    # Small account $10 floor scale-up allowed ONLY when risk stays within hard tier budget ($0.36 <= $0.37 on $25)
    anom_floor_ok = _make_hl_anomaly(price=Decimal("100.0"), atr_14=Decimal("1.5"))
    order_floor_ok = engine.size_hyperliquid_order(
        anom_floor_ok, verif, account_equity_usd=Decimal("25.00")
    )
    assert order_floor_ok is not None
    assert order_floor_ok.position_size_usd == Decimal("10.00")
    assert order_floor_ok.risk_amount_usd <= Decimal("0.38")

    # Reject when $10 min notional would exceed hard tier risk cap ($0.36 > $0.30 on $20 equity)
    assert (
        engine.size_hyperliquid_order(
            anom_floor_ok, verif, account_equity_usd=Decimal("20.00")
        )
        is None
    )


def test_trailing_stop_to_breakeven() -> None:
    # v2.2 calibrated: Delta_SL = 2.4 * 1.5 = 3.6; Step 1 BE trigger = +1.25 * 3.6 = +4.50 ($104.50 LONG / $95.50 SHORT)
    no_trigger = Gate3RiskEngine.compute_trailing_stop_breakeven(
        entry_price=Decimal("100.0"),
        current_price=Decimal("104.49"),
        current_stop_loss=Decimal("96.4"),
        atr_14=Decimal("1.5"),
        direction=SignalDirection.LONG,
        sz_decimals=2,
    )
    assert no_trigger is None

    triggered = Gate3RiskEngine.compute_trailing_stop_breakeven(
        entry_price=Decimal("100.0"),
        current_price=Decimal("104.50"),
        current_stop_loss=Decimal("96.4"),
        atr_14=Decimal("1.5"),
        direction=SignalDirection.LONG,
        sz_decimals=2,
    )
    assert triggered is not None
    # v2.2 Step 1 lock: entry + max(0.10R=0.36, 11 bps=0.11) -> 100.36
    assert triggered == Decimal("100.36")

    # Symmetric SHORT +1.25R breakeven check
    assert (
        Gate3RiskEngine.compute_trailing_stop_breakeven(
            entry_price=Decimal("100.0"),
            current_price=Decimal("95.51"),
            current_stop_loss=Decimal("103.6"),
            atr_14=Decimal("1.5"),
            direction=SignalDirection.SHORT,
            sz_decimals=2,
        )
        is None
    )
    triggered_short = Gate3RiskEngine.compute_trailing_stop_breakeven(
        entry_price=Decimal("100.0"),
        current_price=Decimal("95.50"),
        current_stop_loss=Decimal("103.6"),
        atr_14=Decimal("1.5"),
        direction=SignalDirection.SHORT,
        sz_decimals=2,
    )
    assert triggered_short is not None
    assert triggered_short == Decimal("99.64")


def test_polymarket_dual_sided_quarter_kelly_tick_and_strict_5pct_cap() -> None:
    engine = Gate3RiskEngine()
    equity = Decimal("10000.0")

    pm_anomaly = MarketAnomalyDTO(
        anomaly_id="anom-pm-kelly",
        timestamp_utc=datetime(2026, 11, 16, 8, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.POLYMARKET,
        symbol_or_market_id="mkt-500",
        asset_name_or_question="Will CPI print below 2.5% tomorrow?",
        target_token_id="yes-tok-500",
        no_token_id="no-tok-500",
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=Decimal("0.50"),
        rvol_ratio=2.8,
        hours_to_resolution=16.0,
        bid_ask_spread=Decimal("0.02"),
        proposed_direction=SignalDirection.BUY_YES,
    )

    # Edge = 0.22 -> TP = 0.50 + 0.85*0.22 = 0.687 -> 0.68, SL = 0.12 -> R:R = 0.18/0.38 = 0.474 >= 0.45
    verif_yes = _make_verification(anomaly_id="anom-pm-kelly", prob=0.72, score=85)
    order_yes = engine.size_polymarket_order(
        pm_anomaly, verif_yes, account_equity_usd=equity
    )
    assert order_yes is not None
    assert order_yes.direction == SignalDirection.BUY_YES
    assert order_yes.target_token_id == "yes-tok-500"
    assert order_yes.take_profit_price == Decimal("0.68")
    assert order_yes.stop_loss_price == Decimal("0.12")
    # Risk-capped: max loss <= 1.50% equity ($150) AND stake <= 3.0% equity ($300)
    assert order_yes.risk_amount_usd <= Decimal("150.00")
    assert order_yes.position_size_usd <= Decimal("300.00")

    # BUY_NO with valid no_token_id: p_yes=0.70 -> entry_no=0.30, p_no=0.50 (edge=0.20) -> TP=0.47, SL=0.07, R:R=0.74
    pm_anomaly_no = pm_anomaly.model_copy(
        update={"current_price": Decimal("0.70"), "proposed_direction": SignalDirection.BUY_NO}
    )
    verif_no = _make_verification(anomaly_id="anom-pm-kelly", prob=0.50, score=84)
    order_no = engine.size_polymarket_order(
        pm_anomaly_no, verif_no, account_equity_usd=equity
    )
    assert order_no is not None
    assert order_no.direction == SignalDirection.BUY_NO
    assert order_no.target_token_id == "no-tok-500"
    assert order_no.take_profit_price == Decimal("0.47")
    assert order_no.stop_loss_price == Decimal("0.07")
    assert order_no.risk_amount_usd <= Decimal("150.00")

    # v2.2 Max Entry Price Cap: buying YES at 0.88 (> 0.58) MUST be rejected!
    pm_high = pm_anomaly.model_copy(update={"current_price": Decimal("0.88")})
    verif_high = _make_verification(anomaly_id="anom-pm-kelly", prob=1.0, score=88)
    assert engine.size_polymarket_order(pm_high, verif_high, account_equity_usd=equity) is None
    assert engine.last_rejection_code == "PM_MAX_ENTRY"

    # CRIT-08 regression: BUY_NO with missing no_token_id MUST be rejected (never fallback to YES!)
    pm_missing_no = pm_anomaly_no.model_copy(update={"no_token_id": None})
    assert (
        engine.size_polymarket_order(pm_missing_no, verif_no, account_equity_usd=equity)
        is None
    )

    # HIGH-10 regression: tick_size = 0.1 rounding & strict 3% / risk cap on $100 equity
    pm_tick_01 = pm_anomaly.model_copy(
        update={
            "current_price": Decimal("0.45"),
            "tick_size": Decimal("0.1"),
            "sz_decimals_or_tick": Decimal("0.1"),
        }
    )
    verif_tick = _make_verification(anomaly_id="anom-pm-kelly", prob=0.80, score=85)
    order_tick = engine.size_polymarket_order(
        pm_tick_01, verif_tick, account_equity_usd=Decimal("100.00")
    )
    assert order_tick is not None
    assert order_tick.entry_price_limit == Decimal("0.4")
    assert order_tick.position_size_usd <= Decimal("3.00")
    assert order_tick.risk_amount_usd <= Decimal("1.50")

    # Reject low R:R (< 0.45) even when edge >= 0.06 (0.50 -> 0.63 has R:R = 0.34 < 0.45)
    verif_low_rr = _make_verification(anomaly_id="anom-pm-kelly", prob=0.66, score=85)
    assert engine.size_polymarket_order(pm_anomaly, verif_low_rr, account_equity_usd=equity) is None
    assert engine.last_rejection_code == "PM_MIN_RR"

    # Reject when Edge < 0.06
    verif_low_edge = _make_verification(anomaly_id="anom-pm-kelly", prob=0.55, score=84)
    assert (
        engine.size_polymarket_order(
            pm_anomaly, verif_low_edge, account_equity_usd=equity
        )
        is None
    )


@pytest.mark.asyncio
async def test_circuit_breaker_persistence_deadlock_fix_margin_release_and_duplicate_guard(
    tmp_path: Path,
) -> None:
    """
    CRIT-07, CRIT-12, HIGH-01 regressions:
    1. 3 consecutive losses lock for 24h, persist across restart, AND recover cleanly after 24h
       without deadlocking on the same 3 historical losing trades!
    2. Rule 2 Daily Drawdown cancels open trades AND releases locked_margin_usd in account_ledger.
    3. Gate 3 blocks opening a duplicate/conflicting position on an already-OPEN symbol.
    """
    db_file = tmp_path / "test_cb.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()

    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        now = datetime(2026, 11, 16, 10, 0, 0, tzinfo=timezone.utc)

        await ledger_repo.initialize_ledger(Decimal("10000.0"), now_utc=now)
        base_anom = _make_hl_anomaly()
        await anom_repo.save_anomaly(base_anom, passed_gate2=True)

        # Insert 3 consecutive losing trades (-$50 each = -$150, -1.5% drawdown)
        for i in range(3):
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"loss-ord-{i}",
                    anomaly_id=base_anom.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id="SOL",
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.CLOSED_SL,
                    entry_price=Decimal("100.0"),
                    exit_price=Decimal("98.0"),
                    stop_loss_price=Decimal("98.0"),
                    take_profit_price=Decimal("106.0"),
                    position_size_usd=Decimal("2500.0"),
                    position_size_units=Decimal("25.0"),
                    realized_pnl_usd=Decimal("-50.0"),
                    opened_at_utc=now - timedelta(minutes=30 - i * 5),
                    closed_at_utc=now - timedelta(minutes=10 - i * 2),
                )
            )

        engine_before_restart = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("10000.0"),
        )
        cb1 = await engine_before_restart.check_circuit_breaker(now_utc=now)
        assert cb1.is_active is True
        assert cb1.consecutive_losses == 3
        assert "3 consecutive losses" in cb1.reason

        # Simulate container restart (fresh Gate3RiskEngine instance reading SQLite risk_state):
        # Lockout MUST still be active 2 hours later!
        engine_after_restart = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("10000.0"),
        )
        cb_still_locked = await engine_after_restart.check_circuit_breaker(
            now_utc=now + timedelta(hours=2)
        )
        assert cb_still_locked.is_active is True

        # 25 hours later (lockout expired): MUST recover cleanly, NOT deadlock on same 3 losses!
        cb_recovered = await engine_after_restart.check_circuit_breaker(
            now_utc=now + timedelta(hours=25)
        )
        assert cb_recovered.is_active is False

        # HIGH-01: Duplicate/conflicting symbol guard when SOL already OPEN
        await ledger_repo.lock_margin_and_deduct_entry_fee(
            margin_to_lock_usd=Decimal("2500.00"),
            entry_fee_usd=Decimal("1.75"),
            now_utc=now + timedelta(hours=25),
        )
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="open-sol-existing",
                anomaly_id=base_anom.anomaly_id,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="SOL",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.OPEN,
                entry_price=Decimal("100.0"),
                stop_loss_price=Decimal("96.4"),
                take_profit_price=Decimal("110.8"),
                position_size_usd=Decimal("5000.0"),
                position_size_units=Decimal("50.0"),
                opened_at_utc=now + timedelta(hours=25),
                margin_locked_usd=Decimal("2500.0"),
            )
        )
        dup_order = await engine_after_restart.evaluate_and_size(
            anomaly=base_anom.model_copy(update={"proposed_direction": SignalDirection.SHORT}),
            verification=_make_verification(prob=0.72, score=85),
            now_utc=now + timedelta(hours=25, minutes=5),
        )
        assert dup_order is None

        # Rule 2: Daily drawdown <= -8.0% cancels open trades AND releases locked_margin_usd!
        cb_under = await engine_after_restart.check_circuit_breaker(
            unrealized_pnl_usd=Decimal("-600.0"),
            now_utc=now + timedelta(hours=25, minutes=8),
        )
        assert cb_under.is_active is False

        cb2 = await engine_after_restart.check_circuit_breaker(
            unrealized_pnl_usd=Decimal("-850.0"),
            now_utc=now + timedelta(hours=25, minutes=10),
        )
        assert cb2.is_active is True
        assert "Daily drawdown" in cb2.reason
        assert len(await trade_repo.list_open_trades()) == 0
        ledger_after_cb2 = await ledger_repo.get_ledger()
        assert ledger_after_cb2.locked_margin_usd == Decimal("0.000000")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_venue_70_30_capital_allocation_cap(tmp_path: Path) -> None:
    """MED-01 regression: Gate 3 enforces 70% Hyperliquid / 30% Polymarket venue capital caps."""
    db_file = tmp_path / "test_alloc_cap.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        now = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)

        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("100.00"),
            hyperliquid_allocation_pct=Decimal("0.70"),
            polymarket_allocation_pct=Decimal("0.30"),
            max_concurrent_open_positions=5,
        )

        # Lock $70 margin across two HL trades (100% of the 70% HL cap on $100 equity)
        for idx, sym in enumerate(("BTC", "ETH")):
            a = _make_hl_anomaly(symbol=sym).model_copy(update={"anomaly_id": f"alloc-hl-{idx}"})
            await anom_repo.save_anomaly(a, passed_gate2=True)
            await ledger_repo.lock_margin_and_deduct_entry_fee(
                margin_to_lock_usd=Decimal("35.00"),
                entry_fee_usd=Decimal("0.00"),
                now_utc=now,
            )
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"ord-alloc-hl-{idx}",
                    anomaly_id=a.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id=sym,
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.OPEN,
                    entry_price=Decimal("100.0"),
                    stop_loss_price=Decimal("98.0"),
                    take_profit_price=Decimal("104.0"),
                    position_size_usd=Decimal("70.00"),
                    position_size_units=Decimal("0.70"),
                    opened_at_utc=now,
                    margin_locked_usd=Decimal("35.00"),
                )
            )

        # 3rd Hyperliquid trade MUST be blocked by 70% HL allocation cap despite $30 available margin!
        hl_third = _make_hl_anomaly(symbol="SOL", direction=SignalDirection.SHORT).model_copy(
            update={"anomaly_id": "alloc-hl-3"}
        )
        verif_hl = _make_verification(anomaly_id="alloc-hl-3", prob=0.72, score=85)
        blocked_hl = await engine.evaluate_and_size(hl_third, verif_hl, now_utc=now)
        assert blocked_hl is None

        # Polymarket trade MUST STILL SUCCEED using the reserved 30% Polymarket allocation ($30) & remaining risk room!
        pm_anom = MarketAnomalyDTO(
            anomaly_id="alloc-pm-1",
            timestamp_utc=now,
            venue=VenueType.POLYMARKET,
            symbol_or_market_id="mkt-alloc-1",
            asset_name_or_question="Will CPI print below 2.5%?",
            target_token_id="yes-alloc-1",
            no_token_id="no-alloc-1",
            tick_size=Decimal("0.01"),
            sz_decimals_or_tick=Decimal("0.01"),
            current_price=Decimal("0.40"),
            rvol_ratio=2.5,
            hours_to_resolution=24.0,
            bid_ask_spread=Decimal("0.01"),
            proposed_direction=SignalDirection.BUY_YES,
        )
        verif_pm = _make_verification(anomaly_id="alloc-pm-1", prob=0.72, score=85)
        approved_pm = await engine.evaluate_and_size(pm_anom, verif_pm, now_utc=now)
        assert approved_pm is not None
        assert approved_pm.venue == VenueType.POLYMARKET

        # Now saturate the 30% Polymarket cap ($30 locked) -> next Polymarket order MUST be blocked!
        await anom_repo.save_anomaly(pm_anom, passed_gate2=True)
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-alloc-pm-cap",
                anomaly_id=pm_anom.anomaly_id,
                venue=VenueType.POLYMARKET,
                symbol_or_market_id="mkt-alloc-existing",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.BUY_YES,
                status=OrderStatus.OPEN,
                entry_price=Decimal("0.50"),
                stop_loss_price=Decimal("0.25"),
                take_profit_price=Decimal("0.80"),
                position_size_usd=Decimal("30.00"),
                position_size_units=Decimal("60.00"),
                opened_at_utc=now,
                target_token_id="yes-existing",
                margin_locked_usd=Decimal("30.00"),
            )
        )
        pm_second = pm_anom.model_copy(
            update={"anomaly_id": "alloc-pm-2", "symbol_or_market_id": "mkt-alloc-2"}
        )
        blocked_pm = await engine.evaluate_and_size(
            pm_second,
            _make_verification(anomaly_id="alloc-pm-2", prob=0.72, score=85),
            now_utc=now,
        )
        assert blocked_pm is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v112_breakeven_scratch_immunity_and_paper_be_nonnegative_pnl(
    tmp_path: Path,
) -> None:
    """
    MED-03 regression:
    1. 3 tiny breakeven scratches (> -0.2% equity) MUST NOT trigger Rule 1 3-loss Circuit Breaker.
    2. 3 genuine losses (< -0.2% equity) DO trigger Rule 1.
    3. A PAPER Hyperliquid trade moving to trailing BE (+11 bps) and stopping out at BE
       with 3.5 bps taker fees + 1 bps slippage settles >= $0.00 net realized PnL.
    """
    from src.config.settings import Settings
    from src.infrastructure.db.repositories import AIVerificationRepository, BrierRepository
    from src.infrastructure.venues.hyperliquid_client import HyperliquidClient
    from src.infrastructure.venues.polymarket_client import PolymarketClient
    from src.use_cases.portfolio_manager import PortfolioManager

    db_file = tmp_path / "test_be_scratch.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        verif_repo = AIVerificationRepository(client)
        brier_repo = BrierRepository(client)
        now = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)

        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)
        base_anom = _make_hl_anomaly(price=Decimal("100.0"), atr_14=Decimal("1.5"))
        await anom_repo.save_anomaly(base_anom, passed_gate2=True)

        # 1. Insert 3 tiny breakeven scratches (-$0.05 each on $100 equity; threshold is -$0.20)
        for i in range(3):
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"scratch-{i}",
                    anomaly_id=base_anom.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id="SOL",
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.CLOSED_SL,
                    entry_price=Decimal("100.0"),
                    exit_price=Decimal("99.95"),
                    stop_loss_price=Decimal("100.0"),
                    take_profit_price=Decimal("107.2"),
                    position_size_usd=Decimal("50.0"),
                    position_size_units=Decimal("0.50"),
                    realized_pnl_usd=Decimal("-0.05"),
                    opened_at_utc=now - timedelta(minutes=30 - i * 5),
                    closed_at_utc=now - timedelta(minutes=10 - i * 2),
                )
            )

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("100.00"),
        )
        cb_scratch = await engine.check_circuit_breaker(now_utc=now)
        assert cb_scratch.is_active is False
        assert cb_scratch.consecutive_losses == 0

        # 2. Verify PAPER trailing BE stop-out settles >= 0.00 net PnL
        settings = Settings(_env_file=None, EXECUTION_MODE=ExecutionMode.PAPER, SQLITE_DB_PATH=str(db_file))  # type: ignore[call-arg]
        hl_client = HyperliquidClient(settings=settings)
        pm_client = PolymarketClient(settings=settings)
        try:
            pmgr = PortfolioManager(
                settings=settings,
                trade_repo=trade_repo,
                brier_repo=brier_repo,
                ledger_repo=ledger_repo,
                anomaly_repo=anom_repo,
                verification_repo=verif_repo,
                hyperliquid_client=hl_client,
                polymarket_client=pm_client,
            )
            # 2. Verify PAPER trailing BE stop-out settles >= 0.00 net PnL (use ETH to avoid SOL 6h post-SL cooldown)
            be_anom = base_anom.model_copy(
                update={
                    "anomaly_id": "anom-hl-be-eth",
                    "symbol_or_market_id": "ETH",
                }
            )
            await anom_repo.save_anomaly(be_anom, passed_gate2=True)
            verif = _make_verification(anomaly_id=be_anom.anomaly_id, prob=0.72, score=85)
            order = await engine.evaluate_and_size(be_anom, verif, now_utc=now)
            assert order is not None
            opened = await pmgr.execute_approved_order(order, verification=verif, now_utc=now)

            # Move price to +0.97R ($103.50 >= +0.95R = $103.42, < TP1 $103.60) -> Stage 1 BE stop at +0.10R = 100.36
            await pmgr.reconcile_open_positions(
                live_prices={"ETH": Decimal("103.50")},
                now_utc=now + timedelta(minutes=5),
            )
            after_be = await trade_repo.get_trade(opened.order_id)
            assert after_be is not None and after_be.trailing_be_activated is True
            assert after_be.ratchet_stage == 1
            assert after_be.stop_loss_price == Decimal("100.36")

            # Stop out right at the BE stop ($100.36) -> CLOSED_BE with >= 0 net PnL & Brier neutral!
            await pmgr.reconcile_open_positions(
                live_prices={"ETH": Decimal("100.36")},
                now_utc=now + timedelta(minutes=10),
            )
            closed_be = await trade_repo.get_trade(opened.order_id)
            assert closed_be is not None
            assert closed_be.status == OrderStatus.CLOSED_BE
            assert closed_be.close_reason == "TRAILING_BE_HIT"
            assert closed_be.realized_pnl_usd >= Decimal("0")
        finally:
            await hl_client.close()
            await pm_client.close()

        # 3. Insert 3 genuine losses (-$1.50 each < -$0.20) -> Rule 1 triggers
        for i in range(3):
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"real-loss-{i}",
                    anomaly_id=base_anom.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id="SOL",
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.CLOSED_SL,
                    entry_price=Decimal("100.0"),
                    exit_price=Decimal("97.0"),
                    stop_loss_price=Decimal("97.0"),
                    take_profit_price=Decimal("107.2"),
                    position_size_usd=Decimal("50.0"),
                    position_size_units=Decimal("0.50"),
                    realized_pnl_usd=Decimal("-1.50"),
                    opened_at_utc=now + timedelta(minutes=15 + i * 2),
                    closed_at_utc=now + timedelta(minutes=20 + i * 2),
                )
            )
        cb_real = await engine.check_circuit_breaker(now_utc=now + timedelta(minutes=30))
        assert cb_real.is_active is True
        assert cb_real.consecutive_losses == 3
    finally:
        await client.close()
