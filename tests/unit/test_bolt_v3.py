from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional
import httpx
import pytest
from fastapi.testclient import TestClient

from dashboard.api.auth import DashboardConfig
from dashboard.api.main import create_app
from main import BoltEngineOrchestrator
from scripts.backtest_v3 import run_backtest_cli
from src.config.settings import Settings
from src.domain.dtos import (
    AIVerificationResultDTO,
    ApprovedOrderDTO,
    BtcMacroRegimeDTO,
    CandleDTO,
    HyperliquidAssetContextDTO,
    MarketAnomalyDTO,
    TradeRecordDTO,
)
from src.domain.enums import (
    BtcRegimeState,
    ExecutionMode,
    ExecutionOrderType,
    MacroBias,
    OrderStatus,
    RiskRegimeMode,
    SignalDirection,
    StrategyType,
    VenueType,
)
from src.infrastructure.db.repositories import (
    AccountLedgerRepository,
    AIVerificationRepository,
    AnomalyRepository,
    BrierRepository,
    HazardBlacklistRepository,
    MacroRadarRepository,
    RiskStateRepository,
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.infrastructure.telemetry.event_bus import TelemetryEventBus
from src.infrastructure.venues.hyperliquid_client import HyperliquidClient
from src.use_cases.ai_radar_service import AiRadarService
from src.use_cases.engine_c_cross_sectional import EngineCCrossSectional
from src.use_cases.gate1_quant_filter import (
    Gate1QuantFilter,
    aggregate_15m_to_1h_candles,
    calculate_adx_14,
    check_donchian_breakout,
    check_htf_1h_4h_trend_alignment,
)
from src.use_cases.gate3_risk_engine import Gate3RiskEngine
from src.use_cases.portfolio_manager import PortfolioManager


def _make_hl_anomaly(
    anomaly_id: str,
    symbol: str = "SOL",
    price: Decimal = Decimal("100.00"),
    atr_14: Decimal = Decimal("1.50"),
    direction: SignalDirection = SignalDirection.LONG,
    strategy: StrategyType = StrategyType.MOMENTUM_BREAKOUT,
    quant_score: Decimal = Decimal("82.0"),
    now: Optional[datetime] = None,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=now or datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id=symbol,
        asset_name_or_question=f"{symbol} Hyperliquid Perpetuals",
        sz_decimals=2,
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=price,
        rvol_ratio=3.1,
        oi_delta_1h_pct=0.055,
        funding_rate_hourly=0.00001,
        vwap_distance_pct=0.015,
        btc_1h_return_pct=0.008,
        atr_14=atr_14,
        bid_ask_spread=Decimal("0.02"),
        proposed_direction=direction,
        strategy_type=strategy,
        quant_composite_score=quant_score,
    )


def _make_verif(
    anomaly_id: str,
    prob: float = 0.65,
    score: int = 84,
) -> AIVerificationResultDTO:
    return AIVerificationResultDTO(
        anomaly_id=anomaly_id,
        primary_catalyst_summary="[QUANT_FIRST_V3] Validated deterministic quant signal",
        source_timestamps_verified=True,
        bull_thesis_score=score,
        red_team_flaws_detected=[],
        red_team_veto=False,
        red_team_penalty=0,
        estimated_win_probability=prob,
        final_confidence_score=score,
    )


def _make_1h_trend_candles(
    symbol: str,
    start_px: float,
    hourly_return: float,
    count: int = 80,
    base_vol: float = 2000.0,
    last_vol_mult: float = 1.0,
) -> List[CandleDTO]:
    start_ms = int(datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    out: List[CandleDTO] = []
    px = start_px
    for i in range(count):
        open_px = px
        close_px = max(0.01, open_px * (1.0 + hourly_return))
        high_px = max(open_px, close_px) * 1.006
        low_px = min(open_px, close_px) * 0.994
        vol = base_vol * (last_vol_mult if i >= count - 4 else 1.0)
        out.append(
            CandleDTO(
                timestamp_open_ms=start_ms + i * 3_600_000,
                timestamp_close_ms=start_ms + (i + 1) * 3_600_000,
                symbol=symbol,
                interval="1h",
                open=Decimal(f"{open_px:.4f}"),
                high=Decimal(f"{high_px:.4f}"),
                low=Decimal(f"{low_px:.4f}"),
                close=Decimal(f"{close_px:.4f}"),
                volume=Decimal(f"{vol:.2f}"),
                num_trades=120,
            )
        )
        px = close_px
    return out


@pytest.mark.asyncio
async def test_v30_ai_radar_service_blacklist_ttl_and_zero_blocking_fallback(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.0 Pillar 1 (Async AI Hazard & Macro Radar):
    1. `refresh_once()` persists `macro_radar_state` + `hazard_blacklist` in SQLite and updates
       the O(1) `<1ms` in-memory blacklist cache.
    2. `PortfolioManager.filter_anomalies_pre_gate2()` blocks blacklisted symbols immediately
       while passing clean symbols.
    3. Expired blacklist entries automatically unblock on TTL expiry; stale macro state (>6h)
       degrades safely to `NEUTRAL`.
    4. LLM API exceptions never block or raise; last valid cache is preserved cleanly.
    """
    db_file = tmp_path / "ai_radar_v3.db"
    tel_file = tmp_path / "ai_radar_tel.jsonl"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        hazard_repo = HazardBlacklistRepository(client)
        macro_repo = MacroRadarRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        anom_repo = AnomalyRepository(client)
        verif_repo = AIVerificationRepository(client)
        now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)

        class _FakeRadarRouter:
            def __init__(self) -> None:
                self.should_fail = False

            async def scan_macro_and_hazards(
                self,
                top_symbols: Any,
                now_utc: Optional[datetime] = None,
            ) -> Dict[str, Any]:
                if self.should_fail:
                    raise RuntimeError("Simulated DeepSeek timeout")
                return {
                    "macro_bias": "RISK_OFF",
                    "volatility_alert": True,
                    "confidence_0_to_1": 0.82,
                    "summary": "CPI print approaching + active exploit on HACKCOIN",
                    "source_model": "deepseek-flash",
                    "hazards": [
                        {
                            "symbol": "HACKCOIN",
                            "reason": "Bridge exploit confirmed on-chain",
                            "severity": "CRITICAL",
                            "ttl_hours": 6,
                        }
                    ],
                }

        fake_router = _FakeRadarRouter()
        tel_bus = TelemetryEventBus(str(tel_file))
        radar = AiRadarService(
            llm_router=fake_router,  # type: ignore[arg-type]
            hazard_repo=hazard_repo,
            macro_repo=macro_repo,
            telemetry_bus=tel_bus,
            interval_minutes=35,
            max_daily_radar_calls=48,
        )

        # 1. Refresh populates SQLite + in-memory cache
        state = await radar.refresh_once(["BTC", "SOL", "HACKCOIN"], now_utc=now)
        assert state.macro_bias == MacroBias.RISK_OFF
        assert state.volatility_alert is True
        assert state.confidence_0_to_1 == pytest.approx(0.82)

        is_bl, reason = radar.is_symbol_blacklisted("HACKCOIN", now_utc=now + timedelta(minutes=1))
        assert is_bl is True
        assert reason is not None and "Bridge exploit" in reason
        assert radar.is_symbol_blacklisted("SOL", now_utc=now + timedelta(minutes=1)) == (False, None)

        # Reload into a brand-new AiRadarService instance -> persists across restart
        radar_reloaded = AiRadarService(
            llm_router=fake_router,  # type: ignore[arg-type]
            hazard_repo=hazard_repo,
            macro_repo=macro_repo,
        )
        await radar_reloaded.load_from_storage(now_utc=now + timedelta(minutes=2))
        assert radar_reloaded.get_macro_state(now_utc=now + timedelta(minutes=2)).macro_bias == MacroBias.RISK_OFF
        assert radar_reloaded.is_symbol_blacklisted("HACKCOIN", now_utc=now + timedelta(minutes=2))[0] is True

        # 2. Pre-Gate-2 Shield drops blacklisted HACKCOIN while passing clean SOL
        settings = Settings(_env_file=None, SQLITE_DB_PATH=str(db_file))  # type: ignore[call-arg]
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            starting_daily_equity_usd=Decimal("100.00"),
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
            verification_repo=verif_repo,
            ai_radar=radar,
            telemetry_bus=tel_bus,
        )
        hack_anom = _make_hl_anomaly(
            "a-hack", symbol="HACKCOIN", direction=SignalDirection.SHORT, now=now + timedelta(minutes=5)
        )
        sol_anom = _make_hl_anomaly(
            "a-sol", symbol="SOL", direction=SignalDirection.SHORT, now=now + timedelta(minutes=5)
        )
        passed = await pmgr.filter_anomalies_pre_gate2(
            [hack_anom, sol_anom],
            risk_engine=engine,
            now_utc=now + timedelta(minutes=5),
        )
        assert [a.symbol_or_market_id for a in passed] == ["SOL"]
        assert "HAZARD_BLACKLIST" in tel_file.read_text(encoding="utf-8")

        # 3. API error/timeout retains last valid cache without raising
        fake_router.should_fail = True
        retained = await radar.refresh_once(["BTC", "SOL", "HACKCOIN"], now_utc=now + timedelta(hours=1))
        assert retained.macro_bias == MacroBias.RISK_OFF
        assert radar.is_symbol_blacklisted("HACKCOIN", now_utc=now + timedelta(hours=1))[0] is True

        # 4. TTL expiry (>6h) automatically unblocks HACKCOIN and degrades macro state to NEUTRAL
        after_ttl = now + timedelta(hours=7)
        assert radar.is_symbol_blacklisted("HACKCOIN", now_utc=after_ttl) == (False, None)
        stale_macro = radar.get_macro_state(now_utc=after_ttl)
        assert stale_macro.macro_bias == MacroBias.NEUTRAL
        assert stale_macro.source_model == "STALE_FALLBACK"
    finally:
        await client.close()


def test_v30_engine_c_cross_sectional_rotation_and_exits() -> None:
    """
    BOLT v3.0 Pillar 2 (Engine C Cross-Sectional 4H Rotation):
    - Ranks top liquid Hyperliquid perpetuals using 60/25/15 composite factors.
    - Excludes stablecoins (USDC/USDT/USDE) and AI-Radar blacklisted symbols.
    - Generates paired Top LONG and Bottom SHORT anomalies with SL capped <= 3.5%.
    - Emits automatic 4H rotation exits when an open Engine C leg leaves top/bottom quartile
      or gets blacklisted.
    """
    now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
    # 10 liquid crypto coins + 1 stablecoin (USDC) + 1 blacklisted coin (SCAM)
    specs = [
        ("LEADER1", 100.0, +0.0040, -0.00004, +0.06, 2.2),
        ("LEADER2", 80.0, +0.0032, -0.00003, +0.05, 1.8),
        ("MID1", 50.0, +0.0010, 0.00001, +0.01, 1.1),
        ("MID2", 40.0, +0.0005, 0.00001, +0.005, 1.0),
        ("MID3", 30.0, +0.0002, 0.00001, 0.0, 1.0),
        ("MID4", 25.0, -0.0002, 0.00001, 0.0, 1.0),
        ("MID5", 20.0, -0.0006, 0.00002, -0.005, 1.0),
        ("MID6", 15.0, -0.0010, 0.00002, -0.01, 1.1),
        ("LAGGARD2", 12.0, -0.0030, +0.00006, +0.04, 1.7),
        ("LAGGARD1", 10.0, -0.0042, +0.00008, +0.06, 2.1),
        ("USDC", 1.0, +0.0050, -0.0001, +0.10, 3.0),
        ("SCAM", 5.0, +0.0060, -0.0001, +0.12, 3.0),
    ]
    assets: List[HyperliquidAssetContextDTO] = []
    candles_1h: Dict[str, List[CandleDTO]] = {}
    oi_deltas: Dict[str, Optional[float]] = {}
    for idx, (coin, start_px, h_ret, fund, oi_d, v_mult) in enumerate(specs):
        bars = _make_1h_trend_candles(
            symbol=coin,
            start_px=start_px,
            hourly_return=h_ret,
            count=80,
            last_vol_mult=v_mult,
        )
        candles_1h[coin] = bars
        oi_deltas[coin] = oi_d
        last_px = bars[-1].close
        assets.append(
            HyperliquidAssetContextDTO(
                coin=coin,
                asset_index=idx,
                sz_decimals=2,
                max_leverage=20,
                day_ntl_vlm=Decimal("25000000"),
                funding_hourly=fund,
                open_interest=1_000_000.0,
                mark_px=last_px,
                mid_px=last_px,
                oracle_px=last_px,
                prev_day_px=bars[-25].close,
                impact_bid_px=last_px * Decimal("0.9998"),
                impact_ask_px=last_px * Decimal("1.0002"),
            )
        )

    rankings = EngineCCrossSectional.rank_universe_from_candles(
        assets=assets,
        candles_1h_by_coin=candles_1h,
        oi_delta_1h_by_coin=oi_deltas,
        blacklisted_symbols=["SCAM"],
    )
    ranked_coins = [r.coin for r in rankings]
    assert "USDC" not in ranked_coins
    assert "SCAM" not in ranked_coins
    assert len(rankings) == 10
    assert ranked_coins[0] == "LEADER1"
    assert ranked_coins[-1] == "LAGGARD1"

    engine_c = EngineCCrossSectional(legs_per_side=2)
    assets_by_coin = {a.coin: a for a in assets}
    anomalies = engine_c.build_anomalies_from_rankings(
        rankings=rankings,
        assets_by_coin=assets_by_coin,
        candles_1h_by_coin=candles_1h,
        oi_delta_1h_by_coin=oi_deltas,
        now_utc=now,
    )
    assert len(anomalies) == 4
    longs = [a for a in anomalies if a.proposed_direction == SignalDirection.LONG]
    shorts = [a for a in anomalies if a.proposed_direction == SignalDirection.SHORT]
    assert {a.symbol_or_market_id for a in longs} == {"LEADER1", "LEADER2"}
    assert {a.symbol_or_market_id for a in shorts} == {"LAGGARD1", "LAGGARD2"}
    for anom in anomalies:
        assert anom.strategy_type == StrategyType.CROSS_SECTIONAL_ROTATION
        assert anom.atr_14 is not None
        sl_dist_pct = (Decimal("2.4") * anom.atr_14) / anom.current_price
        assert Decimal("0.005") <= sl_dist_pct <= Decimal("0.0351")

    # Rotation exits: MID4 LONG (dropped out of top quartile) + LEADER2 LONG (newly blacklisted) MUST exit;
    # LEADER1 LONG (rank 1) and LAGGARD1 SHORT (rank 10) MUST stay open!
    open_trades = [
        TradeRecordDTO(
            order_id="ord-c-keep-long",
            anomaly_id="a1",
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="LEADER1",
            execution_mode=ExecutionMode.PAPER,
            direction=SignalDirection.LONG,
            status=OrderStatus.OPEN,
            entry_price=Decimal("100"),
            stop_loss_price=Decimal("97"),
            take_profit_price=Decimal("106"),
            position_size_usd=Decimal("30"),
            position_size_units=Decimal("0.30"),
            opened_at_utc=now,
            strategy_type=StrategyType.CROSS_SECTIONAL_ROTATION,
        ),
        TradeRecordDTO(
            order_id="ord-c-exit-rank",
            anomaly_id="a2",
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="MID4",
            execution_mode=ExecutionMode.PAPER,
            direction=SignalDirection.LONG,
            status=OrderStatus.OPEN,
            entry_price=Decimal("25"),
            stop_loss_price=Decimal("24"),
            take_profit_price=Decimal("27"),
            position_size_usd=Decimal("30"),
            position_size_units=Decimal("1.20"),
            opened_at_utc=now,
            strategy_type=StrategyType.CROSS_SECTIONAL_ROTATION,
        ),
        TradeRecordDTO(
            order_id="ord-c-exit-bl",
            anomaly_id="a3",
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="LEADER2",
            execution_mode=ExecutionMode.PAPER,
            direction=SignalDirection.LONG,
            status=OrderStatus.OPEN,
            entry_price=Decimal("80"),
            stop_loss_price=Decimal("77"),
            take_profit_price=Decimal("86"),
            position_size_usd=Decimal("30"),
            position_size_units=Decimal("0.37"),
            opened_at_utc=now,
            strategy_type=StrategyType.CROSS_SECTIONAL_ROTATION,
        ),
        TradeRecordDTO(
            order_id="ord-c-keep-short",
            anomaly_id="a4",
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="LAGGARD1",
            execution_mode=ExecutionMode.PAPER,
            direction=SignalDirection.SHORT,
            status=OrderStatus.OPEN,
            entry_price=Decimal("10"),
            stop_loss_price=Decimal("10.35"),
            take_profit_price=Decimal("9.30"),
            position_size_usd=Decimal("30"),
            position_size_units=Decimal("3.00"),
            opened_at_utc=now,
            strategy_type=StrategyType.CROSS_SECTIONAL_ROTATION,
        ),
    ]
    exits = EngineCCrossSectional.compute_rotation_exits(
        open_trades=open_trades,
        rankings=rankings,
        blacklisted_symbols=["LEADER2"],
    )
    assert {t.order_id for t in exits} == {"ord-c-exit-rank", "ord-c-exit-bl"}


@pytest.mark.asyncio
async def test_v30_asymmetric_partial_tp_runner_lifecycle_and_small_notional_fallback(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.0 Pillar 3 (Asymmetric Partial-TP1 + ATR Chandelier Runner):
    1. Notional >= $24 (`partial_tp_eligible=True`):
       - Stage 1 (+1.20R): SL ratchets to +0.12R ($100.43).
       - Stage 2 (+1.80R = $106.48): 50% partial harvest (`PARTIAL_TP1_FILLED`), releases 50% margin,
         credits realized partial PnL to ledger, moves SL to +0.25R ($100.90), activates runner.
       - Stage 3 ATR Chandelier Trail: trails at `1.5 * ATR` (`$112.00 - 2.25 = $109.75`), tightens
         to `1.1 * ATR` past `+4.0R` (`$116.00 - 1.65 = $114.35`), stays monotonic on pullback,
         and closes as `CLOSED_TP_RUNNER` (`TRAILING_RUNNER_HIT`) with ZERO double-counting on
         account equity & Brier `outcome=1`.
    2. Notional < $24 (`partial_tp_eligible=False`):
       - Cleanly falls back to v2.2 2-stage stepped ratchet SL + fixed 2.2R TP.
    """
    db_file = tmp_path / "runner_v3.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        brier_repo = BrierRepository(client)
        now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)

        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            SQLITE_DB_PATH=str(db_file),
            PARTIAL_TP_MIN_NOTIONAL_USD=Decimal("24.00"),
            RUNNER_ATR_MULTIPLIER=Decimal("1.5"),
        )
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            brier_repo=brier_repo,
            starting_daily_equity_usd=Decimal("100.00"),
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            brier_repo=brier_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )

        # 1. Partial-TP + Runner Eligible Trade ($41.00 >= $24.00)
        anom = _make_hl_anomaly("a-runner", symbol="SOL", price=Decimal("100.00"), atr_14=Decimal("1.50"), now=now)
        verif = _make_verif("a-runner", prob=0.70, score=84)
        await anom_repo.save_anomaly(anom, passed_gate2=True)
        order = await engine.evaluate_and_size(anom, verif, now_utc=now)
        assert order is not None
        assert order.partial_tp_eligible is True
        assert order.stop_loss_price == Decimal("96.4")
        assert order.take_profit_price == Decimal("103.6")

        opened = await pmgr.execute_approved_order(order, verification=verif, now_utc=now)
        initial_units = opened.position_size_units
        initial_margin = opened.margin_locked_usd

        # Stage 1: +0.95R ($103.42) -> SL moves to +0.10R ($100.36)
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("103.50")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=10),
        )
        t_s1 = await trade_repo.get_trade(opened.order_id)
        assert t_s1 is not None
        assert t_s1.ratchet_stage == 1
        assert t_s1.stop_loss_price == Decimal("100.36")
        assert t_s1.partial_tp_taken is False

        # Stage 2: +1.00R ($103.60) -> 50% harvest + SL moves to +0.30R ($101.08) + Runner activated
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("103.80")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=20),
        )
        t_s2 = await trade_repo.get_trade(opened.order_id)
        assert t_s2 is not None
        assert t_s2.status == OrderStatus.OPEN
        assert t_s2.partial_tp_taken is True
        assert t_s2.position_size_units < initial_units
        assert t_s2.margin_locked_usd < initial_margin
        assert t_s2.realized_partial_pnl_usd > Decimal("0")
        assert t_s2.stop_loss_price == Decimal("101.08")
        assert t_s2.runner_peak_price == Decimal("103.80")

        ledger_mid = await ledger_repo.get_ledger()
        assert ledger_mid.equity_usd > Decimal("100.00")
        assert ledger_mid.locked_margin_usd == t_s2.margin_locked_usd

        # Stage 3a: Runner pushes to $112.00 (+3.33R) -> Chandelier SL = 112.00 - 1.5*1.50 = $109.75
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("112.00")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=30),
        )
        t_r1 = await trade_repo.get_trade(opened.order_id)
        assert t_r1 is not None
        assert t_r1.runner_peak_price == Decimal("112.00")
        assert t_r1.stop_loss_price == Decimal("109.75")

        # Stage 3b: Runner surges past +4.0R ($116.00 = +4.44R) -> tightens to 1.1*ATR = 116.00 - 1.65 = $114.35
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("116.00")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=40),
        )
        t_r2 = await trade_repo.get_trade(opened.order_id)
        assert t_r2 is not None
        assert t_r2.runner_peak_price == Decimal("116.00")
        assert t_r2.stop_loss_price == Decimal("114.35")

        # Pullback to $114.80 MUST NOT widen SL below $114.35 (strict monotonicity!)
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("114.80")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=45),
        )
        t_r_hold = await trade_repo.get_trade(opened.order_id)
        assert t_r_hold is not None
        assert t_r_hold.stop_loss_price == Decimal("114.35")

        # Runner hits Chandelier stop at $114.35 -> CLOSED_TP_RUNNER with exact zero-double-count equity!
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("114.35")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=50),
        )
        t_done = await trade_repo.get_trade(opened.order_id)
        assert t_done is not None
        assert t_done.status == OrderStatus.CLOSED_TP_RUNNER
        assert t_done.close_reason == "TRAILING_RUNNER_HIT"
        assert t_done.realized_pnl_usd > t_s2.realized_partial_pnl_usd

        ledger_final = await ledger_repo.get_ledger()
        assert ledger_final.locked_margin_usd == Decimal("0.000000")
        expected_equity = (Decimal("100.00") + t_done.realized_pnl_usd).quantize(Decimal("0.000001"))
        assert abs(ledger_final.equity_usd - expected_equity) <= Decimal("0.000010")
        # Brier resolved as actual_outcome=1 -> (0.70 - 1.0)^2 = 0.09
        assert await brier_repo.get_mean_brier_score() == pytest.approx(0.09, abs=0.0001)

        # 2. Small-notional fallback (< $24): e.g. $45 equity -> notional ~$18 < $24 -> fixed 2.2R TP!
        small_anom = _make_hl_anomaly("a-small", symbol="AVAX", price=Decimal("100.00"), atr_14=Decimal("1.50"), now=now)
        small_ord = engine.size_hyperliquid_order(
            anomaly=small_anom,
            verification=_make_verif("a-small", prob=0.70, score=84),
            account_equity_usd=Decimal("45.00"),
            risk_regime_profile=Gate3RiskEngine.resolve_risk_regime_profile(
                current_equity_usd=Decimal("45.00"),
                starting_equity_usd=Decimal("45.00"),
                peak_equity_usd=Decimal("45.00"),
            ),
        )
        assert small_ord is not None
        assert small_ord.position_size_usd < Decimal("24.00")
        assert small_ord.partial_tp_eligible is False
        assert small_ord.take_profit_price == Decimal("107.92")  # 100 + 2.2 * 3.60
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v30_house_money_anti_martingale_scaling_dir_cap_and_cb_defense(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.0 Pillar 4 (Anti-Martingale House-Money Scaling, Net Directional Cap & CB Recovery):
    - Verifies all 4 risk regimes (`DEFENSE`, `BASE`, `BEAST_1`, `BEAST_2`) and `<= 2.75%` clamp.
    - Verifies Net Directional Cap (`<= 3` same-direction positions, allowing paired opposite leg).
    - Verifies `ENABLE_POLYMARKET=False` gives 100% allocation cap to Hyperliquid.
    - Verifies 8h CB cooldown recovery automatically activates `DEFENSE` mode.
    """
    # 1. Regime resolver checks
    p_def = Gate3RiskEngine.resolve_risk_regime_profile(
        current_equity_usd=Decimal("94.00"),
        starting_equity_usd=Decimal("100.00"),
        peak_equity_usd=Decimal("100.00"),
    )
    assert p_def.mode == RiskRegimeMode.DEFENSE
    assert p_def.base_risk_pct == Decimal("0.0100")
    assert p_def.max_leverage == Decimal("2.0")

    p_base = Gate3RiskEngine.resolve_risk_regime_profile(
        current_equity_usd=Decimal("102.00"),
        starting_equity_usd=Decimal("100.00"),
        peak_equity_usd=Decimal("102.00"),
    )
    assert p_base.mode == RiskRegimeMode.BASE
    assert p_base.base_risk_pct == Decimal("0.0150")
    assert p_base.max_leverage == Decimal("2.5")

    p_b1 = Gate3RiskEngine.resolve_risk_regime_profile(
        current_equity_usd=Decimal("108.00"),
        starting_equity_usd=Decimal("100.00"),
        peak_equity_usd=Decimal("108.00"),
    )
    assert p_b1.mode == RiskRegimeMode.BEAST_1
    assert p_b1.base_risk_pct == Decimal("0.0200")
    assert p_b1.max_leverage == Decimal("3.0")

    p_b2 = Gate3RiskEngine.resolve_risk_regime_profile(
        current_equity_usd=Decimal("120.00"),
        starting_equity_usd=Decimal("100.00"),
        peak_equity_usd=Decimal("120.00"),
    )
    assert p_b2.mode == RiskRegimeMode.BEAST_2
    assert p_b2.base_risk_pct == Decimal("0.0250")
    assert p_b2.max_leverage == Decimal("3.5")

    # Post-CB recovery forces DEFENSE even when equity is above starting equity
    p_post_cb = Gate3RiskEngine.resolve_risk_regime_profile(
        current_equity_usd=Decimal("120.00"),
        starting_equity_usd=Decimal("100.00"),
        peak_equity_usd=Decimal("120.00"),
        post_cb_defense=True,
    )
    assert p_post_cb.mode == RiskRegimeMode.DEFENSE
    assert p_post_cb.reason == "POST_CB_RECOVERY"

    # Hard single-trade risk clamp <= 2.75% even with BEAST_2 (2.5%) * score>=85 (1.15x) = 2.875%
    engine_mem = Gate3RiskEngine()
    hi_anom = _make_hl_anomaly("a-beast2", symbol="SOL", quant_score=Decimal("91.0"))
    b2_order = engine_mem.size_hyperliquid_order(
        anomaly=hi_anom,
        verification=_make_verif("a-beast2", prob=0.72, score=91),
        account_equity_usd=Decimal("10000.00"),
        risk_regime_profile=p_b2,
    )
    assert b2_order is not None
    assert b2_order.risk_regime_mode == RiskRegimeMode.BEAST_2.value
    assert b2_order.risk_amount_usd <= Decimal("275.00")  # Strictly <= 2.75% of $10,000!

    # 2. Net Directional Cap (<= 3 LONGs allowed; 4th LONG blocked DIR_CAP; opposite SHORT allowed!)
    db_file = tmp_path / "dir_cap_v3.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        risk_repo = RiskStateRepository(client)
        now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("1000.00"), now_utc=now)

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            risk_state_repo=risk_repo,
            starting_daily_equity_usd=Decimal("1000.00"),
            max_concurrent_open_positions=5,
            max_same_direction_positions=3,
            enable_polymarket=False,  # 100% HL allocation!
        )
        assert engine.get_venue_allocation_pct(VenueType.HYPERLIQUID) == Decimal("1.00")
        assert engine.get_venue_allocation_pct(VenueType.POLYMARKET) == Decimal("0.00")

        settings = Settings(_env_file=None, SQLITE_DB_PATH=str(db_file))  # type: ignore[call-arg]
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )

        # Open 3 LONG positions (SOL, ETH, SUI)
        for idx, sym in enumerate(("SOL", "ETH", "SUI")):
            a = _make_hl_anomaly(f"a-l-{idx}", symbol=sym, direction=SignalDirection.LONG, now=now)
            v = _make_verif(f"a-l-{idx}", prob=0.68, score=82)
            await anom_repo.save_anomaly(a, passed_gate2=True)
            o = await engine.evaluate_and_size(a, v, now_utc=now)
            assert o is not None
            await pmgr.execute_approved_order(o, verification=v, now_utc=now)

        # 4th LONG (AVAX) MUST be blocked by Net Directional Cap (`DIR_CAP`)
        a_4th = _make_hl_anomaly("a-l-4", symbol="AVAX", direction=SignalDirection.LONG, now=now)
        blocked_4th = await engine.evaluate_and_size(a_4th, _make_verif("a-l-4"), now_utc=now)
        assert blocked_4th is None
        assert engine.last_rejection_code == "DIR_CAP"

        # Opposite SHORT leg (DOGE) MUST still be ALLOWED!
        a_short = _make_hl_anomaly("a-s-1", symbol="DOGE", direction=SignalDirection.SHORT, now=now)
        allowed_short = await engine.evaluate_and_size(a_short, _make_verif("a-s-1"), now_utc=now)
        assert allowed_short is not None
        assert allowed_short.direction == SignalDirection.SHORT
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v30_maker_first_paper_and_live_alo_timeout_fallback(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.0 Pillar 5 (Maker-First Execution & Fee Accounting):
    1. PAPER mode with L2 top-of-book fills passively as `MAKER` (1.5 bps fee, $0 slippage);
       adverse L2 jump > 0.15% falls back to `TAKER_FALLBACK` (4.5 bps fee + spread slippage).
    2. LIVE mode `HyperliquidClient.place_order`:
       - Immediate `Alo` fill attaches SL/TP and returns `execution_order_type="MAKER"`.
       - Resting `Alo` timeout cancels resting order and falls back to atomic IOC bracket
         returning `execution_order_type="TAKER_FALLBACK"`.
    """
    db_file = tmp_path / "maker_v3.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("500.00"), now_utc=now)

        class _MockL2HL:
            def __init__(self, best_bid: Decimal, best_ask: Decimal) -> None:
                self.best_bid = best_bid
                self.best_ask = best_ask

            async def fetch_l2_top_of_book(self, coin: str) -> Dict[str, Decimal]:
                return {
                    "best_bid": self.best_bid,
                    "best_ask": self.best_ask,
                    "bid_sz": Decimal("500"),
                    "ask_sz": Decimal("500"),
                    "spread": self.best_ask - self.best_bid,
                }

        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            SQLITE_DB_PATH=str(db_file),
            MAKER_FIRST_ENABLED=True,
            HL_MAKER_FEE_BPS=Decimal("1.5"),
            HL_TAKER_FEE_BPS=Decimal("4.5"),
        )
        mock_l2 = _MockL2HL(best_bid=Decimal("99.98"), best_ask=Decimal("100.02"))
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
            hyperliquid_client=mock_l2,  # type: ignore[arg-type]
        )

        # 1a. Passive MAKER fill (best_bid=99.98 <= 100.00) -> 1.5 bps fee, $0 slippage
        a1 = _make_hl_anomaly("a-mk-1", symbol="SOL", now=now)
        await anom_repo.save_anomaly(a1, passed_gate2=True)
        ord1 = ApprovedOrderDTO(
            order_id="ord-mk-1",
            anomaly_id="a-mk-1",
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="SOL",
            direction=SignalDirection.LONG,
            entry_price_limit=Decimal("100.00"),
            stop_loss_price=Decimal("96.40"),
            take_profit_price=Decimal("106.48"),
            position_size_usd=Decimal("100.00"),
            position_size_units=Decimal("1.00"),
            risk_amount_usd=Decimal("3.60"),
            expected_value_ratio=0.65,
            sz_decimals=2,
            tick_size=Decimal("0.01"),
            sz_decimals_or_tick=Decimal("0.01"),
            initial_atr_14=Decimal("1.50"),
            bid_ask_spread=Decimal("0.04"),
        )
        t_maker = await pmgr.execute_approved_order(ord1, verification=_make_verif("a-mk-1"), now_utc=now)
        assert t_maker.execution_order_type == ExecutionOrderType.MAKER.value
        assert t_maker.entry_price == Decimal("99.98")
        assert t_maker.slippage_est_usd == Decimal("0.000000")
        assert t_maker.fees_paid_usd == Decimal("0.014997")  # 99.98 * 1.5 bps

        # 1b. Adverse L2 jump (+0.25% > 0.15%) -> TAKER_FALLBACK (4.5 bps fee + spread slippage)
        mock_l2.best_bid = Decimal("100.25")
        mock_l2.best_ask = Decimal("100.30")
        a2 = _make_hl_anomaly("a-tk-2", symbol="ETH", now=now)
        await anom_repo.save_anomaly(a2, passed_gate2=True)
        ord2 = ord1.model_copy(
            update={"order_id": "ord-tk-2", "anomaly_id": "a-tk-2", "symbol_or_market_id": "ETH"}
        )
        t_taker = await pmgr.execute_approved_order(ord2, verification=_make_verif("a-tk-2"), now_utc=now)
        assert t_taker.execution_order_type == ExecutionOrderType.TAKER_FALLBACK.value
        assert t_taker.entry_price == Decimal("100.00")
        assert t_taker.fees_paid_usd == Decimal("0.045000")  # 100.00 * 4.5 bps
        assert t_taker.slippage_est_usd > Decimal("0")

        # 2. LIVE HyperliquidClient Maker-First (`Alo` immediate fill vs timeout IOC fallback)
        live_settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.FULL_AUTO,
            MAKER_FIRST_ENABLED=True,
            MAKER_TIMEOUT_SECONDS=0.5,
            HYPERLIQUID_WALLET_ADDRESS="0x1111111111111111111111111111111111111111",
            HYPERLIQUID_PRIVATE_KEY="0x" + "11" * 32,
            TELEGRAM_BOT_TOKEN="123456:AAGLiveMakerTest",
            TELEGRAM_CHAT_ID="100",
            TELEGRAM_ALLOWED_USER_ID="100",
            DEEPSEEK_API_KEY="sk-live-test",
        )

        def hl_info_handler(request: httpx.Request) -> httpx.Response:
            body = request.read().decode("utf-8")
            if '"l2Book"' in body:
                return httpx.Response(
                    200,
                    json={
                        "levels": [
                            [{"px": "99.98", "sz": "100"}],
                            [{"px": "100.02", "sz": "100"}],
                        ]
                    },
                )
            if '"metaAndAssetCtxs"' in body:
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
            if '"openOrders"' in body:
                return httpx.Response(200, json=[{"oid": 7001, "coin": "SOL"}])
            if '"clearinghouseState"' in body:
                return httpx.Response(200, json={"assetPositions": []})
            return httpx.Response(200, json={})

        class _LiveMakerMockExchange:
            def __init__(self, fill_alo_immediately: bool) -> None:
                self.fill_alo_immediately = fill_alo_immediately
                self.cancelled_oids: List[int] = []
                self.bulk_called: bool = False

            def update_leverage(self, leverage: int, coin: str, is_cross: bool = True) -> Dict[str, Any]:
                return {"status": "ok"}

            def order(
                self,
                coin: str,
                is_buy: bool,
                sz: float,
                limit_px: float,
                order_type: Dict[str, Any],
                reduce_only: bool = False,
                cloid: Any = None,
            ) -> Dict[str, Any]:
                if order_type.get("limit", {}).get("tif") == "Alo":
                    if self.fill_alo_immediately:
                        return {
                            "status": "ok",
                            "response": {
                                "data": {
                                    "statuses": [
                                        {"filled": {"oid": 7001, "totalSz": str(sz), "avgPx": str(limit_px)}}
                                    ]
                                }
                            },
                        }
                    return {
                        "status": "ok",
                        "response": {"data": {"statuses": [{"resting": {"oid": 7001}}]}},
                    }
                # SL / TP triggers
                return {
                    "status": "ok",
                    "response": {"data": {"statuses": [{"resting": {"oid": 7002}}]}},
                }

            def cancel(self, coin: str, oid: int) -> Dict[str, Any]:
                self.cancelled_oids.append(oid)
                return {"status": "ok"}

            def bulk_orders(self, reqs: List[Dict[str, Any]], grouping: str = "na") -> Dict[str, Any]:
                self.bulk_called = True
                return {
                    "status": "ok",
                    "response": {
                        "data": {
                            "statuses": [
                                {"filled": {"oid": 8001, "totalSz": str(reqs[0]["sz"]), "avgPx": "100.05"}},
                                {"resting": {"oid": 8002}},
                                {"resting": {"oid": 8003}},
                            ]
                        }
                    },
                }

        async with httpx.AsyncClient(transport=httpx.MockTransport(hl_info_handler)) as hl_http:
            ex_fill = _LiveMakerMockExchange(fill_alo_immediately=True)
            hl_live_fill = HyperliquidClient(
                settings=live_settings,
                http_client=hl_http,
                exchange=ex_fill,
            )
            res_maker = await hl_live_fill.place_order(ord1, execution_mode=ExecutionMode.FULL_AUTO)
            assert res_maker["execution_order_type"] == ExecutionOrderType.MAKER.value
            assert res_maker["exchange_order_id"] == "7001"
            assert ex_fill.bulk_called is False

            ex_timeout = _LiveMakerMockExchange(fill_alo_immediately=False)
            hl_live_fallback = HyperliquidClient(
                settings=live_settings,
                http_client=hl_http,
                exchange=ex_timeout,
            )
            res_fallback = await hl_live_fallback.place_order(ord1, execution_mode=ExecutionMode.FULL_AUTO)
            assert res_fallback["execution_order_type"] == ExecutionOrderType.TAKER_FALLBACK.value
            assert 7001 in ex_timeout.cancelled_oids
            assert ex_timeout.bulk_called is True
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v30_quant_first_end_to_end_and_dashboard_v30_api(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.0 Pillar 6 & 7 (Quant-First `<500ms` Orchestrator + Read-Only Dashboard v3.0 API):
    - Executes an end-to-end Hyperliquid signal in default v3.0 Quant-First mode (`<500ms`),
      populates AI Radar state + blacklist, triggers Partial-TP1 + Runner activation, and
      verifies Dashboard `/api/v1/overview`, `/api/v1/snapshot`, and `/api/v1/positions/{id}/candles`
      expose all v3.0 telemetry fields accurately over strictly read-only SQLite.
    """
    db_file = tmp_path / "dash_v3.db"
    tel_file = tmp_path / "dash_v3_tel.jsonl"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_file),
        TELEMETRY_EVENTS_PATH=str(tel_file),
        LOGS_DIR=str(tmp_path / "logs"),
        DEEPSEEK_API_KEY="MOCK",
    )
    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    order_id = ""
    try:
        now = datetime.now(timezone.utc)
        # Seed AI Radar macro state + blacklist in SQLite
        class _StaticRadarRouter:
            async def scan_macro_and_hazards(
                self, top_symbols: Any, now_utc: Optional[datetime] = None
            ) -> Dict[str, Any]:
                return {
                    "macro_bias": "RISK_ON",
                    "volatility_alert": False,
                    "confidence_0_to_1": 0.78,
                    "summary": "Constructive risk-on breadth with clean funding.",
                    "source_model": "deepseek-flash",
                    "hazards": [
                        {
                            "symbol": "DELISTX",
                            "reason": "Scheduled perp delisting announced",
                            "severity": "HIGH",
                            "ttl_hours": 12,
                        }
                    ],
                }

        orch.ai_radar._llm_router = _StaticRadarRouter()  # type: ignore[assignment]
        await orch.ai_radar.refresh_once(["BTC", "SOL", "DELISTX"], now_utc=now)

        anom = _make_hl_anomaly("a-v3-dash", symbol="SOL", price=Decimal("100.00"), atr_14=Decimal("1.50"), now=now)
        approved = await orch.process_anomaly_through_funnel(anom)
        assert approved is not None
        order_id = approved.order_id

        # Trigger Partial-TP1 (+1.80R) so Runner telemetry is live in DB
        await orch.portfolio.reconcile_open_positions(
            live_prices={"SOL": Decimal("107.20")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=25),
        )
    finally:
        await orch.shutdown()

    def _mock_candles(sym: str, interval: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        base_t = end_ms - 8 * 900_000
        return [
            {
                "t": base_t + i * 900_000,
                "o": str(100.0 + i * 0.8),
                "h": str(101.0 + i * 0.8),
                "l": str(99.5 + i * 0.8),
                "c": str(100.6 + i * 0.8),
                "v": "850.0",
            }
            for i in range(8)
        ]

    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(tel_file),
        access_token="token-v3-secret",
        cors_origins=[],
    )
    app = create_app(config=cfg, candle_fetcher=_mock_candles)
    headers = {"Authorization": "Bearer token-v3-secret"}

    with TestClient(app) as tc:
        ov = tc.get("/api/v1/overview", headers=headers)
        assert ov.status_code == 200
        ov_data = ov.json()
        assert ov_data["risk_regime_mode"] in ("BASE", "BEAST_1", "BEAST_2", "DEFENSE")
        assert ov_data["ai_radar"]["macro_bias"] == "RISK_ON"
        assert ov_data["ai_radar"]["blacklist_count"] == 1
        assert ov_data["ai_radar"]["blacklisted_symbols"] == ["DELISTX"]

        snap = tc.get("/api/v1/snapshot", headers=headers)
        assert snap.status_code == 200
        snap_data = snap.json()
        assert len(snap_data["open_positions"]) == 1
        pos = snap_data["open_positions"][0]
        assert pos["order_id"] == order_id
        assert pos["partial_tp_taken"] is True
        assert pos["realized_partial_pnl_usd"] > 0.0
        assert pos["runner_peak_price"] == pytest.approx(107.20, abs=0.01)
        assert pos["execution_order_type"] in ("MAKER", "TAKER_FALLBACK")

        cdl = tc.get(f"/api/v1/positions/{order_id}/candles?interval=15m&limit=40", headers=headers)
        assert cdl.status_code == 200
        cdl_data = cdl.json()
        assert cdl_data["partial_tp_taken"] is True
        assert cdl_data["runner_peak_price"] == pytest.approx(107.20, abs=0.01)
        assert cdl_data["tp1_partial_price"] == pytest.approx(103.60, abs=0.02)


@pytest.mark.asyncio
async def test_v30_backtest_offline_fixture_runs_and_compares_three_modes(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.0 Pillar 6 (Multi-Regime Backtester):
    Verifies `scripts/backtest_v3.py --offline-fixture` runs deterministically across
    `v2_baseline`, `v3_taker`, and `v3_maker`, exports valid JSON report, and confirms
    Maker-First reduces total trading fees vs Taker-Only.
    """
    out_json = tmp_path / "bt_v3_offline.json"
    result = await run_backtest_cli(
        days=25,
        coins_csv="BTC,ETH,SOL,XRP,DOGE,SUI,NEAR,AVAX",
        initial_equity=Decimal("100.00"),
        offline_fixture=True,
        out_path=str(out_json),
    )
    assert out_json.exists()
    assert result["source"] == "OFFLINE_SYNTHETIC_25D"
    for key in ("v2_baseline", "v3_taker", "v3_maker"):
        m = result[key]
        assert m["total_trades"] > 0
        assert m["end_equity_usd"] > 0.0
        assert 0.0 <= m["max_drawdown_pct"] <= 100.0

    # Maker-First must reduce fees & slippage relative to Taker-Only when maker fills occur
    assert result["v3_maker"]["maker_fill_rate_pct"] > 0.0
    assert (
        result["v3_maker"]["total_fees_usd"] + result["v3_maker"]["total_slippage_usd"]
        <= result["v3_taker"]["total_fees_usd"] + result["v3_taker"]["total_slippage_usd"]
    )
    # BOLT v3.0.1 Per-Engine Attribution & Walk-Forward payload checks
    attr_engines = {row["engine"] for row in result["v3_maker"]["engine_attribution"]}
    assert attr_engines == {
        "ENGINE_A_BREAKOUT",
        "ENGINE_B_SQUEEZE",
        "ENGINE_C_ROTATION",
        "COMBINED",
    }
    assert result["engine_c_diag_full"] is not None
    assert "v3_is" in result["walk_forward"] and "v3_oos" in result["walk_forward"]


def test_v301_engine_a_adx_htf_ema_donchian_and_engine_b_funding() -> None:
    """
    BOLT v3.0.1 Alpha Calibration (Engine A Trend/Structure Guards & Engine B Funding Calibration):
    1. `calculate_adx_14` separates strong directional trends (`ADX >= 25`) from sideways chop (`ADX < 20`).
    2. `aggregate_15m_to_1h_candles` + `check_htf_1h_4h_trend_alignment` aligns 1H EMA20/50 + 4H slope.
    3. `check_donchian_breakout` enforces N-bar high/low structure breakout before Engine A fires.
    4. Engine B `MIN_MEAN_REV_CROWDED_FUNDING_HOURLY` (`0.000010/hr`) accepts realistic Hyperliquid
       crowded funding (`+0.0000125/hr`) instead of silencing all squeezes.
    """
    start_ms = int(datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    trend_15m: List[CandleDTO] = []
    chop_15m: List[CandleDTO] = []
    px_t = 100.0
    for i in range(288):
        o = px_t
        c = px_t * 1.0022
        h = c * 1.0012
        l = o * 0.9995
        trend_15m.append(
            CandleDTO(
                timestamp_open_ms=start_ms + i * 900_000,
                timestamp_close_ms=start_ms + (i + 1) * 900_000,
                symbol="SOL",
                interval="15m",
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{h:.4f}"),
                low=Decimal(f"{l:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal("1000"),
                num_trades=100,
            )
        )
        px_t = c

        # Oscillating chop around 100.0
        osc = 100.0 + (0.45 if i % 2 == 0 else -0.45)
        osc_prev = 100.0 + (-0.45 if i % 2 == 0 else 0.45)
        chop_15m.append(
            CandleDTO(
                timestamp_open_ms=start_ms + i * 900_000,
                timestamp_close_ms=start_ms + (i + 1) * 900_000,
                symbol="SOL",
                interval="15m",
                open=Decimal(f"{osc_prev:.4f}"),
                high=Decimal("100.6500"),
                low=Decimal("99.3500"),
                close=Decimal(f"{osc:.4f}"),
                volume=Decimal("1000"),
                num_trades=100,
            )
        )

    adx_trend = calculate_adx_14(trend_15m)
    adx_chop = calculate_adx_14(chop_15m)
    assert adx_trend is not None and adx_trend >= 25.0
    assert adx_chop is not None and adx_chop < 20.0

    bars_1h = aggregate_15m_to_1h_candles(trend_15m)
    assert len(bars_1h) == 72
    ready, long_ok, short_ok = check_htf_1h_4h_trend_alignment(trend_15m)
    assert ready is True
    assert long_ok is True
    assert short_ok is False

    # 20-bar Donchian breakout: rising trend breaks prior 20-bar high; chop does not
    assert check_donchian_breakout(trend_15m, direction=SignalDirection.LONG, lookback=20) is True
    assert check_donchian_breakout(trend_15m, direction=SignalDirection.SHORT, lookback=20) is False
    assert check_donchian_breakout(chop_15m, direction=SignalDirection.LONG, lookback=20) is False

    # Engine B funding threshold accepts Hyperliquid neutral-cap crowded funding (+0.125 bps/hr)
    assert Gate1QuantFilter.MIN_MEAN_REV_CROWDED_FUNDING_HOURLY == pytest.approx(0.000010)
    assert 0.0000125 >= Gate1QuantFilter.MIN_MEAN_REV_CROWDED_FUNDING_HOURLY


def test_v301_engine_c_hysteresis_min_hold_and_zscore_spread() -> None:
    """
    BOLT v3.0.1 Engine C Anti-Churn Controls:
    1. `min_hold_hours=24.0` suppresses rank-drop rotation exits before 24h while still
       immediately exiting any Hazard-Blacklisted symbol.
    2. `hold_top_k=5` keeps a rank #4 LONG open past 24h while exiting a rank #6 LONG.
    3. `min_zscore_spread=1.0` skips rebalance entry when cross-sectional dispersion is flat.
    """
    from src.domain.dtos import EngineCRankEntryDTO

    now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
    rankings = [
        EngineCRankEntryDTO(
            coin=f"C{i}",
            composite_score=round(1.5 - 0.3 * (i - 1), 3),
            momentum_score=0.0,
            oi_volume_score=0.0,
            funding_carry_score=0.0,
            return_24h_pct=0.0,
            return_72h_pct=0.0,
            realized_vol_pct=2.0,
            rank=i,
        )
        for i in range(1, 11)
    ]

    def _c_trade(oid: str, coin: str, age_hours: float) -> TradeRecordDTO:
        return TradeRecordDTO(
            order_id=oid,
            anomaly_id=f"a-{oid}",
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id=coin,
            execution_mode=ExecutionMode.PAPER,
            direction=SignalDirection.LONG,
            status=OrderStatus.OPEN,
            entry_price=Decimal("100"),
            stop_loss_price=Decimal("97"),
            take_profit_price=Decimal("106"),
            position_size_usd=Decimal("30"),
            position_size_units=Decimal("0.30"),
            opened_at_utc=now - timedelta(hours=age_hours),
            strategy_type=StrategyType.CROSS_SECTIONAL_ROTATION,
        )

    open_trades = [
        _c_trade("young-dropped", "C7", age_hours=12.0),  # rank 7 (>5) but held <24h -> HOLD
        _c_trade("young-blacklisted", "C2", age_hours=1.0),  # blacklisted -> EXIT IMMEDIATELY
        _c_trade("old-within-hysteresis", "C4", age_hours=30.0),  # rank 4 (<=5) -> HOLD
        _c_trade("old-dropped", "C6", age_hours=30.0),  # rank 6 (>5) and held >=24h -> EXIT
    ]
    exits = EngineCCrossSectional.compute_rotation_exits(
        open_trades=open_trades,
        rankings=rankings,
        blacklisted_symbols=["C2"],
        now_utc=now,
        min_hold_hours=24.0,
        hold_top_k=5,
    )
    assert {t.order_id for t in exits} == {"young-blacklisted", "old-dropped"}

    # Flat cross-sectional z-score spread (< 1.0) suppresses entry generation completely
    flat_rankings = [
        r.model_copy(update={"composite_score": round(0.20 - 0.04 * idx, 3)})
        for idx, r in enumerate(rankings)
    ]
    eng_c = EngineCCrossSectional(legs_per_side=2, min_zscore_spread=1.0)
    assert eng_c.build_anomalies_from_rankings(flat_rankings, {}, {}, now_utc=now) == []


@pytest.mark.asyncio
async def test_v301_daily_trade_cap_enforced_by_gate3(tmp_path: Path) -> None:
    """
    BOLT v3.0.1 Daily Frequency Guard (`MAX_DAILY_NEW_TRADES=6`):
    Allows up to 6 newly opened trades in a UTC calendar day, rejects the 7th with
    `DAILY_TRADE_CAP`, and automatically resets on the next UTC calendar day.
    """
    db_file = tmp_path / "daily_cap_v301.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        now = datetime(2026, 12, 6, 8, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("1000.00"), now_utc=now)

        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            starting_daily_equity_usd=Decimal("1000.00"),
            max_concurrent_open_positions=5,
            max_same_direction_positions=3,
            max_daily_new_trades=6,
            enable_polymarket=False,
        )
        # Seed 6 trades opened today (already closed so open-slot limits are NOT hit)
        for i in range(6):
            t_open = now + timedelta(minutes=i * 15)
            anom = _make_hl_anomaly(f"a-cap-{i}", symbol=f"SYM{i}", now=t_open)
            await anom_repo.save_anomaly(anom, passed_gate2=True)
            tr = TradeRecordDTO(
                order_id=f"ord-cap-{i}",
                anomaly_id=f"a-cap-{i}",
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id=f"SYM{i}",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.LONG,
                status=OrderStatus.CLOSED_TP,
                entry_price=Decimal("100"),
                stop_loss_price=Decimal("97"),
                take_profit_price=Decimal("106"),
                position_size_usd=Decimal("30"),
                position_size_units=Decimal("0.30"),
                opened_at_utc=t_open,
                closed_at_utc=t_open + timedelta(minutes=10),
                realized_pnl_usd=Decimal("1.50"),
                strategy_type=StrategyType.MOMENTUM_BREAKOUT,
            )
            await trade_repo.create_trade(tr)

        # 7th trade on the same UTC day MUST be blocked by DAILY_TRADE_CAP
        a7 = _make_hl_anomaly("a-cap-7", symbol="SOL", now=now + timedelta(hours=3))
        res7 = await engine.evaluate_and_size(a7, _make_verif("a-cap-7"), now_utc=now + timedelta(hours=3))
        assert res7 is None
        assert engine.last_rejection_code == "DAILY_TRADE_CAP"

        # Next UTC calendar day unlocks cleanly
        next_day = datetime(2026, 12, 7, 0, 5, 0, tzinfo=timezone.utc)
        a_next = _make_hl_anomaly("a-cap-next", symbol="SOL", now=next_day)
        res_next = await engine.evaluate_and_size(a_next, _make_verif("a-cap-next"), now_utc=next_day)
        assert res_next is not None
    finally:
        await client.close()


def _make_100h_breakout_15m_candles(
    symbol: str = "SOL",
    bars: int = 400,
    last_vol_mult: float = 2.8,
) -> List[CandleDTO]:
    """
    Generates 400 closed 15m candles (100h = 100 1H + 25 4H bars) in a healthy
    uptrend finishing with a clean 20-bar Donchian breakout candle (`RVOL >= 2.2x`,
    `CLV >= 0.80`, `ADX-14 >= 25`, 15m EMA50 > EMA200, 1H EMA20 > EMA50, rising 4H slope).
    """
    start_ms = int(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    out: List[CandleDTO] = []
    px = 100.0
    for i in range(bars):
        is_last = i == bars - 1
        # Gentle trending grind up, then tight 19-bar consolidation below high, then breakout on bar 399
        if i < bars - 20:
            o = px
            c = px * 1.0009
            h = c * 1.0008
            l = o * 0.9994
            vol = 1000.0
        elif not is_last:
            # 19-bar controlled upward drift near current trend level
            o = px
            c = px * 1.0004
            h = c * 1.0006
            l = o * 0.9996
            vol = 1000.0
        else:
            # Breakout trigger candle: breaks prior 20-bar high cleanly inside VWAP band with strong RVOL & CLV
            prev_20_hi = max(float(b.high) for b in out[-20:])
            o = px
            c = prev_20_hi * 1.0018
            h = c * 1.0004
            l = o * 0.9994
            vol = 1000.0 * last_vol_mult
        out.append(
            CandleDTO(
                timestamp_open_ms=start_ms + i * 900_000,
                timestamp_close_ms=start_ms + (i + 1) * 900_000,
                symbol=symbol,
                interval="15m",
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{h:.4f}"),
                low=Decimal(f"{l:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal(f"{vol:.2f}"),
                num_trades=150,
            )
        )
        px = c
    return out


def test_v302_gate1_backtest_live_parity_modest_oi_and_liquidation_guard() -> None:
    """
    BOLT v3.0.2 Backtest-to-Live Gate 1 Parity:
    1. A clean Engine A breakout matching `backtest_v3.py` (`ADX >= 25`, `20-bar Donchian`,
       `1H/4H EMA aligned`, `RVOL >= 2.2x`, `CLV >= 0.65`) with modest live `OI_1h = +0.3%`
       PASSES `Gate1QuantFilter` and reaches `quant_composite_score >= 76` (strictly >= backtest `None`).
    2. Severe 15m liquidation flush (`oi_delta_15m_pct = -3.5% <= -3.0%`) is STILL rejected.
    3. Severe 1h OI collapse (`oi_delta_1h_pct = -2.5% < -1.5%`) is STILL rejected.
    """
    candles = _make_100h_breakout_15m_candles(symbol="SOL", bars=400, last_vol_mult=2.8)
    last_close = candles[-1].close
    asset = HyperliquidAssetContextDTO(
        coin="SOL",
        asset_index=2,
        sz_decimals=2,
        max_leverage=20,
        day_ntl_vlm=Decimal("45000000"),
        funding_hourly=-0.00001,
        open_interest=5_000_000.0,
        mark_px=last_close,
        mid_px=last_close,
        oracle_px=last_close,
        prev_day_px=candles[-96].close,
        impact_bid_px=last_close - Decimal("0.01"),
        impact_ask_px=last_close + Decimal("0.01"),
    )
    gate1 = Gate1QuantFilter(
        hl_min_adx_15m=25.0,
        hl_require_1h_ema_trend=True,
        hl_donchian_breakout_bars=20,
    )
    now_ms = candles[-1].timestamp_close_ms

    # Exact backtest baseline (oi_delta_1h_pct=None) vs live modest OI (+0.3%)
    bt_score = Gate1QuantFilter.compute_momentum_composite_score(
        rvol_ratio=2.8,
        oi_delta_1h_pct=None,
        directional_clv=0.85,
        vwap_zscore=0.9,
        funding_hourly=-0.00001,
        direction=SignalDirection.LONG,
    )
    live_score = Gate1QuantFilter.compute_momentum_composite_score(
        rvol_ratio=2.8,
        oi_delta_1h_pct=0.003,
        directional_clv=0.85,
        vwap_zscore=0.9,
        funding_hourly=-0.00001,
        direction=SignalDirection.LONG,
    )
    boosted_score = Gate1QuantFilter.compute_momentum_composite_score(
        rvol_ratio=2.8,
        oi_delta_1h_pct=0.045,
        directional_clv=0.85,
        vwap_zscore=0.9,
        funding_hourly=-0.00001,
        direction=SignalDirection.LONG,
    )
    assert live_score >= bt_score >= Decimal("76")
    assert boosted_score > live_score

    # 1. Live modest OI (+0.3%) PASSES Gate 1 cleanly!
    anom_ok = gate1.evaluate_hyperliquid_asset(
        asset=asset,
        candles_15m=candles,
        oi_delta_1h_pct=0.003,
        oi_delta_15m_pct=0.001,
        btc_1h_return_pct=0.005,
        now_ms=now_ms,
    )
    assert anom_ok is not None
    assert anom_ok.strategy_type == StrategyType.MOMENTUM_BREAKOUT
    assert anom_ok.proposed_direction == SignalDirection.LONG
    assert anom_ok.quant_composite_score >= Decimal("76")

    # 2. Liquidation flush guard (`oi_delta_15m <= -3.0%`) MUST STILL REJECT!
    anom_liq = gate1.evaluate_hyperliquid_asset(
        asset=asset,
        candles_15m=candles,
        oi_delta_1h_pct=0.003,
        oi_delta_15m_pct=-0.035,
        btc_1h_return_pct=0.005,
        now_ms=now_ms,
    )
    assert anom_liq is None
    assert "oi_15m=-3.5%" in gate1._last_drop_reasons.get("SOL", "")

    # 3. Severe 1h OI collapse (`oi_delta_1h < -1.5%`) MUST STILL REJECT!
    anom_collapse = gate1.evaluate_hyperliquid_asset(
        asset=asset,
        candles_15m=candles,
        oi_delta_1h_pct=-0.025,
        oi_delta_15m_pct=-0.005,
        btc_1h_return_pct=0.005,
        now_ms=now_ms,
    )
    assert anom_collapse is None
    assert "OI_1h=-2.5%" in gate1._last_drop_reasons.get("SOL", "")


@pytest.mark.asyncio
async def test_v302_gate1_100h_fetch_window_top30_prefilter_and_drop_telemetry(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.0.2 100h Fetch Window, Top-30 Liquid Pre-Filter & Specific Drop Telemetry:
    1. Verifies `scan_hyperliquid` fetches >= 92h (100h = 400 bars) of 15m candles so
       1H EMA50 and 4H EMA20 + 3-bar slope are always fully converged.
    2. Verifies top liquid coins with flat OI_1h (+0.2% < +1.8%) are NOT dropped before
       candle evaluation, while specific per-condition drop reasons appear in `GATE1_SCAN`.
    """
    candles_sol = _make_100h_breakout_15m_candles(symbol="SOL", bars=400, last_vol_mult=2.8)
    # Build oscillating low-ADX chop series for ETH so it gets dropped with explicit `ADX=` or `RVOL=` reason
    start_ms = candles_sol[0].timestamp_open_ms
    candles_eth: List[CandleDTO] = []
    for i in range(400):
        osc = 3000.0 + (4.0 if i % 2 == 0 else -4.0)
        osc_prev = 3000.0 + (-4.0 if i % 2 == 0 else 4.0)
        candles_eth.append(
            CandleDTO(
                timestamp_open_ms=start_ms + i * 900_000,
                timestamp_close_ms=start_ms + (i + 1) * 900_000,
                symbol="ETH",
                interval="15m",
                open=Decimal(f"{osc_prev:.2f}"),
                high=Decimal("3006.00"),
                low=Decimal("2994.00"),
                close=Decimal(f"{osc:.2f}"),
                volume=Decimal("3000.00" if i == 399 else "1000.00"),
                num_trades=100,
            )
        )
    candles_btc_1h = _make_1h_trend_candles("BTC", 90000.0, 0.0005, count=120)
    candles_btc_15m = _make_100h_breakout_15m_candles(symbol="BTC", bars=400, last_vol_mult=1.2)
    fetch_calls: List[Dict[str, Any]] = []

    class _MockParityHLClient:
        async def fetch_meta_and_asset_ctxs(self) -> List[HyperliquidAssetContextDTO]:
            return [
                HyperliquidAssetContextDTO(
                    coin="BTC",
                    asset_index=0,
                    sz_decimals=4,
                    max_leverage=25,
                    day_ntl_vlm=Decimal("900000000"),
                    funding_hourly=0.00001,
                    open_interest=10_000_000.0,
                    mark_px=candles_btc_15m[-1].close,
                    mid_px=candles_btc_15m[-1].close,
                    oracle_px=candles_btc_15m[-1].close,
                    prev_day_px=candles_btc_15m[-96].close,
                ),
                HyperliquidAssetContextDTO(
                    coin="SOL",
                    asset_index=1,
                    sz_decimals=2,
                    max_leverage=20,
                    day_ntl_vlm=Decimal("120000000"),
                    funding_hourly=-0.00001,
                    open_interest=5_000_000.0,
                    mark_px=candles_sol[-1].close,
                    mid_px=candles_sol[-1].close,
                    oracle_px=candles_sol[-1].close,
                    prev_day_px=candles_sol[-96].close,
                ),
                HyperliquidAssetContextDTO(
                    coin="ETH",
                    asset_index=2,
                    sz_decimals=3,
                    max_leverage=25,
                    day_ntl_vlm=Decimal("350000000"),
                    funding_hourly=0.000005,
                    open_interest=8_000_000.0,
                    mark_px=Decimal("3000.00"),
                    mid_px=Decimal("3000.00"),
                    oracle_px=Decimal("3000.00"),
                    prev_day_px=Decimal("3000.00"),
                ),
            ]

        async def fetch_candles(
            self,
            coin: str,
            interval: str,
            start_time_ms: int,
            end_time_ms: int,
        ) -> List[CandleDTO]:
            fetch_calls.append(
                {
                    "coin": coin,
                    "interval": interval,
                    "span_ms": end_time_ms - start_time_ms,
                }
            )
            if interval == "1h":
                return candles_btc_1h
            if coin == "SOL":
                return candles_sol
            if coin == "ETH":
                return candles_eth
            return candles_btc_15m

    tel_path = tmp_path / "gate1_v302_tel.jsonl"
    tel_bus = TelemetryEventBus(str(tel_path))
    gate1 = Gate1QuantFilter(
        hyperliquid_client=_MockParityHLClient(),  # type: ignore[arg-type]
        hl_min_adx_15m=25.0,
        hl_require_1h_ema_trend=True,
        hl_donchian_breakout_bars=20,
        hl_prefilter_top_liquid_coins=30,
        telemetry_bus=tel_bus,
    )
    # Modest/flat OI (+0.2% < +1.8%) across all 3 top liquid coins -> MUST still fetch & pass SOL!
    anoms = await gate1.scan_hyperliquid(
        oi_deltas={"BTC": 0.001, "SOL": 0.002, "ETH": 0.001},
    )
    assert [a.symbol_or_market_id for a in anoms] == ["SOL"]

    # Verify 100h (>= 92h) 15m candle fetch window for candidate evaluation
    sol_fetches = [c for c in fetch_calls if c["coin"] == "SOL" and c["interval"] == "15m"]
    assert len(sol_fetches) == 1
    assert sol_fetches[0]["span_ms"] >= 92 * 3_600_000
    assert sol_fetches[0]["span_ms"] == 100 * 3_600_000

    # Verify explicit per-condition drop telemetry (NOT generic "failed HTF/RVOL/CLV/RSI quant filter")
    tel_text = tel_path.read_text(encoding="utf-8")
    assert "failed HTF/RVOL/CLV/RSI quant filter" not in tel_text
    assert "ADX=" in tel_text or "RVOL=" in tel_text


@pytest.mark.asyncio
async def test_v302_ai_radar_retry_gemini_fallback_and_dashboard_quota_sync(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.0.2 AI Radar Resilience & Dashboard Quota Sync:
    1. When DeepSeek returns empty content twice, `AiRadarService.refresh_radar()` performs
       1 retry and falls back cleanly to `gemini-decision-1` (`POST /v1beta/decisions`).
    2. Persists the radar call in SQLite `ai_radar_calls` so `/api/v1/overview` and
       `/api/v1/snapshot` reflect actual 24h AI usage (`ai_calls_used_24h >= 1`).
    """
    from src.infrastructure.llm.router import DeepSeekRouter

    db_file = tmp_path / "radar_fallback_v302.db"
    tel_file = tmp_path / "radar_fallback_tel.jsonl"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        hazard_repo = HazardBlacklistRepository(client)
        macro_repo = MacroRadarRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        now = datetime.now(timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)

        call_counts = {"deepseek": 0, "gemini": 0}

        def llm_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "deepseek.com" in url:
                call_counts["deepseek"] += 1
                # Simulate DeepSeek returning empty content on every attempt
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {"message": {"role": "assistant", "content": ""}}
                        ]
                    },
                )
            if "generativelanguage.googleapis.com" in url:
                call_counts["gemini"] += 1
                return httpx.Response(
                    200,
                    json={
                        "answers": {
                            "is_risk_on": {"type": "noul", "noul": 0.22},
                            "is_risk_off_or_panic": {"type": "noul", "noul": 0.68},
                            "volatility_alert": {"type": "noul", "noul": 0.72},
                            "macro_regime_score": {"type": "score", "score": 1.1},
                        }
                    },
                )
            return httpx.Response(404)

        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            DEEPSEEK_API_KEY="sk-deepseek-test-key",
            GEMINI_API_KEY="AIza-gemini-test-key",
            SQLITE_DB_PATH=str(db_file),
            TELEMETRY_EVENTS_PATH=str(tel_file),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)) as mock_http:
            router = DeepSeekRouter(settings=settings, http_client=mock_http)
            radar = AiRadarService(
                llm_router=router,
                hazard_repo=hazard_repo,
                macro_repo=macro_repo,
                telemetry_bus=TelemetryEventBus(str(tel_file)),
                interval_minutes=60,
                retry_backoff_sec=0.01,
            )
            state = await radar.refresh_radar(["BTC", "ETH", "SOL"], now_utc=now)

        # Primary DeepSeek retried once (plus tool-free retry turn inside scan_macro_and_hazards), then fell back to Gemini!
        assert call_counts["deepseek"] >= 2
        assert call_counts["gemini"] == 1
        assert state.macro_bias == MacroBias.RISK_OFF
        assert state.volatility_alert is True
        assert state.source_model == "gemini-decision-1-fallback"

        # Dashboard Read-Only API reflects persisted radar call in 24h AI quota!
        cfg = DashboardConfig(
            sqlite_db_path=str(db_file),
            telemetry_events_path=str(tel_file),
            access_token="token-v302",
            cors_origins=[],
        )
        app = create_app(config=cfg)
        headers = {"Authorization": "Bearer token-v302"}
        with TestClient(app) as tc:
            ov = tc.get("/api/v1/overview", headers=headers)
            assert ov.status_code == 200
            ov_data = ov.json()
            assert ov_data["ai_calls_used_24h"] == 1
            assert ov_data["ai_calls_24h_used"] == 1
            assert ov_data["ai_radar"]["macro_bias"] == "RISK_OFF"

            snap = tc.get("/api/v1/snapshot", headers=headers)
            assert snap.status_code == 200
            assert snap.json()["summary"]["ai_calls_24h_used"] == 1
    finally:
        await client.close()


def test_v31_engine_b_strict_directional_funding_aave_short_replay() -> None:
    """
    BOLT v3.1 Regression 1 (Exact Day-1 AAVE SHORT Funding-Direction Bug Replay):
    1. Engine B SHORT mean-reversion (`vwap_z >= +2.0`, `RSI >= 76`, `rev_clv >= 0.65`, stalling OI)
       MUST BE REJECTED when `funding_hourly = -0.000008` (negative funding = crowded shorts / short squeeze).
    2. Engine B SHORT MUST BE REJECTED when `funding_hourly < 0` and `funding_rate_1h_delta > 0`
       (active short-squeeze unwind).
    3. Flipping to crowded longs (`funding_hourly = +0.000015 >= +0.000010`) MUST BE ACCEPTED.
    4. Symmetric LONG mean-reversion rejects positive funding (`+0.000008`) and accepts crowded shorts (`-0.000015`).
    """
    # Anchor at 00:00 UTC so all 96 session bars sit in one UTC day, keeping VWAP near 200
    # while the final 10 bars spike > +2.5 SD above VWAP with RSI >= 80
    day_midnight_ms = (1_765_000_000_000 // 86_400_000) * 86_400_000
    candles_short: List[CandleDTO] = []
    px = 200.0
    for i in range(95):
        if i < 82:
            o = 200.0
            c = 200.0 + (0.15 if i % 2 == 0 else -0.15)
            h = max(o, c) + 0.30
            l = min(o, c) - 0.30
            vol = "2000.0" if i < 65 else "1000.0"
        else:
            o = px
            c = px * 1.0065
            h = c * 1.0010
            l = o * 0.9995
            vol = "1000.0"
        candles_short.append(
            CandleDTO(
                timestamp_open_ms=day_midnight_ms + i * 900_000,
                timestamp_close_ms=day_midnight_ms + (i + 1) * 900_000,
                symbol="AAVE",
                interval="15m",
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{h:.4f}"),
                low=Decimal(f"{l:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal(vol),
                num_trades=100,
            )
        )
        px = c
    # Final blow-off exhaustion bar with strong upper wick -> rev_clv for SHORT ~0.82
    candles_short.append(
        CandleDTO(
            timestamp_open_ms=day_midnight_ms + 95 * 900_000,
            timestamp_close_ms=day_midnight_ms + 96 * 900_000,
            symbol="AAVE",
            interval="15m",
            open=Decimal(f"{px * 1.005:.4f}"),
            high=Decimal(f"{px * 1.018:.4f}"),
            low=Decimal(f"{px * 1.000:.4f}"),
            close=Decimal(f"{px * 1.003:.4f}"),
            volume=Decimal("2600.0"),
            num_trades=260,
        )
    )
    now_ms = candles_short[-1].timestamp_close_ms + 5_000
    last_px = candles_short[-1].close

    def _mk_asset(funding_h: float, px_d: Decimal) -> HyperliquidAssetContextDTO:
        return HyperliquidAssetContextDTO(
            coin="AAVE",
            asset_index=5,
            sz_decimals=2,
            max_leverage=10,
            day_ntl_vlm=Decimal("45000000"),
            funding_hourly=funding_h,
            open_interest=3_000_000.0,
            mark_px=px_d,
            mid_px=px_d,
            oracle_px=px_d,
            prev_day_px=Decimal("200.00"),
        )

    gate1 = Gate1QuantFilter(hl_enable_engine_a=False, hl_enable_engine_b=True)

    # 1. Exact Day-1 AAVE SHORT bug replay: negative funding (-0.000008) + stalling OI (0.0%) -> MUST REJECT!
    res_neg = gate1.evaluate_hyperliquid_asset(
        asset=_mk_asset(-0.000008, last_px),
        candles_15m=candles_short,
        oi_delta_1h_pct=0.0,
        oi_delta_15m_pct=0.0,
        btc_1h_return_pct=0.0,
        funding_rate_1h_delta=0.0,
        now_ms=now_ms,
    )
    assert res_neg is None
    assert "mr_funding_misaligned" in gate1._last_drop_reasons.get("AAVE", "")

    # 2. Active short-squeeze unwind (funding < 0 and rising delta > 0) -> MUST REJECT!
    res_unwind = gate1.evaluate_hyperliquid_asset(
        asset=_mk_asset(-0.000004, last_px),
        candles_15m=candles_short,
        oi_delta_1h_pct=-0.01,
        oi_delta_15m_pct=0.0,
        btc_1h_return_pct=0.0,
        funding_rate_1h_delta=0.000010,
        now_ms=now_ms,
    )
    assert res_unwind is None

    # 3. Crowded longs (+0.000015 >= +0.000010) -> MUST ACCEPT as MEAN_REVERSION_SQUEEZE SHORT!
    res_ok = gate1.evaluate_hyperliquid_asset(
        asset=_mk_asset(0.000015, last_px),
        candles_15m=candles_short,
        oi_delta_1h_pct=0.0,
        oi_delta_15m_pct=0.0,
        btc_1h_return_pct=0.0,
        funding_rate_1h_delta=0.0,
        now_ms=now_ms,
    )
    assert res_ok is not None
    assert res_ok.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
    assert res_ok.proposed_direction == SignalDirection.SHORT

    # 4. Symmetric LONG mean-reversion: oversold dump with hammer wick
    candles_long: List[CandleDTO] = []
    px_l = 200.0
    for i in range(95):
        if i < 82:
            o = 200.0
            c = 200.0 + (-0.15 if i % 2 == 0 else 0.15)
            h = max(o, c) + 0.30
            l = min(o, c) - 0.30
            vol = "2000.0" if i < 65 else "1000.0"
        else:
            o = px_l
            c = px_l * 0.9935
            h = o * 1.0005
            l = c * 0.9990
            vol = "1000.0"
        candles_long.append(
            CandleDTO(
                timestamp_open_ms=day_midnight_ms + i * 900_000,
                timestamp_close_ms=day_midnight_ms + (i + 1) * 900_000,
                symbol="AAVE",
                interval="15m",
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{h:.4f}"),
                low=Decimal(f"{l:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal(vol),
                num_trades=100,
            )
        )
        px_l = c
    candles_long.append(
        CandleDTO(
            timestamp_open_ms=day_midnight_ms + 95 * 900_000,
            timestamp_close_ms=day_midnight_ms + 96 * 900_000,
            symbol="AAVE",
            interval="15m",
            open=Decimal(f"{px_l * 0.995:.4f}"),
            high=Decimal(f"{px_l * 1.000:.4f}"),
            low=Decimal(f"{px_l * 0.982:.4f}"),
            close=Decimal(f"{px_l * 0.997:.4f}"),
            volume=Decimal("2600.0"),
            num_trades=260,
        )
    )
    last_px_l = candles_long[-1].close
    res_long_bad = gate1.evaluate_hyperliquid_asset(
        asset=_mk_asset(0.000008, last_px_l),
        candles_15m=candles_long,
        oi_delta_1h_pct=0.0,
        oi_delta_15m_pct=0.0,
        btc_1h_return_pct=0.0,
        now_ms=now_ms,
    )
    assert res_long_bad is None
    res_long_ok = gate1.evaluate_hyperliquid_asset(
        asset=_mk_asset(-0.000015, last_px_l),
        candles_15m=candles_long,
        oi_delta_1h_pct=0.0,
        oi_delta_15m_pct=0.0,
        btc_1h_return_pct=0.0,
        now_ms=now_ms,
    )
    assert res_long_ok is not None
    assert res_long_ok.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
    assert res_long_ok.proposed_direction == SignalDirection.LONG


@pytest.mark.asyncio
async def test_v31_climax_blowoff_cap_counter_radar_guard_and_6h_sl_whipsaw_cooldown(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.1 Regression 2 (Exact Day-1 AAVE LONG Climax + RISK_OFF Counter-Trend + 6h Post-SL Cooldown):
    1. Engine A rejects `RVOL=11.71x, CLV=0.67` (and `RVOL=8.5x, CLV=0.72 < 0.80` or `RVOL=10.5x, CLV=0.95`),
       while allowing `RVOL=8.5x, CLV=0.88 >= 0.80` (`<= 10.0x`).
    2. Macro Radar Guard (`RADAR_COUNTER_BIAS_MIN_SCORE=92`):
       - `RISK_OFF` blocks counter-trend `LONG` with `score=84` (or `NEUTRAL` BTC regime) in Shield & Gate 3.
       - `RISK_OFF` allows `LONG` ONLY when `score >= 92` AND `btc_regime == SEVERE_BULL` (at `0.75x` scale).
       - Symmetric `RISK_ON` blocks counter-trend `SHORT` unless `score >= 92` AND `btc_regime == SEVERE_BEAR`.
    3. Per-Symbol 6h Post-SL Whipsaw Cooldown (`SYMBOL_SL_COOLDOWN_HOURS=6`):
       - After `AAVE SHORT` closes at `STOP_LOSS_HIT`, re-entering `AAVE` in EITHER direction within 6h is blocked,
         while unrelated symbol `SOL` passes, and `AAVE` unlocks cleanly at `6h + 1m`.
    """
    # 1. Engine A Climax Blow-Off Rejection (AAVE LONG RVOL=11.71x, CLV=0.67)
    base_candles = _make_100h_breakout_15m_candles(symbol="AAVE", bars=400, last_vol_mult=11.71)
    # Adjust final candle so directional CLV = 0.67 (upper rejection wick on climax spike!)
    c_last = base_candles[-1]
    lo_f = float(c_last.low)
    hi_f = float(c_last.close) + (float(c_last.close) - lo_f) * (0.33 / 0.67)
    climax_candles = base_candles[:-1] + [
        c_last.model_copy(update={"high": Decimal(f"{hi_f:.4f}")})
    ]
    now_ms = climax_candles[-1].timestamp_close_ms + 5_000
    aave_asset = HyperliquidAssetContextDTO(
        coin="AAVE",
        asset_index=5,
        sz_decimals=2,
        max_leverage=10,
        day_ntl_vlm=Decimal("60000000"),
        funding_hourly=-0.00001,
        open_interest=4_000_000.0,
        mark_px=climax_candles[-1].close,
        mid_px=climax_candles[-1].close,
        oracle_px=climax_candles[-1].close,
        prev_day_px=climax_candles[-96].close,
    )
    gate1 = Gate1QuantFilter(
        hl_min_adx_15m=25.0,
        hl_require_1h_ema_trend=True,
        hl_donchian_breakout_bars=20,
        hl_max_climax_rvol=8.0,
        hl_unconditional_climax_rvol=10.0,
        hl_enable_engine_b=False,
    )
    dropped_climax = gate1.evaluate_hyperliquid_asset(
        asset=aave_asset,
        candles_15m=climax_candles,
        oi_delta_1h_pct=0.02,
        oi_delta_15m_pct=0.005,
        btc_1h_return_pct=0.005,
        now_ms=now_ms,
    )
    assert dropped_climax is None
    assert "climax_blowoff" in gate1._last_drop_reasons.get("AAVE", "")

    # RVOL=8.5x with strong close (CLV >= 0.85) passes (<= 10x unconditional cap)
    strong_candles = _make_100h_breakout_15m_candles(symbol="AAVE", bars=400, last_vol_mult=8.5)
    aave_strong_asset = aave_asset.model_copy(
        update={
            "mark_px": strong_candles[-1].close,
            "mid_px": strong_candles[-1].close,
            "oracle_px": strong_candles[-1].close,
        }
    )
    passed_strong = gate1.evaluate_hyperliquid_asset(
        asset=aave_strong_asset,
        candles_15m=strong_candles,
        oi_delta_1h_pct=0.02,
        oi_delta_15m_pct=0.005,
        btc_1h_return_pct=0.005,
        now_ms=strong_candles[-1].timestamp_close_ms + 5_000,
    )
    assert passed_strong is not None
    assert passed_strong.proposed_direction == SignalDirection.LONG

    # RVOL=10.5x even with high CLV (~0.88) MUST STILL REJECT (unconditional > 10.0x cap)
    blowoff_candles = _make_100h_breakout_15m_candles(symbol="AAVE", bars=400, last_vol_mult=10.5)
    dropped_uncond = gate1.evaluate_hyperliquid_asset(
        asset=aave_asset.model_copy(
            update={
                "mark_px": blowoff_candles[-1].close,
                "mid_px": blowoff_candles[-1].close,
                "oracle_px": blowoff_candles[-1].close,
            }
        ),
        candles_15m=blowoff_candles,
        oi_delta_1h_pct=0.02,
        oi_delta_15m_pct=0.005,
        btc_1h_return_pct=0.005,
        now_ms=blowoff_candles[-1].timestamp_close_ms + 5_000,
    )
    assert dropped_uncond is None
    assert "climax_blowoff" in gate1._last_drop_reasons.get("AAVE", "")

    # 2. Macro Radar Alignment Guard + 3. Per-Symbol 6h Post-SL Whipsaw Cooldown
    db_file = tmp_path / "v31_guards.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        anom_repo = AnomalyRepository(client)
        verif_repo = AIVerificationRepository(client)
        hazard_repo = HazardBlacklistRepository(client)
        macro_repo = MacroRadarRepository(client)
        now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)

        class _RiskOffRouter:
            async def scan_macro_and_hazards(self, top_symbols: Any, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
                return {
                    "macro_bias": "RISK_OFF",
                    "volatility_alert": False,
                    "confidence_0_to_1": 0.85,
                    "summary": "Macro headwinds",
                    "source_model": "deepseek-flash",
                    "hazards": [],
                }

        radar = AiRadarService(
            llm_router=_RiskOffRouter(),  # type: ignore[arg-type]
            hazard_repo=hazard_repo,
            macro_repo=macro_repo,
        )
        risk_off_state = await radar.refresh_once(["BTC", "AAVE", "SOL"], now_utc=now)
        settings = Settings(_env_file=None, SQLITE_DB_PATH=str(db_file))  # type: ignore[call-arg]
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            starting_daily_equity_usd=Decimal("100.00"),
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
            verification_repo=verif_repo,
            ai_radar=radar,
        )

        aave_long_84 = _make_hl_anomaly(
            "a-long-84", symbol="AAVE", direction=SignalDirection.LONG, now=now
        ).model_copy(update={"quant_composite_score": Decimal("84")})
        aave_long_94 = _make_hl_anomaly(
            "a-long-94", symbol="AAVE", direction=SignalDirection.LONG, now=now
        ).model_copy(update={"quant_composite_score": Decimal("94")})
        btc_neutral = BtcMacroRegimeDTO(state=BtcRegimeState.NEUTRAL)
        btc_severe_bull = BtcMacroRegimeDTO(state=BtcRegimeState.SEVERE_BULL)

        # Counter-trend LONG in RISK_OFF with score=84 -> BLOCKED in Shield & Gate 3
        shield_blocked = await pmgr.filter_anomalies_pre_gate2(
            [aave_long_84], risk_engine=engine, now_utc=now, btc_regime=btc_severe_bull
        )
        assert shield_blocked == []
        g3_blocked = await engine.evaluate_and_size(
            aave_long_84,
            _make_verif("a-long-84", prob=0.70, score=84),
            now_utc=now,
            btc_regime=btc_severe_bull,
            macro_radar_state=risk_off_state,
        )
        assert g3_blocked is None
        assert engine.last_rejection_code == "RADAR_COUNTER_BIAS_BLOCK"

        # Score >= 92 WITHOUT SEVERE_BULL -> STILL BLOCKED
        g3_no_bull = await engine.evaluate_and_size(
            aave_long_94,
            _make_verif("a-long-94", prob=0.70, score=94),
            now_utc=now,
            btc_regime=btc_neutral,
            macro_radar_state=risk_off_state,
        )
        assert g3_no_bull is None
        assert engine.last_rejection_code == "RADAR_COUNTER_BIAS_BLOCK"

        # Score >= 92 WITH SEVERE_BULL -> ALLOWED!
        g3_override = await engine.evaluate_and_size(
            aave_long_94,
            _make_verif("a-long-94", prob=0.70, score=94),
            now_utc=now,
            btc_regime=btc_severe_bull,
            macro_radar_state=risk_off_state,
        )
        assert g3_override is not None

        # Symmetric RISK_ON blocks SHORT unless score >= 92 AND SEVERE_BEAR
        risk_on_state = risk_off_state.model_copy(update={"macro_bias": MacroBias.RISK_ON})
        sol_short_88 = _make_hl_anomaly(
            "a-short-88", symbol="SOL", direction=SignalDirection.SHORT, now=now
        ).model_copy(update={"quant_composite_score": Decimal("88")})
        sol_short_93 = _make_hl_anomaly(
            "a-short-93", symbol="SOL", direction=SignalDirection.SHORT, now=now
        ).model_copy(update={"quant_composite_score": Decimal("93")})
        assert (
            await engine.evaluate_and_size(
                sol_short_88,
                _make_verif("a-short-88", prob=0.70, score=88),
                now_utc=now,
                btc_regime=BtcMacroRegimeDTO(state=BtcRegimeState.SEVERE_BEAR),
                macro_radar_state=risk_on_state,
            )
            is None
        )
        assert (
            await engine.evaluate_and_size(
                sol_short_93,
                _make_verif("a-short-93", prob=0.70, score=93),
                now_utc=now,
                btc_regime=BtcMacroRegimeDTO(state=BtcRegimeState.SEVERE_BEAR),
                macro_radar_state=risk_on_state,
            )
            is not None
        )

        # 3. 6h Post-SL Whipsaw Cooldown: insert AAVE SHORT closed by STOP_LOSS_HIT at `now`
        await anom_repo.save_anomaly(aave_long_94, passed_gate2=True)
        await trade_repo.create_trade(
            TradeRecordDTO(
                order_id="ord-aave-sl-1",
                anomaly_id=aave_long_94.anomaly_id,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="AAVE",
                execution_mode=ExecutionMode.PAPER,
                direction=SignalDirection.SHORT,
                status=OrderStatus.CLOSED_SL,
                entry_price=Decimal("200.00"),
                exit_price=Decimal("206.00"),
                stop_loss_price=Decimal("206.00"),
                take_profit_price=Decimal("194.00"),
                position_size_usd=Decimal("40.00"),
                position_size_units=Decimal("0.20"),
                realized_pnl_usd=Decimal("-1.25"),
                close_reason="STOP_LOSS_HIT",
                opened_at_utc=now - timedelta(hours=1),
                closed_at_utc=now,
            )
        )

        # 2h later: AAVE in BOTH LONG and SHORT directions MUST BE BLOCKED; SOL passes!
        t_2h = now + timedelta(hours=2)
        aave_short_2h = _make_hl_anomaly(
            "a-aave-2h", symbol="AAVE", direction=SignalDirection.SHORT, now=t_2h
        ).model_copy(update={"quant_composite_score": Decimal("86")})
        sol_short_2h = _make_hl_anomaly(
            "a-sol-2h", symbol="SOL", direction=SignalDirection.SHORT, now=t_2h
        ).model_copy(update={"quant_composite_score": Decimal("86")})
        passed_2h = await pmgr.filter_anomalies_pre_gate2(
            [aave_short_2h, sol_short_2h], risk_engine=engine, now_utc=t_2h, btc_regime=btc_neutral
        )
        assert [a.symbol_or_market_id for a in passed_2h] == ["SOL"]

        g3_whipsaw = await engine.evaluate_and_size(
            aave_long_94.model_copy(update={"timestamp_utc": t_2h}),
            _make_verif("a-long-94", prob=0.70, score=94),
            now_utc=t_2h,
            btc_regime=btc_severe_bull,
            macro_radar_state=risk_off_state,
        )
        assert g3_whipsaw is None
        assert engine.last_rejection_code == "SL_WHIPSAW_COOLDOWN"

        # 6h + 1m later: AAVE cooldown expired -> ALLOWED!
        t_6h1m = now + timedelta(hours=6, minutes=1)
        g3_unlocked = await engine.evaluate_and_size(
            aave_short_2h.model_copy(update={"timestamp_utc": t_6h1m}),
            _make_verif("a-aave-2h", prob=0.70, score=86),
            now_utc=t_6h1m,
            btc_regime=btc_neutral,
            macro_radar_state=risk_off_state,
        )
        assert g3_unlocked is not None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v31_early_be_partial_tp1_and_runner_exhaustion_tightening(
    tmp_path: Path,
) -> None:
    """
    BOLT v3.1 Regression 3 (LIT SHORT Early BE Lock + +1.00R Partial-TP1 + 0.75x ATR Exhaustion Runner):
    1. Stage 1 Early Profit Lock (`0.95R -> +0.10R`) protects a winning SHORT from reversing into a full `-1.0R` SL
       (closing as `CLOSED_BE` with `realized_pnl_usd >= 0`).
    2. Stage 2 Early Partial-TP1 (`+1.00R`) harvests 50%, unlocks 50% margin, and locks remaining runner floor to `+0.30R`.
    3. Stage 3 Dynamic Runner (`1.2x ATR`) + Momentum Exhaustion Tighten (`0.75x ATR` past `+2.0R` when 15m RSI
       hits extreme `<= 18` for SHORT / `>= 82` for LONG with opposing rejection wick `dir_clv < 0.30`).
    """
    # Verify exhaustion detector directly
    assert Gate3RiskEngine.detect_runner_exhaustion(SignalDirection.LONG, rsi_14=83.5, directional_clv=0.22) is True
    assert Gate3RiskEngine.detect_runner_exhaustion(SignalDirection.LONG, rsi_14=83.5, directional_clv=0.55) is False
    assert Gate3RiskEngine.detect_runner_exhaustion(SignalDirection.SHORT, rsi_14=16.5, directional_clv=0.25) is True
    assert Gate3RiskEngine.detect_runner_exhaustion(SignalDirection.SHORT, rsi_14=25.0, directional_clv=0.18) is False

    db_file = tmp_path / "v31_runner.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        brier_repo = BrierRepository(client)
        now = datetime(2026, 12, 7, 14, 0, 0, tzinfo=timezone.utc)
        await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)

        settings = Settings(_env_file=None, SQLITE_DB_PATH=str(db_file))  # type: ignore[call-arg]
        engine = Gate3RiskEngine(
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            brier_repo=brier_repo,
            starting_daily_equity_usd=Decimal("100.00"),
        )
        pmgr = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            brier_repo=brier_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )

        # Part A: LIT SHORT reaches +0.97R then reverses -> closes at Stage 1 +0.10R BE instead of -1.0R SL!
        lit_anom = _make_hl_anomaly(
            "a-lit-be",
            symbol="LIT",
            direction=SignalDirection.SHORT,
            price=Decimal("100.00"),
            atr_14=Decimal("1.50"),
            now=now,
        )
        lit_verif = _make_verif("a-lit-be", prob=0.70, score=84)
        await anom_repo.save_anomaly(lit_anom, passed_gate2=True)
        ord_be = await engine.evaluate_and_size(lit_anom, lit_verif, now_utc=now)
        assert ord_be is not None
        assert ord_be.stop_loss_price == Decimal("103.6")
        assert ord_be.take_profit_price == Decimal("96.4")  # +1.00R Partial-TP1
        t_open = await pmgr.execute_approved_order(ord_be, verification=lit_verif, now_utc=now)

        # Move to +0.97R ($96.50, between +0.95R=$96.58 and +1.00R=$96.40) -> SL tightens to +0.10R ($99.64)
        await pmgr.reconcile_open_positions(
            live_prices={"LIT": Decimal("96.50")},
            atr_by_symbol={"LIT": Decimal("1.50")},
            now_utc=now + timedelta(minutes=10),
        )
        t_s1 = await trade_repo.get_trade(t_open.order_id)
        assert t_s1 is not None and t_s1.ratchet_stage == 1
        assert t_s1.stop_loss_price == Decimal("99.64")

        # Reversal to $99.70 hits BE lock -> CLOSED_BE with >= $0 realized PnL (avoids full -$1.50 SL!)
        await pmgr.reconcile_open_positions(
            live_prices={"LIT": Decimal("99.70")},
            atr_by_symbol={"LIT": Decimal("1.50")},
            now_utc=now + timedelta(minutes=20),
        )
        t_be_closed = await trade_repo.get_trade(t_open.order_id)
        assert t_be_closed is not None
        assert t_be_closed.status == OrderStatus.CLOSED_BE
        assert t_be_closed.close_reason == "TRAILING_BE_HIT"
        assert t_be_closed.realized_pnl_usd >= Decimal("0")

        # Part B: SOL SHORT triggers +1.00R Partial-TP1 -> +0.30R floor -> 1.2x ATR trail -> 0.75x ATR Exhaustion Tighten!
        sol_anom = _make_hl_anomaly(
            "a-sol-exh",
            symbol="SOL",
            direction=SignalDirection.SHORT,
            price=Decimal("100.00"),
            atr_14=Decimal("1.50"),
            now=now + timedelta(minutes=30),
        )
        sol_verif = _make_verif("a-sol-exh", prob=0.70, score=86)
        await anom_repo.save_anomaly(sol_anom, passed_gate2=True)
        ord_run = await engine.evaluate_and_size(sol_anom, sol_verif, now_utc=now + timedelta(minutes=30))
        assert ord_run is not None
        t_run = await pmgr.execute_approved_order(ord_run, verification=sol_verif, now_utc=now + timedelta(minutes=30))

        # Trigger Stage 2 Partial-TP1 (+1.00R = $96.40) -> 50% harvested, runner floor = $98.92 (+0.30R)
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("96.20")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=45),
        )
        t_s2 = await trade_repo.get_trade(t_run.order_id)
        assert t_s2 is not None and t_s2.partial_tp_taken is True
        assert t_s2.stop_loss_price == Decimal("98.92")

        # Push to +2.50R ($91.00) WITHOUT exhaustion -> standard 1.2x ATR trail = 91.00 + 1.2*1.50 = $92.80
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("91.00")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=60),
            exhaustion_by_symbol={"SOL": False},
        )
        t_norm = await trade_repo.get_trade(t_run.order_id)
        assert t_norm is not None
        assert t_norm.stop_loss_price == Decimal("92.8")

        # Exhaustion signal detected at $91.00 (> +2.0R) -> tightens to 0.75x ATR = 91.00 + 1.125 = $92.125!
        await pmgr.reconcile_open_positions(
            live_prices={"SOL": Decimal("91.00")},
            atr_by_symbol={"SOL": Decimal("1.50")},
            now_utc=now + timedelta(minutes=75),
            exhaustion_by_symbol={"SOL": True},
        )
        t_exh = await trade_repo.get_trade(t_run.order_id)
        assert t_exh is not None
        assert t_exh.stop_loss_price == Decimal("92.125")
    finally:
        await client.close()
