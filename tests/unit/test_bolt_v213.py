"""Comprehensive mocked unit & integration test suite for BOLT v2.1.3."""

from __future__ import annotations

import csv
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
    BrierTrackingDTO,
    BtcRegimeSnapshotDTO,
    CandleDTO,
    HyperliquidAssetContextDTO,
    MarketAnomalyDTO,
    PolymarketCandidateDTO,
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
from src.infrastructure.db.audit_exporter import export_audit_report_csv
from src.infrastructure.db.repositories import (
    AIVerificationRepository,
    AccountLedgerRepository,
    AnomalyRepository,
    BrierRepository,
    RiskStateRepository,
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.infrastructure.telemetry.event_bus import TelemetryEventBus
from src.infrastructure.venues.hyperliquid_client import HyperliquidClient
from src.infrastructure.venues.polymarket_client import PolymarketClient
from src.use_cases.gate1_quant_filter import Gate1QuantFilter, compute_btc_4h_regime
from src.use_cases.gate3_risk_engine import Gate3RiskEngine
from src.use_cases.portfolio_manager import PortfolioManager


def _make_hl_anomaly(
    anomaly_id: str = "anom-v213-hl",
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
        timestamp_utc=now_utc or datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc),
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
        vwap_distance_pct=0.015,
        btc_1h_return_pct=0.005,
        atr_14=atr_14,
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=direction,
        strategy_type=strategy,
        daily_vwap_price=daily_vwap_price,
        quant_composite_score=Decimal("84.0"),
    )


def _make_pm_anomaly(
    anomaly_id: str = "anom-v213-pm",
    market_id: str = "mkt-fed-1",
    question: str = "Will Federal Reserve cut interest rates by 25 bps?",
    price: Decimal = Decimal("0.40"),
    direction: SignalDirection = SignalDirection.BUY_YES,
    now_utc: datetime | None = None,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=now_utc or datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc),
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
        market_volume_usd=Decimal("120000"),
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=direction,
        pm_price_delta_1h=0.05,
        strategy_type=StrategyType.POLY_EVENT_SNIPER,
        quant_composite_score=Decimal("82.0"),
    )


def _make_verif(
    anomaly_id: str,
    prob: float = 0.65,
    score: int = 82,
    tier: str = "TIER_2_FULL",
    risk_mult: Decimal = Decimal("1.00"),
) -> AIVerificationResultDTO:
    return AIVerificationResultDTO(
        anomaly_id=anomaly_id,
        primary_catalyst_summary="Verified setup",
        source_timestamps_verified=True,
        bull_thesis_score=score + 4,
        red_team_flaws_detected=[],
        red_team_veto=False,
        red_team_penalty=4,
        estimated_win_probability=prob,
        final_confidence_score=score,
        conviction_tier=tier,
        risk_multiplier=risk_mult,
    )


def _build_1h_btc_candles(
    closes: List[float],
    end_utc: datetime,
) -> List[CandleDTO]:
    """Builds UTC-aligned closed 1h BTC CandleDTOs ending right at end_utc."""
    aligned_end_ms = (int(end_utc.timestamp() * 1000) // 3_600_000) * 3_600_000
    n = len(closes)
    out: List[CandleDTO] = []
    for idx, px in enumerate(closes):
        open_ms = aligned_end_ms - (n - idx) * 3_600_000
        close_ms = open_ms + 3_600_000 - 1
        d = Decimal(f"{px:.2f}")
        out.append(
            CandleDTO(
                timestamp_open_ms=open_ms,
                timestamp_close_ms=close_ms,
                symbol="BTC",
                interval="1h",
                open=d,
                high=d * Decimal("1.002"),
                low=d * Decimal("0.998"),
                close=d,
                volume=Decimal("1000"),
                num_trades=100,
            )
        )
    return out


def _build_15m_hl_candles_for_zscore(
    *,
    now_utc: datetime,
    base_price: float = 100.0,
    final_price: float = 102.0,
    trend_up: bool = True,
    n_bars: int = 230,
) -> List[CandleDTO]:
    """Builds 230 closed 15m candles with valid HTF EMA50/200 and controllable VWAP extension."""
    aligned_end_ms = (int(now_utc.timestamp() * 1000) // 900_000) * 900_000
    candles: List[CandleDTO] = []
    for i in range(n_bars):
        open_ms = aligned_end_ms - (n_bars - i) * 900_000
        close_ms = open_ms + 900_000 - 1
        if trend_up:
            # Gentle uptrend for EMA50 > EMA200, then flat daily UTC cluster near base_price
            px = (base_price - 12.0) + (12.0 * (i / max(1, n_bars - 20))) if i < n_bars - 20 else base_price
            if i >= n_bars - 4:
                px = base_price + (final_price - base_price) * ((i - (n_bars - 5)) / 4.0)
        else:
            px = (base_price + 12.0) - (12.0 * (i / max(1, n_bars - 20))) if i < n_bars - 20 else base_price
            if i >= n_bars - 4:
                px = base_price - (base_price - final_price) * ((i - (n_bars - 5)) / 4.0)
        is_last = i == n_bars - 1
        vol = Decimal("4000") if is_last else Decimal("1000")
        o_px = Decimal(f"{(px * 0.996 if trend_up else px * 1.004):.4f}")
        c_px = Decimal(f"{(final_price if is_last else px):.4f}")
        h_px = max(o_px, c_px) * Decimal("1.001")
        l_px = min(o_px, c_px) * Decimal("0.999")
        candles.append(
            CandleDTO(
                timestamp_open_ms=open_ms,
                timestamp_close_ms=close_ms,
                symbol="SOL",
                interval="15m",
                open=o_px,
                high=h_px,
                low=l_px,
                close=c_px,
                volume=vol,
                num_trades=50,
            )
        )
    return candles


@pytest.mark.asyncio
async def test_v213_polymarket_feature_flag_allocation_and_latent_hardening(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 1:
    1. ENABLE_POLYMARKET=false skips PM scans completely (0 Gamma/CLOB calls) AND
       dynamically grants Hyperliquid 100% capital allocation.
    2. ENABLE_POLYMARKET=true restores 70/30 allocation, blocks Loki/Avengers and
       PGL Major/NaVi pre-Gate-2, enforces 240m stale cooldown after step2a-short-circuit,
       aborts post-rebase implied R:R < 0.45 with PM_RR_POST_REQUOTE_REJECT, and triggers
       Polymarket stepped profit-lock ratchet at +35% (+5% SL) and +60% (+25% SL).
    """
    t0 = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)

    # 1. ENABLE_POLYMARKET=false -> 100% HL allocation & 0 PM scan calls
    pm_http_calls = {"count": 0}

    def _pm_forbidden_handler(request: httpx.Request) -> httpx.Response:
        pm_http_calls["count"] += 1
        return httpx.Response(500)

    settings_off = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=False,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(tmp_path / "pm_off.db"),
        LOGS_DIR=str(tmp_path / "logs_off"),
        TELEMETRY_EVENTS_PATH=str(tmp_path / "tel_off.jsonl"),
        DEEPSEEK_API_KEY="MOCK",
    )
    assert settings_off.enable_polymarket is False
    assert settings_off.effective_hyperliquid_allocation_pct == pytest.approx(1.0)
    assert settings_off.effective_polymarket_allocation_pct == pytest.approx(0.0)

    orch_off = BoltEngineOrchestrator(settings=settings_off)
    await orch_off.initialize()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_pm_forbidden_handler)) as pm_http:
            orch_off.pm_client._client = pm_http
            orch_off.pm_client._external_client = True

            assert orch_off.gate3.get_venue_allocation_pct(VenueType.HYPERLIQUID) == Decimal("1.0")
            assert orch_off.gate3.get_venue_allocation_pct(VenueType.POLYMARKET) == Decimal("0.0")
            assert await orch_off.get_venue_equity_allocation(VenueType.HYPERLIQUID) == Decimal("100.00")
            assert await orch_off.gate1.scan_polymarket() == []
            assert pm_http_calls["count"] == 0

            # Pre-Gate-2 shield and Gate 3 drop Polymarket candidates when disabled
            pm_anom = _make_pm_anomaly("pm-disabled-1", now_utc=t0)
            assert (
                await orch_off.portfolio.filter_anomalies_pre_gate2(
                    [pm_anom], risk_engine=orch_off.gate3, now_utc=t0
                )
                == []
            )
            assert (
                await orch_off.gate3.evaluate_and_size(
                    pm_anom, _make_verif("pm-disabled-1", prob=0.75), now_utc=t0
                )
                is None
            )
    finally:
        await orch_off.shutdown()

    # 2. ENABLE_POLYMARKET=true -> 70/30 restored + 4 latent bug fixes verified
    settings_on = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=True,
        PAPER_INITIAL_EQUITY_USD=Decimal("1000.00"),
        SQLITE_DB_PATH=str(tmp_path / "pm_on.db"),
        LOGS_DIR=str(tmp_path / "logs_on"),
        TELEMETRY_EVENTS_PATH=str(tmp_path / "tel_on.jsonl"),
        DEEPSEEK_API_KEY="MOCK",
    )
    assert settings_on.effective_hyperliquid_allocation_pct == pytest.approx(0.70)
    assert settings_on.effective_polymarket_allocation_pct == pytest.approx(0.30)

    # Expanded entertainment/eSports blacklist
    assert Gate1QuantFilter.is_polymarket_noise("Will Loki die in Avengers: Doomsday?") is True
    assert Gate1QuantFilter.is_polymarket_noise("PGL Major Singapore: Natus Vincere vs FaZe BO3") is True
    assert Gate1QuantFilter.is_polymarket_noise("Will Disney movie top weekend box office?") is True
    assert Gate1QuantFilter.is_polymarket_noise("Counter-Strike 2 NaVi BO5 winner") is True
    assert Gate1QuantFilter.is_polymarket_noise("Will Federal Reserve cut interest rates by 25 bps?") is False

    orch_on = BoltEngineOrchestrator(settings=settings_on)
    await orch_on.initialize()
    try:
        assert orch_on.gate3.get_venue_allocation_pct(VenueType.HYPERLIQUID) == Decimal("0.70")
        assert orch_on.gate3.get_venue_allocation_pct(VenueType.POLYMARKET) == Decimal("0.30")

        # Noise rejected pre-Gate-2 at $0 AI cost
        loki_anom = _make_pm_anomaly(
            "pm-loki", market_id="mkt-loki", question="Will Loki die in Avengers: Doomsday?", now_utc=t0
        )
        pgl_anom = _make_pm_anomaly(
            "pm-pgl", market_id="mkt-pgl", question="PGL Major Singapore: Natus Vincere winner?", now_utc=t0
        )
        assert (
            await orch_on.portfolio.filter_anomalies_pre_gate2(
                [loki_anom, pgl_anom], risk_engine=orch_on.gate3, now_utc=t0
            )
            == []
        )

        # Adaptive 240m stale-news cooldown after step2a-short-circuit vs 90m normal cooldown
        sc_anom = _make_pm_anomaly("pm-sc-1", market_id="mkt-sc", question="Will CPI fall below 2.4%?", now_utc=t0)
        await orch_on.anomaly_repo.save_anomaly(sc_anom, passed_gate2=False)
        await orch_on.verification_repo.save_verification(
            verification=_make_verif("pm-sc-1", prob=0.40, score=20, tier="NONE", risk_mult=Decimal("0.00")),
            raw_json_response=json.dumps({"step2b_provider": "step2a-short-circuit"}),
            is_paid_call=True,
            evaluated_at_utc=t0,
        )
        norm_anom = _make_pm_anomaly("pm-norm-1", market_id="mkt-norm", question="Will ECB hold rates?", now_utc=t0)
        await orch_on.anomaly_repo.save_anomaly(norm_anom, passed_gate2=False)
        await orch_on.verification_repo.save_verification(
            verification=_make_verif("pm-norm-1", prob=0.45, score=45, tier="NONE", risk_mult=Decimal("0.00")),
            raw_json_response=json.dumps({"step2b_provider": "gemini-decision-1"}),
            is_paid_call=True,
            evaluated_at_utc=t0,
        )
        # At +120m: normal PM market (90m cooldown) passes; short-circuited market (240m cooldown) stays BLOCKED!
        t_120m = t0 + timedelta(minutes=120)
        sc_retry_120 = _make_pm_anomaly("pm-sc-2", market_id="mkt-sc", question="Will CPI fall below 2.4%?", now_utc=t_120m)
        norm_retry_120 = _make_pm_anomaly("pm-norm-2", market_id="mkt-norm", question="Will ECB hold rates?", now_utc=t_120m)
        picked_120 = await orch_on.portfolio.filter_anomalies_pre_gate2(
            [sc_retry_120, norm_retry_120], risk_engine=orch_on.gate3, now_utc=t_120m
        )
        assert [a.symbol_or_market_id for a in picked_120] == ["mkt-norm"]

        # At +245m: short-circuited market finally unlocks
        t_245m = t0 + timedelta(minutes=245)
        sc_retry_245 = _make_pm_anomaly("pm-sc-3", market_id="mkt-sc", question="Will CPI fall below 2.4%?", now_utc=t_245m)
        picked_245 = await orch_on.portfolio.filter_anomalies_pre_gate2(
            [sc_retry_245], risk_engine=orch_on.gate3, now_utc=t_245m
        )
        assert [a.symbol_or_market_id for a in picked_245] == ["mkt-sc"]

        # Post-rebase implied R:R < 0.45 aborts with PM_RR_POST_REQUOTE_REJECT
        # Entry=0.40, prob=0.60 (edge=0.20 -> TP=0.40+0.17=0.57, SL=0.10 -> initial R:R = 0.17/0.30 = 0.567 >= 0.45)
        # Live quote moves +0.04 to 0.44 (<= 0.05 chase limit!), rebased SL=0.11, TP stays 0.57 ->
        # post-rebase R:R = (0.57 - 0.44)/(0.44 - 0.11) = 0.13 / 0.33 = 0.394 < 0.45 -> MUST ABORT!
        pm_rebase_anom = _make_pm_anomaly("pm-rr-1", market_id="mkt-rr", price=Decimal("0.40"), now_utc=t0)
        pm_rebase_ord = orch_on.gate3.size_polymarket_order(
            pm_rebase_anom,
            _make_verif("pm-rr-1", prob=0.60),
            account_equity_usd=Decimal("1000.00"),
        )
        assert pm_rebase_ord is not None
        assert pm_rebase_ord.take_profit_price == Decimal("0.57")

        def _pm_requote_handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).endswith("/midpoints"):
                return httpx.Response(200, json={"yes-mkt-rr": "0.44"})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(_pm_requote_handler)) as pm_http:
            orch_on.pm_client._client = pm_http
            orch_on.pm_client._external_client = True
            aborted = await orch_on._apply_live_requote_and_spike_guard(
                anomaly=pm_rebase_anom,
                order=pm_rebase_ord,
                started_monotonic=0.0,
            )
            assert aborted is None

        # Polymarket Stepped Profit-Lock Ratchet (+35% -> entry*1.05, +60% -> entry*1.25)
        await orch_on.anomaly_repo.save_anomaly(pm_rebase_anom, passed_gate2=True)
        pm_high_tp_ord = pm_rebase_ord.model_copy(update={"take_profit_price": Decimal("0.80")})
        opened_pm = await orch_on.portfolio.execute_approved_order(pm_high_tp_ord, now_utc=t0)
        assert opened_pm.entry_price == Decimal("0.40")
        assert opened_pm.stop_loss_price == Decimal("0.10")

        # +37.5% gain (0.55 >= 0.40 * 1.35 = 0.54) -> Stage 1 SL = 0.40 * 1.05 = 0.42
        await orch_on.portfolio.reconcile_open_positions(
            live_prices={},
            live_token_prices={"yes-mkt-rr": Decimal("0.55")},
            now_utc=t0 + timedelta(minutes=10),
        )
        pm_s1 = await orch_on.trade_repo.get_trade(opened_pm.order_id)
        assert pm_s1 is not None
        assert pm_s1.ratchet_stage == 1
        assert pm_s1.stop_loss_price == Decimal("0.42")

        # +65% gain (0.66 >= 0.40 * 1.60 = 0.64) -> Stage 2 SL = 0.40 * 1.25 = 0.50
        await orch_on.portfolio.reconcile_open_positions(
            live_prices={},
            live_token_prices={"yes-mkt-rr": Decimal("0.66")},
            now_utc=t0 + timedelta(minutes=20),
        )
        pm_s2 = await orch_on.trade_repo.get_trade(opened_pm.order_id)
        assert pm_s2 is not None
        assert pm_s2.ratchet_stage == 2
        assert pm_s2.stop_loss_price == Decimal("0.50")

        # Price crashes from +65% MFE down to 0.20 -> closes cleanly at Stage 2 profit lock (~0.49) as CLOSED_TP_TRAIL!
        await orch_on.portfolio.reconcile_open_positions(
            live_prices={},
            live_token_prices={"yes-mkt-rr": Decimal("0.20")},
            now_utc=t0 + timedelta(minutes=30),
        )
        pm_closed = await orch_on.trade_repo.get_trade(opened_pm.order_id)
        assert pm_closed is not None
        assert pm_closed.status == OrderStatus.CLOSED_TP_TRAIL
        assert pm_closed.realized_pnl_usd > Decimal("0")
    finally:
        await orch_on.shutdown()


@pytest.mark.asyncio
async def test_v213_self_calibrating_tier3_brier_unlock_and_tier_risk_caps(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 2.1:
    - TIER_1_HALF = 1.00% equity, TIER_2_FULL = 1.50% equity.
    - TIER_3_HIGH stays locked at 1.50% when N < 20 OR rolling Brier >= 0.22.
    - TIER_3_HIGH unlocks 1.875% ONLY when N >= 20 AND rolling Brier < 0.22.
    """
    db_file = tmp_path / "v213_tiers.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        t0 = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
        ledger_repo = AccountLedgerRepository(client)
        trade_repo = TradeRepository(client)
        risk_repo = RiskStateRepository(client)
        brier_repo = BrierRepository(client)
        await ledger_repo.initialize_ledger(Decimal("1000.00"), now_utc=t0)

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            brier_repo=brier_repo,
            enable_polymarket=False,
            starting_daily_equity_usd=Decimal("1000.00"),
        )
        anom = _make_hl_anomaly("tier-sol", symbol="SOL", price=Decimal("100.0"), atr_14=Decimal("1.25"), now_utc=t0)
        # delta_sl = 2.4 * 1.25 = 3.00 (3.0% within [0.5%, 3.5%])
        # On $1000 equity: max margin 25% = $250 -> 2x max notional = $500 (at 3% SL, max risk before cap = $15)
        # Use equity=$2000 so 1.875% = $37.50 needs $1250 notional? At 3% SL, $1000 notional = $30 max at 25% margin.
        # Use atr_14=1.40 (delta_sl=3.36, 3.36% <= 3.5%)? Max notional = 50% equity -> max risk = 50% * 3.36% = 1.68%!
        # Wait: let's check max_margin_allocation_per_trade_pct! With 0.25 margin * 2x = 0.50 notional, at 3.36% SL max risk is 1.68%.
        # With max_margin_allocation_per_trade_pct=0.40 in unit check, OR check resolve_tier_risk_pct directly + evaluate_and_size!
        pct_t1, unlocked_0 = engine.resolve_tier_risk_pct("TIER_1_HALF", Decimal("0.50"), 0, None)
        pct_t2, _ = engine.resolve_tier_risk_pct("TIER_2_FULL", Decimal("1.00"), 0, None)
        pct_t3_low_n, unlocked_low_n = engine.resolve_tier_risk_pct("TIER_3_HIGH", Decimal("1.25"), 19, 0.14)
        pct_t3_bad_brier, unlocked_bad = engine.resolve_tier_risk_pct("TIER_3_HIGH", Decimal("1.25"), 25, 0.22)
        pct_t3_good, unlocked_good = engine.resolve_tier_risk_pct("TIER_3_HIGH", Decimal("1.25"), 20, 0.18)

        assert pct_t1 == Decimal("0.010")
        assert pct_t2 == Decimal("0.015")
        assert pct_t3_low_n == Decimal("0.015") and unlocked_low_n is False
        assert pct_t3_bad_brier == Decimal("0.015") and unlocked_bad is False
        assert pct_t3_good == Decimal("0.01875") and unlocked_good is True

        # End-to-end with SQLite BrierRepository (use max_margin=0.40 so 2x margin cap doesn't mask 1.50% vs 1.875%)
        engine_e2e = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            brier_repo=brier_repo,
            enable_polymarket=False,
            max_margin_allocation_per_trade_pct=Decimal("0.40"),
            starting_daily_equity_usd=Decimal("1000.00"),
        )
        v_t1 = _make_verif("tier-sol", prob=0.60, score=60, tier="TIER_1_HALF", risk_mult=Decimal("0.50"))
        v_t2 = _make_verif("tier-sol", prob=0.65, score=72, tier="TIER_2_FULL", risk_mult=Decimal("1.00"))
        v_t3 = _make_verif("tier-sol", prob=0.72, score=86, tier="TIER_3_HIGH", risk_mult=Decimal("1.25"))

        ord_t1 = await engine_e2e.evaluate_and_size(anom, v_t1, now_utc=t0)
        ord_t2 = await engine_e2e.evaluate_and_size(anom, v_t2, now_utc=t0)
        ord_t3_locked = await engine_e2e.evaluate_and_size(anom, v_t3, now_utc=t0)
        assert ord_t1 is not None and ord_t2 is not None and ord_t3_locked is not None
        assert ord_t1.risk_amount_usd <= Decimal("10.00") and ord_t1.risk_amount_usd >= Decimal("9.90")
        assert ord_t2.risk_amount_usd <= Decimal("15.00") and ord_t2.risk_amount_usd >= Decimal("14.90")
        # Locked TIER_3_HIGH MUST match TIER_2_FULL (1.50% = $15.00), NOT 1.875%!
        assert ord_t3_locked.risk_amount_usd == ord_t2.risk_amount_usd

        # Seed 19 well-calibrated Brier predictions (still < 20 -> remains LOCKED)
        for i in range(19):
            await brier_repo.record_prediction(
                BrierTrackingDTO(
                    prediction_id=f"brier-cal-{i}",
                    anomaly_id=f"anom-cal-{i}",
                    predicted_prob=0.70,
                    actual_outcome=1,
                    brier_score_component=0.09,
                    recorded_at_utc=t0 - timedelta(hours=i + 1),
                )
            )
        ord_t3_19 = await engine_e2e.evaluate_and_size(anom, v_t3, now_utc=t0)
        assert ord_t3_19 is not None and ord_t3_19.risk_amount_usd == ord_t2.risk_amount_usd

        # Seed 20th well-calibrated prediction (N=20, mean Brier=0.09 < 0.22 -> UNLOCKS 1.875% = $18.75!)
        await brier_repo.record_prediction(
            BrierTrackingDTO(
                prediction_id="brier-cal-19",
                anomaly_id="anom-cal-19",
                predicted_prob=0.70,
                actual_outcome=1,
                brier_score_component=0.09,
                recorded_at_utc=t0 - timedelta(minutes=30),
            )
        )
        ord_t3_unlocked = await engine_e2e.evaluate_and_size(anom, v_t3, now_utc=t0)
        assert ord_t3_unlocked is not None
        assert ord_t3_unlocked.risk_amount_usd <= Decimal("18.75")
        assert ord_t3_unlocked.risk_amount_usd >= Decimal("18.60")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v213_portfolio_open_risk_cap_be_zero_risk_scaling_and_drop(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 2.2:
    - Open risk cap = 6.0% of equity ($60 on $1000).
    - BE-ratcheted open positions (ratchet_stage >= 1 at/above entry) count as $0.00 risk.
    - Partial room >= 0.75% ($10 left) scales new trade risk down cleanly to $10.00.
    - Room < 0.75% ($5 left) drops cleanly with PORTFOLIO_RISK_CAP_REACHED (drop_code=RISK_CAP).
    """
    db_file = tmp_path / "v213_risk_cap.db"
    tel_file = tmp_path / "v213_risk_cap.jsonl"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        t0 = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
        ledger_repo = AccountLedgerRepository(client)
        trade_repo = TradeRepository(client)
        anom_repo = AnomalyRepository(client)
        risk_repo = RiskStateRepository(client)
        tel_bus = TelemetryEventBus(events_path=str(tel_file))
        await ledger_repo.initialize_ledger(Decimal("1000.00"), now_utc=t0)

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            enable_polymarket=False,
            max_portfolio_open_risk_pct=Decimal("0.060"),
            starting_daily_equity_usd=Decimal("1000.00"),
            telemetry_bus=tel_bus,
        )

        # Create 2 unprotected trades risking $25 each ($50 total) + 1 BE-ratcheted trade ($0 risk!)
        for idx, (sym, sl_px, stage) in enumerate(
            [
                ("ETH", Decimal("97.00"), 0),     # risk = 3 * 8.3333 = $25.00
                ("AVAX", Decimal("97.00"), 0),    # risk = $25.00
                ("HYPE", Decimal("100.50"), 1),   # stage=1 above entry -> $0.00 open risk!
            ]
        ):
            a = _make_hl_anomaly(f"a-{idx}", symbol=sym, price=Decimal("100.0"), atr_14=Decimal("1.25"), now_utc=t0)
            await anom_repo.save_anomaly(a, passed_gate2=True)
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"ord-open-{idx}",
                    anomaly_id=f"a-{idx}",
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id=sym,
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.OPEN,
                    entry_price=Decimal("100.00"),
                    stop_loss_price=sl_px,
                    initial_stop_loss_price=Decimal("97.00"),
                    take_profit_price=Decimal("112.00"),
                    position_size_usd=Decimal("833.33"),
                    position_size_units=Decimal("8.3333"),
                    margin_locked_usd=Decimal("100.00"),
                    opened_at_utc=t0,
                    ratchet_stage=stage,
                )
            )

        open_trades = await trade_repo.list_open_trades()
        open_risk = engine.compute_portfolio_open_risk_usd(open_trades)
        assert float(open_risk) == pytest.approx(50.0, abs=0.05)

        # Remaining risk budget = $60 - $50 = $10.00 (>= $7.50 0.75% floor) -> scales TIER_2 ($15) down to $10.00!
        cand_scale = _make_hl_anomaly("a-scale", symbol="SOL", price=Decimal("100.0"), atr_14=Decimal("1.25"), now_utc=t0)
        ord_scaled = await engine.evaluate_and_size(
            cand_scale,
            _make_verif("a-scale", prob=0.68, tier="TIER_2_FULL"),
            account_equity_usd=Decimal("1000.00"),
            available_margin_usd=Decimal("500.00"),
            now_utc=t0,
        )
        assert ord_scaled is not None
        assert ord_scaled.risk_amount_usd <= Decimal("10.00")
        assert ord_scaled.risk_amount_usd >= Decimal("9.90")

        # Add $5 more open risk -> $55 used, only $5 remaining (< $7.50 floor) -> MUST DROP with RISK_CAP!
        a_extra = _make_hl_anomaly("a-extra", symbol="SUI", price=Decimal("100.0"), atr_14=Decimal("1.25"), now_utc=t0)
        await anom_repo.save_anomaly(a_extra, passed_gate2=True)
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-open-extra",
                anomaly_id="a-extra",
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="SUI",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.OPEN,
                entry_price=Decimal("100.00"),
                stop_loss_price=Decimal("97.00"),
                initial_stop_loss_price=Decimal("97.00"),
                take_profit_price=Decimal("112.00"),
                position_size_usd=Decimal("166.67"),
                position_size_units=Decimal("1.6667"),
                margin_locked_usd=Decimal("83.33"),
                opened_at_utc=t0,
                ratchet_stage=0,
            )
        )
        cand_drop = _make_hl_anomaly("a-drop", symbol="DOGE", price=Decimal("100.0"), atr_14=Decimal("1.25"), now_utc=t0)
        ord_dropped = await engine.evaluate_and_size(
            cand_drop,
            _make_verif("a-drop", prob=0.68, tier="TIER_2_FULL"),
            account_equity_usd=Decimal("1000.00"),
            available_margin_usd=Decimal("500.00"),
            now_utc=t0,
        )
        assert ord_dropped is None
        evts = [json.loads(ln) for ln in tel_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(
            e["stage"] == "GATE3_RISK"
            and e["outcome"] == "DROP"
            and "PORTFOLIO_RISK_CAP_REACHED" in e["reason"]
            and e["metrics"].get("drop_code") == "RISK_CAP"
            for e in evts
        )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v213_hl_vwap_zscore_cap_sl_bounds_and_4h_sl_whipsaw_cooldown(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 3.1, 3.2, 3.3:
    - Engine A rejects |vwap_z| > 1.5 while Engine B still passes at |vwap_z| >= 2.0.
    - HL_MAX_SL_DISTANCE_PCT=0.035 & HL_MIN_SL_DISTANCE_PCT=0.005 reject pre-Gate-2
      ($0 AI cost) and post-rebase Gate 3.
    - SYMBOL_SL_COOLDOWN_HOURS=4 blocks re-entry after CLOSED_SL, does NOT block after
      CLOSED_BE or CLOSED_TP_TRAIL.
    """
    t0 = datetime(2026, 12, 19, 14, 0, 0, tzinfo=timezone.utc)
    now_ms = int(t0.timestamp() * 1000)

    # 1. Engine A VWAP z-score cap at 1.5 vs Engine B untouched at >= 2.0
    g1_default = Gate1QuantFilter()
    assert g1_default._max_breakout_vwap_zscore == pytest.approx(1.5)
    g1_wide = Gate1QuantFilter(hl_max_breakout_vwap_zscore=2.4)

    # Construct 230 15m candles where current_px sits at ~1.8 VWAP std above VWAP
    candles_18 = _build_15m_hl_candles_for_zscore(
        now_utc=t0, base_price=100.0, final_price=101.0, trend_up=True
    )
    asset_probe = HyperliquidAssetContextDTO(
        coin="SOL",
        asset_index=0,
        sz_decimals=2,
        max_leverage=20,
        day_ntl_vlm=Decimal("50000000"),
        funding_hourly=-0.00002,
        open_interest=500000.0,
        mark_px=Decimal("101.0"),
        mid_px=Decimal("101.0"),
        oracle_px=Decimal("101.0"),
        prev_day_px=Decimal("99.5"),
    )
    probe_metrics = g1_default.compute_asset_microstructure_metrics(
        asset=asset_probe, candles_15m=candles_18, oi_delta_1h_pct=0.06, now_ms=now_ms
    )
    # Pick an exact mid_px that sits at z = +1.80 above daily_vwap
    vwap_val = probe_metrics["daily_vwap"]
    vwap_std = probe_metrics["daily_vwap_std"]
    px_z18 = (vwap_val + Decimal("1.80") * vwap_std).quantize(Decimal("0.0001"))
    px_z11 = (vwap_val + Decimal("1.10") * vwap_std).quantize(Decimal("0.0001"))

    asset_z18 = asset_probe.model_copy(update={"mid_px": px_z18, "mark_px": px_z18, "oracle_px": px_z18})
    asset_z11 = asset_probe.model_copy(update={"mid_px": px_z11, "mark_px": px_z11, "oracle_px": px_z11})

    # z=1.80 rejected by default 1.5 cap, accepted by 2.4 override
    assert (
        g1_default.evaluate_hyperliquid_asset(
            asset_z18, candles_18, oi_delta_1h_pct=0.06, btc_1h_return_pct=0.01, now_ms=now_ms
        )
        is None
    )
    assert (
        g1_wide.evaluate_hyperliquid_asset(
            asset_z18, candles_18, oi_delta_1h_pct=0.06, btc_1h_return_pct=0.01, now_ms=now_ms
        )
        is not None
    )
    # z=1.10 accepted by default 1.5 cap
    assert (
        g1_default.evaluate_hyperliquid_asset(
            asset_z11, candles_18, oi_delta_1h_pct=0.06, btc_1h_return_pct=0.01, now_ms=now_ms
        )
        is not None
    )

    # Engine B still triggers at |vwap_z| >= 2.0 (untouched by Engine A 1.5 cap)
    assert g1_default._mean_rev_min_vwap_z == pytest.approx(2.0)

    # 2. SL distance bounds ([0.5%, 3.5%]) pre-Gate-2 & post-rebase Gate 3 + 4h SL whipsaw cooldown
    db_file = tmp_path / "v213_hygiene.db"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=False,
        PAPER_INITIAL_EQUITY_USD=Decimal("1000.00"),
        SQLITE_DB_PATH=str(db_file),
        LOGS_DIR=str(tmp_path / "logs_hyg"),
        TELEMETRY_EVENTS_PATH=str(tmp_path / "tel_hyg.jsonl"),
        DEEPSEEK_API_KEY="MOCK",
    )
    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        # Wide SL: 2.4 * 2.0 / 100 = 4.8% > 3.5% -> rejected pre-Gate-2 ($0 AI) & Gate 3
        wide_anom = _make_hl_anomaly("hl-wide", symbol="WLD", price=Decimal("100.0"), atr_14=Decimal("2.0"), now_utc=t0)
        # Tight SL: 2.4 * 0.15 / 100 = 0.36% < 0.5% -> rejected pre-Gate-2 & Gate 3
        tight_anom = _make_hl_anomaly("hl-tight", symbol="XPL", price=Decimal("100.0"), atr_14=Decimal("0.15"), now_utc=t0)
        # Clean SL: 2.4 * 1.0 / 100 = 2.4% in [0.5%, 3.5%] -> passes
        clean_anom = _make_hl_anomaly("hl-clean", symbol="SOL", price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0)

        picked = await orch.portfolio.filter_anomalies_pre_gate2(
            [wide_anom, tight_anom, clean_anom], risk_engine=orch.gate3, now_utc=t0
        )
        assert [a.symbol_or_market_id for a in picked] == ["SOL"]
        assert orch.gate3.size_hyperliquid_order(wide_anom, _make_verif("hl-wide"), Decimal("1000.0")) is None
        assert orch.gate3.size_hyperliquid_order(tight_anom, _make_verif("hl-tight"), Decimal("1000.0")) is None

        # Post-rebase SL bounds check: entry starts at 100 with sl_dist=3.48 (3.48% <= 3.5%),
        # live quote drops to 98.0 (-2% favorable) -> rebased sl_dist/fill_px = 3.48 / 98.0 = 3.55% > 3.5% -> REJECT!
        edge_anom = _make_hl_anomaly("hl-edge", symbol="NEAR", price=Decimal("100.0"), atr_14=Decimal("1.45"), now_utc=t0)
        edge_ord = orch.gate3.size_hyperliquid_order(edge_anom, _make_verif("hl-edge"), Decimal("1000.0"))
        assert edge_ord is not None  # 2.4 * 1.45 = 3.48% <= 3.5%

        def _hl_rebase_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=[
                    {"universe": [{"name": "NEAR", "szDecimals": 2, "maxLeverage": 20}]},
                    [
                        {
                            "dayNtlVlm": "50000000",
                            "funding": "0.00001",
                            "openInterest": "100000",
                            "markPx": "98.00",
                            "midPx": "98.00",
                            "oraclePx": "98.00",
                            "prevDayPx": "100.00",
                        }
                    ],
                ],
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_hl_rebase_handler)) as hl_http:
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            post_res = await orch._apply_live_requote_and_spike_guard(
                anomaly=edge_anom, order=edge_ord, started_monotonic=0.0
            )
            assert post_res is None

        # 3. 4h Post-SL Whipsaw Cooldown (ONLY genuine CLOSED_SL blocks; CLOSED_BE & CLOSED_TP_TRAIL do NOT)
        for sym, status, reason in [
            ("ALGO", OrderStatus.CLOSED_SL, "STOP_LOSS_HIT"),
            ("ETH", OrderStatus.CLOSED_BE, "TRAILING_BE_HIT"),
            ("AVAX", OrderStatus.CLOSED_TP_TRAIL, "TRAILING_PROFIT_LOCK_HIT"),
        ]:
            a = _make_hl_anomaly(f"a-cd-{sym}", symbol=sym, price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0 - timedelta(hours=3))
            await orch.anomaly_repo.save_anomaly(a, passed_gate2=True)
            await orch.trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"ord-cd-{sym}",
                    anomaly_id=a.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id=sym,
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=status,
                    entry_price=Decimal("100.0"),
                    exit_price=Decimal("97.6") if status == OrderStatus.CLOSED_SL else Decimal("101.0"),
                    stop_loss_price=Decimal("97.6"),
                    initial_stop_loss_price=Decimal("97.6"),
                    take_profit_price=Decimal("109.6"),
                    position_size_usd=Decimal("100.0"),
                    position_size_units=Decimal("1.0"),
                    realized_pnl_usd=Decimal("-2.40") if status == OrderStatus.CLOSED_SL else Decimal("0.50"),
                    close_reason=reason,
                    opened_at_utc=t0 - timedelta(hours=3),
                    closed_at_utc=t0 - timedelta(hours=2),
                )
            )

        # At t0 (2h after closes): ALGO blocked in BOTH LONG and SHORT; ETH (BE) & AVAX (TP_TRAIL) pass!
        algo_long = _make_hl_anomaly("cd-algo-l", symbol="ALGO", direction=SignalDirection.LONG, now_utc=t0)
        algo_short = _make_hl_anomaly("cd-algo-s", symbol="ALGO", direction=SignalDirection.SHORT, now_utc=t0)
        eth_re = _make_hl_anomaly("cd-eth", symbol="ETH", now_utc=t0)
        avax_re = _make_hl_anomaly("cd-avax", symbol="AVAX", now_utc=t0)

        passed_cd = await orch.portfolio.filter_anomalies_pre_gate2(
            [algo_long, algo_short, eth_re, avax_re], risk_engine=orch.gate3, now_utc=t0
        )
        assert {a.symbol_or_market_id for a in passed_cd} == {"ETH", "AVAX"}
        assert await orch.gate3.evaluate_and_size(algo_short, _make_verif("cd-algo-s"), now_utc=t0) is None

        # After 4h+ (t0 + 2h05m = 4h05m since close): ALGO unlocks cleanly!
        t_after_4h = t0 + timedelta(hours=2, minutes=5)
        algo_unlocked = _make_hl_anomaly("cd-algo-ok", symbol="ALGO", now_utc=t_after_4h)
        assert (
            await orch.gate3.evaluate_and_size(algo_unlocked, _make_verif("cd-algo-ok"), now_utc=t_after_4h)
            is not None
        )
    finally:
        await orch.shutdown()


@pytest.mark.asyncio
async def test_v213_adaptive_btc_4h_regime_soft_scaling_and_fail_open(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 3.4:
    - SEVERE_BEAR scales MOMENTUM_BREAKOUT LONG to 0.50x without hard-blocking;
      SHORT and MEAN_REVERSION_SQUEEZE stay 1.00x.
    - SEVERE_BULL symmetrically scales MOMENTUM_BREAKOUT SHORT to 0.50x.
    - API failure during refresh_btc_4h_regime() fails open to NEUTRAL and emits REGIME_STATUS.
    """
    t0 = datetime(2026, 12, 19, 16, 0, 0, tzinfo=timezone.utc)

    # 1. Pure BTC 4H Regime classifier
    bear_closes = [100000.0] * 93 + [99500.0, 99000.0, 98500.0, 98000.0, 97500.0, 97000.0, 96500.0]
    bear_snap = compute_btc_4h_regime(_build_1h_btc_candles(bear_closes, t0), now_utc=t0)
    assert bear_snap.state == BtcRegimeState.SEVERE_BEAR
    assert bear_snap.ema20_4h is not None and bear_snap.btc_price is not None
    assert bear_snap.btc_price < bear_snap.ema20_4h
    assert bear_snap.btc_6h_chg_pct is not None and bear_snap.btc_6h_chg_pct <= -2.5

    bull_closes = [100000.0] * 93 + [100500.0, 101000.0, 101500.0, 102000.0, 102500.0, 103000.0, 103500.0]
    bull_snap = compute_btc_4h_regime(_build_1h_btc_candles(bull_closes, t0), now_utc=t0)
    assert bull_snap.state == BtcRegimeState.SEVERE_BULL

    flat_closes = [100000.0] * 100
    neut_snap = compute_btc_4h_regime(_build_1h_btc_candles(flat_closes, t0), now_utc=t0)
    assert neut_snap.state == BtcRegimeState.NEUTRAL

    # 2. Soft risk scaling in Gate3RiskEngine (0.50x counter-trend Engine A; 1.00x with-trend & Engine B)
    engine = Gate3RiskEngine(enable_polymarket=False, max_margin_allocation_per_trade_pct=Decimal("0.40"))
    equity = Decimal("1000.00")
    verif = _make_verif("reg-1", prob=0.68, tier="TIER_2_FULL")

    long_a = _make_hl_anomaly("reg-la", direction=SignalDirection.LONG, strategy=StrategyType.MOMENTUM_BREAKOUT, atr_14=Decimal("1.25"))
    short_a = _make_hl_anomaly("reg-sa", direction=SignalDirection.SHORT, strategy=StrategyType.MOMENTUM_BREAKOUT, atr_14=Decimal("1.25"))
    long_b = _make_hl_anomaly("reg-lb", direction=SignalDirection.LONG, strategy=StrategyType.MEAN_REVERSION_SQUEEZE, atr_14=Decimal("1.25"))

    ord_la_neut = engine.size_hyperliquid_order(long_a, verif, equity, btc_regime=neut_snap)
    ord_la_bear = engine.size_hyperliquid_order(long_a, verif, equity, btc_regime=bear_snap)
    ord_sa_bear = engine.size_hyperliquid_order(short_a, verif, equity, btc_regime=bear_snap)
    ord_lb_bear = engine.size_hyperliquid_order(long_b, verif, equity, btc_regime=bear_snap)
    ord_sa_bull = engine.size_hyperliquid_order(short_a, verif, equity, btc_regime=bull_snap)
    ord_la_bull = engine.size_hyperliquid_order(long_a, verif, equity, btc_regime=bull_snap)

    assert ord_la_neut is not None and ord_la_bear is not None
    assert ord_sa_bear is not None and ord_lb_bear is not None
    assert ord_sa_bull is not None and ord_la_bull is not None

    # SEVERE_BEAR halves Engine A LONG risk (~$7.50 vs ~$15.00) while keeping SHORT & Engine B at 1.00x (~$15.00)!
    assert ord_la_bear.risk_amount_usd == pytest.approx(Decimal("7.50"), abs=Decimal("0.20"))
    assert ord_la_neut.risk_amount_usd == pytest.approx(Decimal("15.00"), abs=Decimal("0.20"))
    assert ord_sa_bear.risk_amount_usd == pytest.approx(Decimal("15.00"), abs=Decimal("0.20"))
    assert ord_lb_bear.risk_amount_usd == pytest.approx(Decimal("15.00"), abs=Decimal("0.20"))
    # SEVERE_BULL symmetrically halves Engine A SHORT while keeping LONG at 1.00x
    assert ord_sa_bull.risk_amount_usd == pytest.approx(Decimal("7.50"), abs=Decimal("0.20"))
    assert ord_la_bull.risk_amount_usd == pytest.approx(Decimal("15.00"), abs=Decimal("0.20"))

    # 3. Orchestrator API failure fails-open to NEUTRAL and emits REGIME_STATUS telemetry
    tel_file = tmp_path / "regime_tel.jsonl"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=False,
        SQLITE_DB_PATH=str(tmp_path / "regime_failopen.db"),
        LOGS_DIR=str(tmp_path / "logs_reg"),
        TELEMETRY_EVENTS_PATH=str(tel_file),
        DEEPSEEK_API_KEY="MOCK",
    )
    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        def _fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="Upstream unavailable")

        async with httpx.AsyncClient(transport=httpx.MockTransport(_fail_handler)) as fail_http:
            orch.hl_client._client = fail_http
            orch.hl_client._external_client = True
            orch.hl_client._max_retries = 1
            snap_fail = await orch.refresh_btc_4h_regime(now_utc=t0)
            assert snap_fail.state == BtcRegimeState.NEUTRAL
            assert orch.gate3.get_btc_regime() is not None
            assert orch.gate3.get_btc_regime().state == BtcRegimeState.NEUTRAL  # type: ignore[union-attr]

        evts = [json.loads(ln) for ln in tel_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(e["stage"] == "REGIME_STATUS" and e["metrics"]["state"] == "NEUTRAL" for e in evts)
    finally:
        await orch.shutdown()


@pytest.mark.asyncio
async def test_v213_paper_sl_trigger_fill_ltc_regression_no_double_deduction_and_be_buffer(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 4.1, 4.2, 4.3:
    - Exact LTC forensic regression: entry=40.872, ratchet_stage=2, SL=41.291, live_price=40.5815,
      PAPER_SL_TRIGGER_SLIPPAGE_BPS=8.0 -> exits at 41.258, positive realized_pnl_usd with
      ZERO double-deduction of slippage, slippage_est_usd == abs(41.291 - 41.258) * units,
      classified CLOSED_TP_TRAIL with Brier actual_outcome=1.
    - Stage 1 0.15R / 20 bps fee-covering floor finishes >= $0.00 net PnL as CLOSED_BE (actual_outcome=None).
    """
    db_file = tmp_path / "v213_ltc_fix.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        t0 = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
        ledger_repo = AccountLedgerRepository(client)
        trade_repo = TradeRepository(client)
        brier_repo = BrierRepository(client)
        anom_repo = AnomalyRepository(client)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=t0)

        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            PAPER_SL_TRIGGER_SLIPPAGE_BPS=8.0,
            SQLITE_DB_PATH=str(db_file),
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            brier_repo=brier_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )

        # 1. Exact LTC forensic regression
        ltc_anom = _make_hl_anomaly("anom-ltc-17dec", symbol="LTC", price=Decimal("40.872"), atr_14=Decimal("0.30"), now_utc=t0)
        await anom_repo.save_anomaly(ltc_anom, passed_gate2=True)
        ltc_units = Decimal("1.00")
        ltc_entry_fee = pmgr.compute_taker_fee_usd(VenueType.HYPERLIQUID, Decimal("40.872") * ltc_units)
        await ledger_repo.lock_margin_and_deduct_entry_fee(Decimal("20.436"), ltc_entry_fee, now_utc=t0)
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-ltc-17dec",
                anomaly_id="anom-ltc-17dec",
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="LTC",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.OPEN,
                entry_price=Decimal("40.872"),
                stop_loss_price=Decimal("41.291"),
                initial_stop_loss_price=Decimal("40.272"),
                take_profit_price=Decimal("43.272"),
                position_size_usd=Decimal("40.87"),
                position_size_units=ltc_units,
                fees_paid_usd=ltc_entry_fee,
                slippage_est_usd=Decimal("0.050000"),  # Entry slippage must NOT be double-subtracted!
                margin_locked_usd=Decimal("20.436000"),
                sz_decimals=2,
                trailing_be_activated=True,
                ratchet_stage=2,
                opened_at_utc=t0,
            )
        )
        await brier_repo.record_prediction(
            BrierTrackingDTO(
                prediction_id="brier-ord-ltc-17dec",
                anomaly_id="anom-ltc-17dec",
                predicted_prob=0.65,
                recorded_at_utc=t0,
            )
        )

        # Live price drops to 40.5815 (60s-later gap below SL 41.291)
        closed_ltc = await pmgr.reconcile_open_positions(
            live_prices={"LTC": Decimal("40.5815")},
            now_utc=t0 + timedelta(minutes=5),
        )
        assert len(closed_ltc) == 1
        rec = closed_ltc[0]
        assert rec.exit_price == Decimal("41.258")
        assert rec.status == OrderStatus.CLOSED_TP_TRAIL
        assert rec.close_reason == "TRAILING_PROFIT_LOCK_HIT"
        assert rec.realized_pnl_usd > Decimal("0")

        # Anti-double-count proof: realized_pnl_usd == (exit_price - entry_price)*units - total_fees EXACTLY
        expected_gross = (Decimal("41.258") - Decimal("40.872")) * ltc_units
        expected_net = (expected_gross - rec.fees_paid_usd).quantize(Decimal("0.000001"))
        assert rec.realized_pnl_usd == expected_net
        # Telemetry slippage records exact abs(SL - exit) * units
        expected_slip_tel = (abs(Decimal("41.291") - Decimal("41.258")) * ltc_units).quantize(Decimal("0.000001"))
        assert rec.slippage_est_usd == expected_slip_tel

        # Brier resolved as actual_outcome = 1
        async with client.session() as conn:
            cur = await conn.execute(
                "SELECT actual_outcome, brier_score_component FROM brier_tracking WHERE prediction_id = 'brier-ord-ltc-17dec'"
            )
            b_row = await cur.fetchone()
            await cur.close()
        assert b_row is not None and int(b_row["actual_outcome"]) == 1

        # 2. Stage 1 BE Buffer (0.15R & >= 20 bps fee floor): tight SL trade still locks >= +20 bps & exits >= $0 as CLOSED_BE
        zec_anom = _make_hl_anomaly("anom-zec-be", symbol="ZEC", price=Decimal("100.0"), atr_14=Decimal("0.30"), now_utc=t0)
        await anom_repo.save_anomaly(zec_anom, passed_gate2=True)
        # 1R = 0.72 -> 0.15R = 0.108 < 20 bps floor (0.20) -> Stage 1 MUST lock at 100.20!
        zec_entry_fee = pmgr.compute_taker_fee_usd(VenueType.HYPERLIQUID, Decimal("50.00"))
        await ledger_repo.lock_margin_and_deduct_entry_fee(Decimal("25.00"), zec_entry_fee, now_utc=t0)
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-zec-be",
                anomaly_id="anom-zec-be",
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="ZEC",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.OPEN,
                entry_price=Decimal("100.0"),
                stop_loss_price=Decimal("99.28"),
                initial_stop_loss_price=Decimal("99.28"),
                take_profit_price=Decimal("102.88"),
                position_size_usd=Decimal("50.00"),
                position_size_units=Decimal("0.50"),
                fees_paid_usd=zec_entry_fee,
                slippage_est_usd=Decimal("0.010000"),
                margin_locked_usd=Decimal("25.000000"),
                sz_decimals=2,
                ratchet_stage=0,
                opened_at_utc=t0,
            )
        )
        await brier_repo.record_prediction(
            BrierTrackingDTO(
                prediction_id="brier-ord-zec-be",
                anomaly_id="anom-zec-be",
                predicted_prob=0.65,
                recorded_at_utc=t0,
            )
        )
        # Hit +1.05R (100.76) -> Stage 1 triggers with 20 bps floor -> SL = 100.20
        await pmgr.reconcile_open_positions(
            live_prices={"ZEC": Decimal("100.76")},
            now_utc=t0 + timedelta(minutes=10),
        )
        zec_s1 = await trade_repo.get_trade("ord-zec-be")
        assert zec_s1 is not None
        assert zec_s1.ratchet_stage == 1
        assert zec_s1.stop_loss_price == Decimal("100.2")

        # Pull back below 100.2 -> paper SL trigger at 100.2 * (1 - 0.0008) = 100.12 -> net PnL >= $0 & CLOSED_BE!
        await pmgr.reconcile_open_positions(
            live_prices={"ZEC": Decimal("99.80")},
            now_utc=t0 + timedelta(minutes=15),
        )
        zec_closed = await trade_repo.get_trade("ord-zec-be")
        assert zec_closed is not None
        assert zec_closed.status == OrderStatus.CLOSED_BE
        assert zec_closed.close_reason == "TRAILING_BE_HIT"
        assert zec_closed.realized_pnl_usd >= Decimal("0")

        # Brier stays unresolved (NULL) for CLOSED_BE
        async with client.session() as conn:
            cur = await conn.execute(
                "SELECT actual_outcome, brier_score_component FROM brier_tracking WHERE prediction_id = 'brier-ord-zec-be'"
            )
            be_row = await cur.fetchone()
            await cur.close()
        assert be_row is not None and be_row["actual_outcome"] is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v213_smart_circuit_breaker_8h_preserves_protected_winners_paper_and_live(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 5:
    1. CIRCUIT_BREAKER_HOURS=8 sets lockout to 8h (not 24h).
    2. Rule 2 drawdown force-closes unprotected/losing positions (SOL) while PRESERVING
       profitable protected winners (AVAX with ratchet_stage >= 1 and uPnL >= 0), and in
       LIVE mode NEVER cancels the preserved winner's exchange SL/TP trigger orders!
    """
    t0 = datetime(2026, 12, 18, 17, 32, 0, tzinfo=timezone.utc)

    # 1. PAPER mode Smart CB test (exact AVAX scenario)
    db_paper = tmp_path / "v213_cb_paper.db"
    settings_p = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=False,
        CIRCUIT_BREAKER_HOURS=8,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_paper),
        LOGS_DIR=str(tmp_path / "logs_cbp"),
        TELEMETRY_EVENTS_PATH=str(tmp_path / "tel_cbp.jsonl"),
        DEEPSEEK_API_KEY="MOCK",
    )
    orch_p = BoltEngineOrchestrator(settings=settings_p)
    await orch_p.initialize()
    try:
        # Seed 2 open positions: AVAX protected winner (+$0.31, stage=1) + SOL losing unprotected (-$5.50, stage=0)
        for oid, sym, entry, sl, tp, units, stage in [
            ("ord-avax-win", "AVAX", Decimal("5.934"), Decimal("5.9413"), Decimal("6.50"), Decimal("5.0"), 1),
            ("ord-sol-lose", "SOL", Decimal("100.00"), Decimal("97.00"), Decimal("112.00"), Decimal("1.0"), 0),
        ]:
            a = _make_hl_anomaly(f"a-{oid}", symbol=sym, price=entry, atr_14=Decimal("0.05"), now_utc=t0 - timedelta(hours=1))
            await orch_p.anomaly_repo.save_anomaly(a, passed_gate2=True)
            await orch_p.trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=oid,
                    anomaly_id=a.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id=sym,
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.OPEN,
                    entry_price=entry,
                    stop_loss_price=sl,
                    initial_stop_loss_price=entry * Decimal("0.98"),
                    take_profit_price=tp,
                    position_size_usd=(entry * units).quantize(Decimal("0.01")),
                    position_size_units=units,
                    margin_locked_usd=((entry * units) / Decimal("2")).quantize(Decimal("0.000001")),
                    trailing_be_activated=(stage >= 1),
                    ratchet_stage=stage,
                    opened_at_utc=t0 - timedelta(hours=1),
                )
            )

        orch_p._latest_live_prices = {"AVAX": Decimal("5.996"), "SOL": Decimal("94.50")}
        upnl = await orch_p.portfolio.calculate_unrealized_pnl(orch_p._latest_live_prices)
        # AVAX uPnL = +0.31, SOL uPnL = -5.50 -> net -5.19 <= -5.0% daily drawdown!
        cb = await orch_p.gate3.check_circuit_breaker(
            current_equity_usd=Decimal("100.00"),
            unrealized_pnl_usd=upnl,
            now_utc=t0,
        )
        assert cb.is_active is True

        # Verify 8h cooldown (NOT 24h!)
        rs = await orch_p.risk_state_repo.get_or_init_risk_state(now_utc=t0)
        assert rs.circuit_breaker_until_utc == t0 + timedelta(hours=8)

        # Verify SOL closed for protection while AVAX protected winner remains OPEN!
        avax_after = await orch_p.trade_repo.get_trade("ord-avax-win")
        sol_after = await orch_p.trade_repo.get_trade("ord-sol-lose")
        assert avax_after is not None and avax_after.status == OrderStatus.OPEN
        assert sol_after is not None and sol_after.status == OrderStatus.CLOSED_MANUAL
    finally:
        await orch_p.shutdown()

    # 2. LIVE mode Smart CB: cancels non-protected orders, flattens SOL, preserves AVAX + AVAX SL/TP OIDs!
    db_live = tmp_path / "v213_cb_live.db"
    client_l = SQLiteClient(str(db_live))
    await client_l.initialize()
    try:
        ledger_l = AccountLedgerRepository(client_l)
        trade_l = TradeRepository(client_l)
        anom_l = AnomalyRepository(client_l)
        await ledger_l.initialize_ledger(Decimal("100.00"), now_utc=t0)

        cancelled_oids: List[tuple[str, str]] = []
        cancel_all_called = {"count": 0}
        flattened_coins: List[str] = []

        class _MockLiveHL:
            async def cancel_all_open_orders(self, **kwargs: Any) -> int:
                cancel_all_called["count"] += 1
                return 0

            async def fetch_open_orders(self, **kwargs: Any) -> List[Dict[str, Any]]:
                return [
                    {"coin": "AVAX", "oid": 9001, "reduceOnly": True, "isTrigger": True},   # AVAX SL (MUST KEEP!)
                    {"coin": "AVAX", "oid": 9002, "reduceOnly": True, "isTrigger": True},   # AVAX TP (MUST KEEP!)
                    {"coin": "SOL", "oid": 9003, "reduceOnly": True, "isTrigger": True},    # SOL SL (CANCEL)
                    {"coin": "ETH", "oid": 9004, "reduceOnly": False, "isTrigger": False},  # Resting entry (CANCEL)
                ]

            async def cancel_order(self, symbol: str, oid: Any, **kwargs: Any) -> Dict[str, Any]:
                cancelled_oids.append((symbol, str(oid)))
                return {"status": "ok"}

            async def close_position_market(self, symbol: str, **kwargs: Any) -> Dict[str, Any]:
                flattened_coins.append(symbol)
                return {"status": "ok", "avg_px": str(kwargs.get("reference_price", "94.5"))}

            async def fetch_meta_and_asset_ctxs(self) -> List[Any]:
                return []

            async def fetch_clearinghouse_state(self) -> Dict[str, Any]:
                return {
                    "assetPositions": [
                        {"position": {"coin": "AVAX", "szi": "5.0", "entryPx": "5.934"}},
                    ]
                }

        settings_l = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            SQLITE_DB_PATH=str(db_live),
        )
        pmgr_l = PortfolioManager(
            settings=settings_l,
            trade_repo=trade_l,
            ledger_repo=ledger_l,
            anomaly_repo=anom_l,
            hyperliquid_client=_MockLiveHL(),  # type: ignore[arg-type]
        )

        for oid, sym, entry, sl, tp, units, stage, sl_oid, tp_oid in [
            ("live-avax", "AVAX", Decimal("5.934"), Decimal("5.9413"), Decimal("6.50"), Decimal("5.0"), 1, "9001", "9002"),
            ("live-sol", "SOL", Decimal("100.00"), Decimal("97.00"), Decimal("112.00"), Decimal("1.0"), 0, "9003", "9005"),
        ]:
            a = _make_hl_anomaly(f"al-{oid}", symbol=sym, price=entry, atr_14=Decimal("0.05"), now_utc=t0)
            await anom_l.save_anomaly(a, passed_gate2=True)
            await trade_l.create_trade(
                TradeRecordDTO(
                    order_id=oid,
                    anomaly_id=a.anomaly_id,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id=sym,
                    execution_mode=ExecutionMode.FULL_AUTO,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.OPEN,
                    entry_price=entry,
                    stop_loss_price=sl,
                    initial_stop_loss_price=entry * Decimal("0.98"),
                    take_profit_price=tp,
                    position_size_usd=(entry * units).quantize(Decimal("0.01")),
                    position_size_units=units,
                    margin_locked_usd=((entry * units) / Decimal("2")).quantize(Decimal("0.000001")),
                    trailing_be_activated=(stage >= 1),
                    ratchet_stage=stage,
                    sl_order_id=sl_oid,
                    tp_order_id=tp_oid,
                    opened_at_utc=t0,
                )
            )

        closed_n = await pmgr_l.emergency_halt_and_cancel(
            now_utc=t0,
            reason="CIRCUIT_BREAKER_ACTIVE: Daily drawdown -5.18% <= -5.0%",
            live_prices={"AVAX": Decimal("5.996"), "SOL": Decimal("94.50")},
            preserve_protected_winners=True,
        )
        assert closed_n == 1
        assert cancel_all_called["count"] == 0  # MUST NOT blanket-cancel AVAX protective orders!
        assert flattened_coins == ["SOL"]  # AVAX never flattened or orphan-swept!
        assert ("AVAX", "9001") not in cancelled_oids
        assert ("AVAX", "9002") not in cancelled_oids
        assert ("ETH", "9004") in cancelled_oids
        assert ("SOL", "9003") in cancelled_oids
        assert (await trade_l.get_trade("live-avax")).status == OrderStatus.OPEN  # type: ignore[union-attr]
        assert (await trade_l.get_trade("live-sol")).status == OrderStatus.CLOSED_MANUAL  # type: ignore[union-attr]
    finally:
        await client_l.close()


@pytest.mark.asyncio
async def test_v213_fast_15s_monitor_zero_idle_waste_audit_exporter_and_dashboard_overview(
    tmp_path: Path,
) -> None:
    """
    Verifies Section 4.4 & Section 6:
    1. 15s monitor skips allMids completely when 0 positions open (0 idle API calls),
       and polls allMids when >= 1 position is open.
    2. audit_exporter.py exports all 6 new columns (initial_stop_loss_price, ratchet_stage,
       runner_peak_price, macro_theme, quote_drift_pct, total_exec_delay_ms) and safely
       handles legacy tables lacking them.
    3. GET /api/v1/overview returns btc_regime, circuit_breaker, portfolio_open_risk_usd,
       portfolio_max_risk_usd, and polymarket_enabled.
    """
    t0 = datetime(2026, 12, 19, 18, 0, 0, tzinfo=timezone.utc)
    db_file = tmp_path / "v213_monitor_overview.db"
    tel_file = tmp_path / "v213_monitor_overview.jsonl"
    csv_out = tmp_path / "v213_audit.csv"

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        ENABLE_POLYMARKET=False,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        POSITION_MONITOR_INTERVAL_SECONDS=15,
        SQLITE_DB_PATH=str(db_file),
        LOGS_DIR=str(tmp_path / "logs_mon"),
        TELEMETRY_EVENTS_PATH=str(tel_file),
        DEEPSEEK_API_KEY="MOCK",
    )

    all_mids_calls = {"count": 0}

    def _mids_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("type") == "allMids":
            all_mids_calls["count"] += 1
            return httpx.Response(200, json={"SOL": "102.80", "ETH": "3015.00"})
        return httpx.Response(404)

    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_mids_handler)) as hl_http:
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True

            # 1a. Zero open positions -> 0 allMids API calls!
            assert await orch.monitor_open_positions_fast_once() == 0
            assert all_mids_calls["count"] == 0

            # Open 2 trades: SOL (unprotected, risks $1.20) & ETH (BE-ratcheted, risks $0.00)
            a_sol = _make_hl_anomaly("a-mon-sol", symbol="SOL", price=Decimal("100.0"), atr_14=Decimal("1.0"), now_utc=t0)
            await orch.anomaly_repo.save_anomaly(a_sol, passed_gate2=True)
            await orch.verification_repo.save_verification(
                verification=_make_verif("a-mon-sol"),
                raw_json_response=json.dumps({"step2b_provider": "gemini-decision-1"}),
                is_paid_call=False,
                evaluated_at_utc=t0,
            )
            await orch.trade_repo.create_trade(
                TradeRecordDTO(
                    order_id="ord-mon-sol",
                    anomaly_id="a-mon-sol",
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id="SOL",
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.OPEN,
                    entry_price=Decimal("100.00"),
                    stop_loss_price=Decimal("97.60"),
                    initial_stop_loss_price=Decimal("97.60"),
                    take_profit_price=Decimal("109.60"),
                    position_size_usd=Decimal("50.00"),
                    position_size_units=Decimal("0.50"),
                    margin_locked_usd=Decimal("25.00"),
                    sz_decimals=2,
                    ratchet_stage=0,
                    runner_peak_price=None,
                    macro_theme=None,
                    quote_drift_pct=0.25,
                    total_exec_delay_ms=140,
                    opened_at_utc=t0,
                )
            )
            a_eth = _make_hl_anomaly("a-mon-eth", symbol="ETH", price=Decimal("3000.0"), atr_14=Decimal("20.0"), now_utc=t0)
            await orch.anomaly_repo.save_anomaly(a_eth, passed_gate2=True)
            await orch.trade_repo.create_trade(
                TradeRecordDTO(
                    order_id="ord-mon-eth",
                    anomaly_id="a-mon-eth",
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id="ETH",
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=OrderStatus.OPEN,
                    entry_price=Decimal("3000.00"),
                    stop_loss_price=Decimal("3010.00"),
                    initial_stop_loss_price=Decimal("2952.00"),
                    take_profit_price=Decimal("3192.00"),
                    position_size_usd=Decimal("30.00"),
                    position_size_units=Decimal("0.01"),
                    margin_locked_usd=Decimal("15.00"),
                    sz_decimals=4,
                    trailing_be_activated=True,
                    ratchet_stage=1,
                    opened_at_utc=t0,
                )
            )

            # 1b. With open positions -> polls allMids (102.80 >= +1.0R = 102.40 -> ratchets SOL to Stage 1!)
            updated_cnt = await orch.monitor_open_positions_fast_once()
            assert all_mids_calls["count"] == 1
            assert updated_cnt == 1
            sol_after = await orch.trade_repo.get_trade("ord-mon-sol")
            assert sol_after is not None and sol_after.ratchet_stage == 1

            # Emit a SEVERE_BEAR REGIME_STATUS event + activate CB for /api/v1/overview verification
            orch.telemetry_bus.emit(
                venue="HYPERLIQUID",
                symbol="BTC",
                strategy="MACRO_REGIME",
                stage="REGIME_STATUS",
                outcome="PASS",
                reason="BTC 4H regime=SEVERE_BEAR",
                metrics={
                    "state": "SEVERE_BEAR",
                    "btc_6h_chg_pct": -3.12,
                    "btc_24h_chg_pct": -4.45,
                },
                ts_utc=t0,
            )
            await orch.gate3.trigger_manual_halt(now_utc=datetime.now(timezone.utc), reason="TEST_CB_BANNER")

            # 2. Audit CSV export includes all 6 new columns
            out_path, row_cnt = await export_audit_report_csv(
                db_path=str(db_file),
                output_csv_path=str(csv_out),
            )
            assert row_cnt == 1
            with out_path.open("r", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                assert reader.fieldnames is not None
                for col in (
                    "initial_stop_loss_price",
                    "ratchet_stage",
                    "runner_peak_price",
                    "macro_theme",
                    "quote_drift_pct",
                    "total_exec_delay_ms",
                ):
                    assert col in reader.fieldnames
                exported_row = next(reader)
            assert exported_row["initial_stop_loss_price"] == "97.60"
            assert exported_row["ratchet_stage"] == "1"
            assert exported_row["quote_drift_pct"] == "0.25"
            assert exported_row["total_exec_delay_ms"] == "140"

            # Legacy DB without v2.1.2/v2.1.3 trade columns also exports without OperationalError
            legacy_db = tmp_path / "legacy_export.db"
            raw = sqlite3.connect(str(legacy_db))
            raw.executescript(
                """
                CREATE TABLE anomalies (anomaly_id TEXT PRIMARY KEY, timestamp_utc TEXT, venue TEXT, symbol_or_market_id TEXT, asset_name_or_question TEXT, target_token_id TEXT, proposed_direction TEXT, current_price TEXT, rvol_ratio REAL, oi_delta_1h_pct REAL, funding_rate_hourly REAL, passed_gate2 INTEGER);
                CREATE TABLE ai_verifications (anomaly_id TEXT PRIMARY KEY, primary_catalyst_summary TEXT, source_timestamps_verified INTEGER, bull_thesis_score INTEGER, red_team_veto INTEGER, red_team_penalty INTEGER, estimated_win_probability REAL, final_confidence_score INTEGER, raw_json_response TEXT);
                CREATE TABLE trades (order_id TEXT PRIMARY KEY, anomaly_id TEXT, execution_mode TEXT, direction TEXT, status TEXT, entry_price TEXT, exit_price TEXT, stop_loss_price TEXT, take_profit_price TEXT, position_size_usd TEXT, position_size_units TEXT, realized_pnl_usd TEXT, fees_paid_usd TEXT, slippage_est_usd TEXT, max_favorable_excursion_pct REAL, max_adverse_excursion_pct REAL, close_reason TEXT, opened_at_utc TEXT, closed_at_utc TEXT, target_token_id TEXT);
                CREATE TABLE brier_tracking (prediction_id TEXT PRIMARY KEY, predicted_prob REAL, actual_outcome INTEGER, brier_score_component REAL);
                """
            )
            raw.close()
            _, legacy_rows = await export_audit_report_csv(
                db_path=str(legacy_db),
                output_csv_path=str(tmp_path / "legacy_out.csv"),
            )
            assert legacy_rows == 0

            # 3. Read-Only Dashboard GET /api/v1/overview verification
            cfg = DashboardConfig(
                sqlite_db_path=str(db_file),
                telemetry_events_path=str(tel_file),
                access_token="secret-v213-token",
                cors_origins=[],
                enable_polymarket=False,
                max_portfolio_open_risk_pct=0.060,
            )
            app = create_app(config=cfg)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as api_client:
                unauth = await api_client.get("/api/v1/overview")
                assert unauth.status_code == 401

                resp = await api_client.get(
                    "/api/v1/overview",
                    headers={"Authorization": "Bearer secret-v213-token"},
                )
                assert resp.status_code == 200
                data = resp.json()
                assert data["btc_regime"]["state"] == "SEVERE_BEAR"
                assert data["btc_regime"]["btc_6h_chg_pct"] == pytest.approx(-3.12)
                assert data["btc_regime"]["btc_24h_chg_pct"] == pytest.approx(-4.45)
                assert data["circuit_breaker"]["active"] is True
                assert data["circuit_breaker"]["reason"] == "TEST_CB_BANNER"
                assert data["circuit_breaker"]["resume_at_utc"] is not None
                # Both SOL and ETH are now Stage 1 BE-protected -> portfolio_open_risk_usd == 0.0!
                assert data["portfolio_open_risk_usd"] == pytest.approx(0.0)
                assert data["portfolio_max_risk_usd"] == pytest.approx(6.0)
                assert data["polymarket_enabled"] is False
    finally:
        await orch.shutdown()
