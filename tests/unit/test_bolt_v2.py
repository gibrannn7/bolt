import csv
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, List, Optional
import aiosqlite
import pytest

from src.config.settings import Settings
from src.domain.dtos import (
    AIVerificationResultDTO,
    CandleDTO,
    CatalystExtractionDTO,
    Gate2VerdictDTO,
    GeminiDecisionOutputDTO,
    HyperliquidAssetContextDTO,
    MarketAnomalyDTO,
    PolymarketCandidateDTO,
)
from src.domain.enums import (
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
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.infrastructure.llm.prompts import (
    STEP2A_SYSTEM_PROMPT,
    STEP2B_SYSTEM_PROMPT,
    build_gemini_decision_questions,
    build_step2a_user_prompt,
    build_step2b_masked_user_payload,
)
from src.use_cases.gate1_quant_filter import (
    Gate1QuantFilter,
    calculate_ema_series,
    calculate_rsi_14,
)
from src.use_cases.gate2_ai_verifier import Gate2AIVerifier
from src.use_cases.gate3_risk_engine import Gate3RiskEngine
from src.use_cases.portfolio_manager import PortfolioManager


def _make_hl_candles(
    base_price: Decimal,
    count: int = 24,
    *,
    last_open: Decimal,
    last_high: Decimal,
    last_low: Decimal,
    last_close: Decimal,
    last_volume: Decimal,
    baseline_volume: Decimal = Decimal("1000"),
    start_ms: int = 1_765_000_000_000,
    oscillation: Decimal = Decimal("1.0"),
    bar_range: Decimal = Decimal("1.0"),
) -> List[CandleDTO]:
    candles: List[CandleDTO] = []
    for i in range(count - 1):
        open_ms = start_ms + i * 900_000
        close_ms = open_ms + 900_000
        # Realistic intraday oscillation around base_price so Daily VWAP StdDev is non-degenerate
        px = base_price + (oscillation if (i % 2 == 0) else -oscillation)
        candles.append(
            CandleDTO(
                timestamp_open_ms=open_ms,
                timestamp_close_ms=close_ms,
                symbol="TEST",
                interval="15m",
                open=px,
                high=px + bar_range,
                low=max(Decimal("0.01"), px - bar_range),
                close=px,
                volume=baseline_volume,
                num_trades=100,
            )
        )
    last_open_ms = start_ms + (count - 1) * 900_000
    candles.append(
        CandleDTO(
            timestamp_open_ms=last_open_ms,
            timestamp_close_ms=last_open_ms + 900_000,
            symbol="TEST",
            interval="15m",
            open=last_open,
            high=last_high,
            low=last_low,
            close=last_close,
            volume=last_volume,
            num_trades=250,
        )
    )
    return candles


def test_v20_short_clv_convention_and_prompt_clarity() -> None:
    """
    Forensic Bug #1:
    - SHORT signal closing near bar low emits `raw_clv_ratio` near 0.0 AND `clv_ratio`
      (directional close strength) near 1.0.
    - Step 2A & Step 2B payloads explicitly expose `raw_clv_0_to_1` and
      `directional_close_strength_0_to_1`, and system prompts / Gemini questions state
      the SHORT convention unambiguously.
    """
    gate1 = Gate1QuantFilter()
    # 23 flat bars around 100.0, final SHORT breakdown candle open=99.6, high=99.8, low=98.0, close=98.1
    # raw_clv = (98.1 - 98.0) / (99.8 - 98.0) = 0.0556; directional_clv = 1 - 0.0556 = 0.9444
    candles = _make_hl_candles(
        base_price=Decimal("100.0"),
        count=24,
        last_open=Decimal("99.6"),
        last_high=Decimal("99.8"),
        last_low=Decimal("98.0"),
        last_close=Decimal("98.1"),
        last_volume=Decimal("2600"),
        oscillation=Decimal("1.5"),
        bar_range=Decimal("1.0"),
    )
    asset = HyperliquidAssetContextDTO(
        coin="XRP",
        asset_index=3,
        sz_decimals=2,
        max_leverage=20,
        day_ntl_vlm=Decimal("25000000"),
        funding_hourly=0.00002,  # Positive funding opposes SHORT -> squeeze bonus!
        open_interest=5_000_000.0,
        mark_px=Decimal("98.1"),
        mid_px=Decimal("98.1"),
        oracle_px=Decimal("98.15"),
        prev_day_px=Decimal("100.0"),
    )
    anom = gate1.evaluate_hyperliquid_asset(
        asset=asset,
        candles_15m=candles,
        oi_delta_1h_pct=0.04,
        btc_1h_return_pct=-0.005,
        now_ms=candles[-1].timestamp_close_ms,
    )
    assert anom is not None
    assert anom.proposed_direction == SignalDirection.SHORT
    assert anom.strategy_type == StrategyType.MOMENTUM_BREAKOUT
    assert anom.raw_clv_ratio is not None
    assert float(anom.raw_clv_ratio) == pytest.approx(0.0556, abs=0.01)
    assert anom.clv_ratio is not None
    assert anom.clv_ratio == pytest.approx(0.9444, abs=0.01)
    assert anom.trigger_candle_close_ts_ms == candles[-1].timestamp_close_ms

    user_2a = build_step2a_user_prompt(anom)
    assert "raw_clv_0_to_1=0.06" in user_2a
    assert "directional_close_strength_0_to_1=0.94" in user_2a

    cat = CatalystExtractionDTO(
        catalyst_found=False,
        primary_catalyst_summary="Clean SHORT breakdown; zero hazards.",
        earliest_post_timestamp_utc="",
        age_in_minutes=0,
        verifiable_source_urls=[],
        is_recycled_or_old_news=False,
        is_hazard_or_trap=False,
    )
    masked_2b = json.loads(build_step2b_masked_user_payload(anom, cat))
    g1 = masked_2b["gate1_metrics_price_masked"]
    assert g1["raw_clv_0_to_1"] == pytest.approx(0.0556, abs=0.01)
    assert g1["directional_close_strength_0_to_1"] == pytest.approx(0.9444, abs=0.01)
    assert "daily_vwap_price" not in g1

    expected_note = (
        "For SHORT signals, raw_clv_0_to_1 near 0.0 and directional_close_strength_0_to_1 near 1.0 "
        "CONFIRMS strong bearish close at bar low (aligned with SHORT, NOT a conflict)."
    )
    assert expected_note in STEP2A_SYSTEM_PROMPT
    assert expected_note in STEP2B_SYSTEM_PROMPT
    hl_q = build_gemini_decision_questions(VenueType.HYPERLIQUID)
    assert expected_note in hl_q["is_fresh_and_verifiable"]["instructions"]


@pytest.mark.asyncio
async def test_v20_extreme_breakout_30m_hard_lock_and_same_candle_dedup(
    tmp_path: Path,
) -> None:
    """
    Forensic Bug #2:
    Even an extreme HL breakout (RVOL >= 3.2 & |OI_1h| >= 5%) MUST obey:
    1. Hard 30-minute per-symbol lock (`EXTREME_BREAKOUT_MIN_COOLDOWN_MINUTES=30`), AND
    2. Same closed 15m candle lock (`trigger_candle_close_ts_ms`).
    After >= 30m on a NEW closed candle, extreme breakout may bypass the remaining 90m
    routine cooldown, whereas routine candidates stay blocked until 90m.
    """
    db_file = tmp_path / "v20_cooldown.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            SQLITE_DB_PATH=str(db_file),
            ANOMALY_COOLDOWN_MINUTES=90,
            EXTREME_BREAKOUT_MIN_COOLDOWN_MINUTES=30,
        )
        anom_repo = AnomalyRepository(client)
        verif_repo = AIVerificationRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        await ledger_repo.initialize_ledger(Decimal("100.00"))

        pm = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
            verification_repo=verif_repo,
        )

        t0 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=timezone.utc)
        candle_1_ms = int(t0.timestamp() * 1000)
        candle_2_ms = candle_1_ms + 35 * 60 * 1000

        def _make_extreme(aid: str, ts: datetime, candle_ms: int, rvol: float = 4.2, oi: float = 0.08) -> MarketAnomalyDTO:
            return MarketAnomalyDTO(
                anomaly_id=aid,
                timestamp_utc=ts,
                venue=VenueType.HYPERLIQUID,
                symbol_or_market_id="NEAR",
                asset_name_or_question="NEAR Hyperliquid Perpetuals",
                current_price=Decimal("5.50"),
                rvol_ratio=rvol,
                oi_delta_1h_pct=oi,
                bid_ask_spread=Decimal("0.001"),
                proposed_direction=SignalDirection.LONG,
                trigger_candle_close_ts_ms=candle_ms,
            )

        # Record an initial Gate 2 evaluation at t0 on candle_1_ms
        a0 = _make_extreme("near-0", t0, candle_1_ms)
        await anom_repo.save_anomaly(a0, passed_gate2=False)
        await verif_repo.record_evaluation_attempt(a0.anomaly_id, is_paid_call=True, evaluated_at_utc=t0)

        # 1. 10 minutes later (same candle or < 30m): extreme breakout MUST be blocked!
        a_10m = _make_extreme("near-10m", t0 + timedelta(minutes=10), candle_2_ms)
        res_10m = await pm.filter_anomalies_pre_gate2([a_10m], now_utc=t0 + timedelta(minutes=10))
        assert res_10m == []

        # 2. 35 minutes later, SAME candle_close_ts_ms: MUST still be blocked!
        a_same_bar = _make_extreme("near-same-bar", t0 + timedelta(minutes=35), candle_1_ms)
        res_same_bar = await pm.filter_anomalies_pre_gate2(
            [a_same_bar], now_utc=t0 + timedelta(minutes=35)
        )
        assert res_same_bar == []

        # 3. 35 minutes later, NEW candle, ROUTINE signal (RVOL=2.1, OI=3%): blocked by 90m routine cooldown!
        a_routine = _make_extreme(
            "near-routine-35m", t0 + timedelta(minutes=35), candle_2_ms, rvol=2.1, oi=0.03
        )
        res_routine = await pm.filter_anomalies_pre_gate2(
            [a_routine], now_utc=t0 + timedelta(minutes=35)
        )
        assert res_routine == []

        # 4. 35 minutes later, NEW candle, EXTREME signal (RVOL=4.2, OI=8%): ALLOWED to bypass 90m cooldown!
        a_ext_35m = _make_extreme("near-ext-35m", t0 + timedelta(minutes=35), candle_2_ms)
        res_ext_35m = await pm.filter_anomalies_pre_gate2(
            [a_ext_35m], now_utc=t0 + timedelta(minutes=35)
        )
        assert len(res_ext_35m) == 1
        assert res_ext_35m[0].anomaly_id == "near-ext-35m"
    finally:
        await client.close()


def test_v20_track_a_hl_no_news_freshness_veto() -> None:
    """
    Forensic Bug #3:
    Replays the exact Dec 2 live CSV failure (`XRP SHORT`, `catalyst_found=False`,
    `is_fresh_and_verifiable_prob=0.3569`, `trap_prob=0.0446`, `win_prob=0.607`, `score=72`):
    - Track A (HYPERLIQUID) MUST NOT veto on low news-freshness probability when `catalyst_found=False`.
    - Track B (POLYMARKET) MUST STILL strictly veto when news is missing or `is_fresh_and_verifiable_prob < 0.60`.
    """
    hl_anom = MarketAnomalyDTO(
        anomaly_id="xrp-short-csv-replay",
        timestamp_utc=datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id="XRP",
        asset_name_or_question="XRP Hyperliquid Perpetuals",
        current_price=Decimal("2.15"),
        rvol_ratio=2.8,
        oi_delta_1h_pct=0.045,
        bid_ask_spread=Decimal("0.001"),
        proposed_direction=SignalDirection.SHORT,
        clv_ratio=0.90,
        raw_clv_ratio=Decimal("0.10"),
    )
    clean_no_news = CatalystExtractionDTO(
        catalyst_found=False,
        primary_catalyst_summary="Pure Track A order-flow breakdown; zero exploits or traps.",
        earliest_post_timestamp_utc="",
        age_in_minutes=0,
        verifiable_source_urls=[],
        is_recycled_or_old_news=False,
        is_hazard_or_trap=False,
    )
    dec_low_news_fresh = GeminiDecisionOutputDTO(
        is_fresh_and_verifiable_prob=0.3569,
        is_bull_trap_or_manipulation_prob=0.0446,
        win_probability=0.607,
        thesis_quality_score=72.0,
    )
    verdict_hl = Gate2AIVerifier.score_gemini_decision(hl_anom, clean_no_news, dec_low_news_fresh)
    assert isinstance(verdict_hl, Gate2VerdictDTO)
    assert verdict_hl.red_team_veto is False
    assert verdict_hl.source_timestamps_verified is True
    assert verdict_hl.final_confidence_score == 70  # 72 - round(0.0446 * 35 = 2)
    assert verdict_hl.ev_r == pytest.approx(0.7510, abs=0.002)
    assert verdict_hl.conviction_tier == "TIER_3_HIGH"
    assert verdict_hl.risk_multiplier == Decimal("1.25")
    assert Gate2AIVerifier.passes_gate2(verdict_hl) is True

    # Track B (POLYMARKET): low news-freshness probability STILL hard-vetoes!
    pm_anom = MarketAnomalyDTO(
        anomaly_id="pm-track-b-stale",
        timestamp_utc=datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.POLYMARKET,
        symbol_or_market_id="mkt-fed-cut",
        asset_name_or_question="Will the Fed cut rates at the December meeting?",
        target_token_id="yes-fed",
        no_token_id="no-fed",
        current_price=Decimal("0.45"),
        rvol_ratio=2.5,
        hours_to_resolution=24.0,
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=SignalDirection.BUY_YES,
        strategy_type=StrategyType.POLY_EVENT_SNIPER,
    )
    pm_cat_cited = CatalystExtractionDTO(
        catalyst_found=True,
        primary_catalyst_summary="Fed governor speech",
        earliest_post_timestamp_utc="2026-12-02T11:30:00Z",
        age_in_minutes=30,
        verifiable_source_urls=["https://reuters.com/fed-speech"],
        is_recycled_or_old_news=False,
        is_hazard_or_trap=False,
    )
    verdict_pm = Gate2AIVerifier.score_gemini_decision(pm_anom, pm_cat_cited, dec_low_news_fresh)
    assert verdict_pm.red_team_veto is True
    assert verdict_pm.conviction_tier == "NONE"
    assert verdict_pm.risk_multiplier == Decimal("0.00")
    assert Gate2AIVerifier.passes_gate2(verdict_pm) is False


def test_v20_ev_conviction_tiers_and_gate3_dynamic_risk_sizing() -> None:
    """
    Forensic Bug #4:
    Verifies EV-driven conviction tiers (`NONE` 0.00x, `TIER_1_HALF` 0.50x, `TIER_2_FULL` 1.00x,
    `TIER_3_HIGH` 1.25x, hard veto at `trap_prob >= 0.40`) and Gate 3 dynamic risk sizing
    (`1.0%`, `2.0%`, `2.5%` of equity) while preserving 2.0x leverage & 35% margin caps.
    """
    anom = MarketAnomalyDTO(
        anomaly_id="hl-tiers-1",
        timestamp_utc=datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id="SOL",
        asset_name_or_question="SOL Hyperliquid Perpetuals",
        sz_decimals=2,
        current_price=Decimal("100.00"),
        rvol_ratio=2.6,
        oi_delta_1h_pct=0.04,
        atr_14=Decimal("1.40"),  # Delta SL = 2.4 * 1.40 = 3.36% (within [0.5%, 3.5%] SL bounds)
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=SignalDirection.LONG,
    )
    clean_cat = CatalystExtractionDTO(
        catalyst_found=False,
        primary_catalyst_summary="Clean breakout",
        earliest_post_timestamp_utc="",
        age_in_minutes=0,
        verifiable_source_urls=[],
        is_recycled_or_old_news=False,
        is_hazard_or_trap=False,
    )
    risk_engine = Gate3RiskEngine(max_margin_allocation_per_trade_pct=Decimal("0.40"))
    equity = Decimal("1000.00")

    # Tier 3 unlocked when calibrated (N>=20 & Brier<0.22 -> 1.875% = $18.75 risk)
    v3 = Gate2AIVerifier.score_gemini_decision(
        anom,
        clean_cat,
        GeminiDecisionOutputDTO(
            is_fresh_and_verifiable_prob=0.50,
            is_bull_trap_or_manipulation_prob=0.08,
            win_probability=0.61,
            thesis_quality_score=73.0,
        ),
    )
    assert v3.conviction_tier == "TIER_3_HIGH"
    assert v3.risk_multiplier == Decimal("1.25")
    ord3 = risk_engine.size_hyperliquid_order(
        anom, v3, equity, brier_sample_count=25, rolling_mean_brier_score=0.18
    )
    assert ord3 is not None
    assert ord3.risk_amount_usd == pytest.approx(Decimal("18.75"), abs=Decimal("0.50"))

    # Tier 2 (1.50% = $15.00 risk): win_prob=0.55 -> ev_r=+0.58, trap=0.18 (<0.25), score=64 (>=62)
    v2 = Gate2AIVerifier.score_gemini_decision(
        anom,
        clean_cat,
        GeminiDecisionOutputDTO(
            is_fresh_and_verifiable_prob=0.50,
            is_bull_trap_or_manipulation_prob=0.18,
            win_probability=0.55,
            thesis_quality_score=70.0,
        ),
    )
    assert v2.conviction_tier == "TIER_2_FULL"
    assert v2.risk_multiplier == Decimal("1.00")
    ord2 = risk_engine.size_hyperliquid_order(anom, v2, equity)
    assert ord2 is not None
    assert ord2.risk_amount_usd == pytest.approx(Decimal("15.00"), abs=Decimal("0.50"))

    # Tier 1 (1.00% = $10.00 risk): win_prob=0.49 -> ev_r=+0.40, trap=0.28 (<0.35), score=58 (>=55)
    v1 = Gate2AIVerifier.score_gemini_decision(
        anom,
        clean_cat,
        GeminiDecisionOutputDTO(
            is_fresh_and_verifiable_prob=0.50,
            is_bull_trap_or_manipulation_prob=0.28,
            win_probability=0.49,
            thesis_quality_score=68.0,
        ),
    )
    assert v1.conviction_tier == "TIER_1_HALF"
    assert v1.risk_multiplier == Decimal("0.50")
    ord1 = risk_engine.size_hyperliquid_order(anom, v1, equity)
    assert ord1 is not None
    assert ord1.risk_amount_usd == pytest.approx(Decimal("10.00"), abs=Decimal("0.50"))

    # Ordering sanity: Tier 3 > Tier 2 > Tier 1
    assert ord3.position_size_units > ord2.position_size_units > ord1.position_size_units

    # Hard Veto at trap_prob >= 0.40
    v_trap = Gate2AIVerifier.score_gemini_decision(
        anom,
        clean_cat,
        GeminiDecisionOutputDTO(
            is_fresh_and_verifiable_prob=0.90,
            is_bull_trap_or_manipulation_prob=0.41,
            win_probability=0.70,
            thesis_quality_score=90.0,
        ),
    )
    assert v_trap.red_team_veto is True
    assert v_trap.conviction_tier == "NONE"
    assert v_trap.risk_multiplier == Decimal("0.00")
    assert risk_engine.size_hyperliquid_order(anom, v_trap, equity) is None

    # Below Tier 1 (score < 55) -> Rejected (0.00x)
    v_low = Gate2AIVerifier.score_gemini_decision(
        anom,
        clean_cat,
        GeminiDecisionOutputDTO(
            is_fresh_and_verifiable_prob=0.80,
            is_bull_trap_or_manipulation_prob=0.10,
            win_probability=0.55,
            thesis_quality_score=55.0,  # 55 - 4 = 51 < 55
        ),
    )
    assert v_low.red_team_veto is False
    assert v_low.conviction_tier == "NONE"
    assert v_low.risk_multiplier == Decimal("0.00")
    assert Gate2AIVerifier.passes_gate2(v_low) is False


@pytest.mark.asyncio
async def test_v20_polymarket_vanity_filter_6pct_edge_and_structural_arb_zero_ai_bypass(
    tmp_path: Path,
) -> None:
    """
    Forensic Bug #5 + Part 2 #7:
    1. Polymarket vanity/pop-culture blocklist rejects tweet counts, Elon Musk, YouTube/TikTok,
       box office, Rotten Tomatoes, Oscars/Grammys/Emmys, MrBeast.
    2. Polymarket Event Sniper executes realistic 7-cent mispricings under `POLYMARKET_MIN_EDGE=0.06`.
    3. Mode 1 `POLY_STRUCTURAL_ARB` (`best_ask_yes + best_ask_no < 0.985`, depth >= $50)
       bypasses Gate 2 AI completely (0 LLM calls, 0 paid AI quota used, bypasses exhausted daily cap)
       and sizes safely within <= 5% equity per leg.
    """
    gate1 = Gate1QuantFilter()
    for noisy_q in (
        "Will Elon Musk post 500 tweets this week?",
        "How many tweets will Elon Musk post by Friday?",
        "Will MrBeast reach 400M YouTube subscribers by December?",
        "Will TikTok video hit 50M views in 48 hours?",
        "Will Wicked earn over $100M box office opening weekend?",
        "Will Rotten Tomatoes score exceed 85%?",
        "Who will win Best Picture at the Oscars?",
        "Will Taylor Swift win a Grammy or Emmy?",
    ):
        assert gate1.is_polymarket_noise(noisy_q) is True
        cand_noisy = PolymarketCandidateDTO(
            market_id="mkt-noise",
            question=noisy_q,
            yes_token_id="y1",
            no_token_id="n1",
            yes_price=Decimal("0.45"),
            no_price=Decimal("0.55"),
            midpoint_yes=Decimal("0.45"),
            spread_yes=Decimal("0.01"),
            volume_usd=Decimal("100000"),
            hours_to_resolution=24.0,
            best_ask_yes=Decimal("0.45"),
            best_ask_no=Decimal("0.50"),
            ask_depth_yes_usd=Decimal("200"),
            ask_depth_no_usd=Decimal("200"),
        )
        assert gate1.evaluate_polymarket_market(cand_noisy, pm_price_delta_1h=0.06, volume_1h_delta=Decimal("8000")) is None
        assert gate1.evaluate_polymarket_structural_arb(cand_noisy) is None

    # Legitimate macro market passes Event Sniper & sizes on 7-cent edge (0.07 >= 0.06)
    macro_cand = PolymarketCandidateDTO(
        market_id="mkt-cpi-dec",
        question="Will US November CPI come in below 2.7% YoY?",
        yes_token_id="yes-cpi",
        no_token_id="no-cpi",
        yes_price=Decimal("0.45"),
        no_price=Decimal("0.55"),
        midpoint_yes=Decimal("0.45"),
        spread_yes=Decimal("0.01"),
        volume_usd=Decimal("250000"),
        hours_to_resolution=24.0,
    )
    pm_anom = gate1.evaluate_polymarket_market(
        macro_cand, pm_price_delta_1h=0.035, volume_1h_delta=Decimal("6500")
    )
    assert pm_anom is not None
    assert pm_anom.strategy_type == StrategyType.POLY_EVENT_SNIPER

    risk_engine = Gate3RiskEngine(
        enable_polymarket=True,
        polymarket_min_edge=Decimal("0.06"),
        pm_min_rr_ratio=Decimal("0.10"),
    )
    pm_verif_7c = AIVerificationResultDTO(
        anomaly_id=pm_anom.anomaly_id,
        primary_catalyst_summary="BLS consensus shift",
        source_timestamps_verified=True,
        bull_thesis_score=74,
        red_team_flaws_detected=[],
        red_team_veto=False,
        red_team_penalty=4,
        estimated_win_probability=0.52,  # +0.07 edge over 0.45 market!
        final_confidence_score=70,
        ev_r=0.1556,
        conviction_tier="TIER_1_HALF",
        risk_multiplier=Decimal("0.50"),
    )
    pm_ord = risk_engine.size_polymarket_order(pm_anom, pm_verif_7c, Decimal("100.00"))
    assert pm_ord is not None
    assert pm_ord.direction == SignalDirection.BUY_YES
    assert pm_ord.position_size_usd <= Decimal("5.00")

    # Mode 1 POLY_STRUCTURAL_ARB: ask_yes + ask_no = 0.970 (< 0.985), depth = $120 (>= $50)
    arb_cand = PolymarketCandidateDTO(
        market_id="mkt-arb-sec",
        question="Will SEC approve spot SOL ETF before Friday?",
        yes_token_id="yes-sec",
        no_token_id="no-sec",
        yes_price=Decimal("0.48"),
        no_price=Decimal("0.49"),
        midpoint_yes=Decimal("0.48"),
        spread_yes=Decimal("0.01"),
        volume_usd=Decimal("180000"),
        hours_to_resolution=18.0,
        best_ask_yes=Decimal("0.48"),
        best_ask_no=Decimal("0.49"),
        ask_depth_yes_usd=Decimal("120"),
        ask_depth_no_usd=Decimal("150"),
    )
    arb_anom = gate1.evaluate_polymarket_structural_arb(arb_cand)
    assert arb_anom is not None
    assert arb_anom.strategy_type == StrategyType.POLY_STRUCTURAL_ARB

    # Insufficient depth (< $50) is rejected
    thin_arb = arb_cand.model_copy(update={"ask_depth_no_usd": Decimal("25")})
    assert gate1.evaluate_polymarket_structural_arb(thin_arb) is None

    # Verify Gate 2 bypasses LLM router completely (0 LLM calls, 0 paid calls) AND Layer 4 cap doesn't block arb!
    class _ExplodingRouter:
        deepseek_api_key = "sk-live"
        gemini_api_key = "gem-live"
        execution_mode = ExecutionMode.PAPER

        async def extract_catalyst_step2a(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("LLM router MUST NOT be called for POLY_STRUCTURAL_ARB!")

    db_file = tmp_path / "v20_arb.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        verif_repo = AIVerificationRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        await ledger_repo.initialize_ledger(Decimal("200.00"))

        verifier = Gate2AIVerifier(
            llm_router=_ExplodingRouter(),  # type: ignore[arg-type]
            anomaly_repo=anom_repo,
            verification_repo=verif_repo,
        )
        verdict_arb, passed_arb = await verifier.verify_anomaly(arb_anom)
        assert passed_arb is True
        assert verdict_arb.estimated_win_probability == pytest.approx(0.99)
        assert verdict_arb.red_team_veto is False
        assert verdict_arb.ai_latency_ms == 0

        # Paid AI calls count MUST remain 0
        paid_cnt = await verif_repo.count_rolling_24h_ai_calls(
            since_utc_iso=(arb_anom.timestamp_utc - timedelta(hours=24)).isoformat(),
            exclude_fallback_quant_only=True,
        )
        assert paid_cnt == 0

        # Gate 3 sizes safely within <= 5% equity per leg ($10 per leg on $200 equity)
        arb_order = risk_engine.size_polymarket_order(arb_anom, verdict_arb, Decimal("200.00"))
        assert arb_order is not None
        assert arb_order.strategy_type == StrategyType.POLY_STRUCTURAL_ARB
        assert arb_order.position_size_units * Decimal("0.48") <= Decimal("10.00")
        assert arb_order.position_size_units * Decimal("0.49") <= Decimal("10.00")

        # Even if daily AI cap (1/24h) is exhausted, POLY_STRUCTURAL_ARB passes Pre-Gate-2 shield!
        settings_cap = Settings(
            _env_file=None,  # type: ignore[call-arg]
            ENABLE_POLYMARKET=True,
            MAX_DAILY_AI_CALLS=1,
            DAILY_AI_BREAKOUT_RESERVE=0,
        )
        dummy_hl = MarketAnomalyDTO(
            anomaly_id="hl-burn-1",
            timestamp_utc=arb_anom.timestamp_utc - timedelta(minutes=5),
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="ETH",
            asset_name_or_question="ETH",
            current_price=Decimal("3000"),
            rvol_ratio=2.0,
            bid_ask_spread=Decimal("0.1"),
            proposed_direction=SignalDirection.LONG,
        )
        await anom_repo.save_anomaly(dummy_hl, passed_gate2=False)
        await verif_repo.record_evaluation_attempt(
            dummy_hl.anomaly_id,
            is_paid_call=True,
            evaluated_at_utc=arb_anom.timestamp_utc - timedelta(minutes=5),
        )
        pm_mgr = PortfolioManager(
            settings=settings_cap,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
            verification_repo=verif_repo,
        )
        fresh_arb = arb_anom.model_copy(
            update={"anomaly_id": "pm-arb-fresh-2", "symbol_or_market_id": "mkt-arb-fresh-2"}
        )
        allowed = await pm_mgr.filter_anomalies_pre_gate2(
            [fresh_arb], now_utc=arb_anom.timestamp_utc
        )
        assert len(allowed) == 1
        assert allowed[0].strategy_type == StrategyType.POLY_STRUCTURAL_ARB
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v20_multi_regime_hl_engines_and_18h_stagnation_time_stop(
    tmp_path: Path,
) -> None:
    """
    Part 2 #6 & #8:
    1. Engine A rejects weak floor-scraping setups (< 65 composite score) and approves
       squeeze-funding setups (>= 65).
    2. Engine B (`MEAN_REVERSION_SQUEEZE`) triggers on Vol >= $3M, RVOL >= 2.0x, |VWAP_z| >= 2.2,
       opposing wick CLV >= 0.68, and crowded funding / stalling OI; Gate 3 sets tighter
       VWAP/1.6R TP and +1.0R Trailing BE.
    3. 18-hour `TIME_STOP_STAGNANT` closes stagnant HL positions in [-0.30R, +0.40R] at >= 18h,
       while leaving < 18h positions and > +0.40R winners open.
    """
    gate1 = Gate1QuantFilter()

    # 1a. Weak floor-scraping LONG setup (RVOL=2.25, OI=1.85%, CLV=0.66, high z, positive funding) -> score < 76 -> None!
    weak_candles = _make_hl_candles(
        base_price=Decimal("100.0"),
        count=24,
        last_open=Decimal("100.8"),
        last_high=Decimal("102.5"),
        last_low=Decimal("100.5"),
        last_close=Decimal("101.82"),  # CLV = (101.82 - 100.5) / 2.0 = 0.66
        last_volume=Decimal("2250"),
        bar_range=Decimal("0.6"),
    )
    weak_asset = HyperliquidAssetContextDTO(
        coin="WEAK",
        asset_index=1,
        sz_decimals=2,
        max_leverage=20,
        day_ntl_vlm=Decimal("10000000"),
        funding_hourly=0.000045,  # Crowded positive funding (no squeeze bonus)
        open_interest=1_000_000.0,
        mark_px=Decimal("101.82"),
        mid_px=Decimal("101.82"),
        oracle_px=Decimal("101.80"),
        prev_day_px=Decimal("100.0"),
    )
    assert (
        gate1.evaluate_hyperliquid_asset(
            weak_asset,
            weak_candles,
            oi_delta_1h_pct=0.0185,
            btc_1h_return_pct=0.0,
            now_ms=weak_candles[-1].timestamp_close_ms,
        )
        is None
    )

    # 1b. Strong HTF-aligned LONG with negative squeeze funding (-0.004%/hr), RVOL=2.4x & solid CLV -> passes >= 76!
    squeeze_candles = _make_hl_candles(
        base_price=Decimal("100.0"),
        count=24,
        last_open=Decimal("100.1"),
        last_high=Decimal("101.2"),
        last_low=Decimal("100.0"),
        last_close=Decimal("101.0"),  # CLV = 0.833, near VWAP
        last_volume=Decimal("2400"),
        bar_range=Decimal("0.8"),
    )
    # Seed bar 0 below base_price so short-fixture EMA-50 > EMA-200 & rising
    squeeze_candles[0] = squeeze_candles[0].model_copy(
        update={"open": Decimal("98.5"), "close": Decimal("98.5"), "low": Decimal("98.0")}
    )
    squeeze_asset = weak_asset.model_copy(
        update={
            "coin": "SQZ",
            "funding_hourly": -0.00004,
            "mark_px": Decimal("101.0"),
            "mid_px": Decimal("101.0"),
            "oracle_px": Decimal("101.0"),
        }
    )
    sqz_anom = gate1.evaluate_hyperliquid_asset(
        squeeze_asset,
        squeeze_candles,
        oi_delta_1h_pct=0.035,
        btc_1h_return_pct=0.0,
        now_ms=squeeze_candles[-1].timestamp_close_ms,
    )
    assert sqz_anom is not None
    assert sqz_anom.strategy_type == StrategyType.MOMENTUM_BREAKOUT
    assert sqz_anom.quant_composite_score >= Decimal("76")

    # 2. Engine B (MEAN_REVERSION_SQUEEZE): blow-off above VWAP (z >= +2.0), closed-candle RSI-14 >= 76.0,
    #    RVOL >= 1.4x, upper wick rejection closing back toward VWAP (dir_clv_short >= 0.58), crowded longs & stalling OI!
    #    Start at UTC midnight so all 48 bars share one UTC session (38 base bars keep VWAP tight, 9-bar blow-off + wick).
    mr_start_ms = int(datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    mr_candles: List[CandleDTO] = []
    for i in range(47):
        open_ms = mr_start_ms + i * 900_000
        if i < 38:
            px = Decimal("100.0") + (Decimal("0.3") if i % 2 == 0 else Decimal("-0.3"))
            o_px, c_px = px, px
        else:
            step = Decimal(str(i - 37)) * Decimal("1.10")
            o_px = Decimal("100.0") + step - Decimal("0.80")
            c_px = Decimal("100.0") + step
        mr_candles.append(
            CandleDTO(
                timestamp_open_ms=open_ms,
                timestamp_close_ms=open_ms + 900_000,
                symbol="BLOWOFF",
                interval="15m",
                open=o_px,
                high=max(o_px, c_px) + Decimal("0.30"),
                low=min(o_px, c_px) - Decimal("0.30"),
                close=c_px,
                volume=Decimal("1000"),
                num_trades=100,
            )
        )
    # Final blow-off exhaustion upper-wick rejection candle (RVOL=2.0x, dir_clv_short = (115.0 - 110.5) / 5.0 = 0.90)
    mr_candles.append(
        CandleDTO(
            timestamp_open_ms=mr_start_ms + 47 * 900_000,
            timestamp_close_ms=mr_start_ms + 48 * 900_000,
            symbol="BLOWOFF",
            interval="15m",
            open=Decimal("110.0"),
            high=Decimal("115.0"),
            low=Decimal("110.0"),
            close=Decimal("110.5"),
            volume=Decimal("2000"),
            num_trades=250,
        )
    )
    mr_rsi = calculate_rsi_14(mr_candles)
    assert mr_rsi is not None and mr_rsi >= 76.0
    mr_asset = HyperliquidAssetContextDTO(
        coin="BLOWOFF",
        asset_index=4,
        sz_decimals=2,
        max_leverage=20,
        day_ntl_vlm=Decimal("15000000"),
        funding_hourly=0.00005,  # Crowded longs
        open_interest=2_000_000.0,
        mark_px=Decimal("110.5"),
        mid_px=Decimal("110.5"),
        oracle_px=Decimal("110.5"),
        prev_day_px=Decimal("100.0"),
    )
    mr_anom = gate1.evaluate_hyperliquid_asset(
        mr_asset,
        mr_candles,
        oi_delta_1h_pct=-0.005,  # Stalling/declining OI -> Engine A skips, Engine B fires!
        btc_1h_return_pct=0.0,
        now_ms=mr_candles[-1].timestamp_close_ms,
    )
    assert mr_anom is not None
    assert mr_anom.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
    assert mr_anom.proposed_direction == SignalDirection.SHORT
    assert mr_anom.vwap_zscore is not None and mr_anom.vwap_zscore >= 2.0
    assert mr_anom.daily_vwap_price is not None

    risk_engine = Gate3RiskEngine()
    mr_verif = AIVerificationResultDTO(
        anomaly_id=mr_anom.anomaly_id,
        primary_catalyst_summary="Blow-off exhaustion reversal",
        source_timestamps_verified=True,
        bull_thesis_score=76,
        red_team_flaws_detected=[],
        red_team_veto=False,
        red_team_penalty=4,
        estimated_win_probability=0.60,
        final_confidence_score=72,
        ev_r=0.49,
        conviction_tier="TIER_2_FULL",
        risk_multiplier=Decimal("1.00"),
    )
    mr_order = risk_engine.size_hyperliquid_order(mr_anom, mr_verif, Decimal("500.00"))
    assert mr_order is not None
    assert mr_order.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
    assert mr_order.trailing_be_multiplier == Decimal("1.25")
    # TP must be capped at the closer of 1.6R or daily_vwap_price
    delta_sl = abs(mr_order.entry_price_limit - mr_order.stop_loss_price)
    tp_16r = mr_order.entry_price_limit - Decimal("1.6") * delta_sl
    expected_tp_floor = max(tp_16r, mr_anom.daily_vwap_price)
    assert mr_order.take_profit_price >= expected_tp_floor - Decimal("0.05")

    # 3. 18-hour Stagnation Time-Stop (`TIME_STOP_STAGNANT`)
    db_file = tmp_path / "v20_timestop.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            SQLITE_DB_PATH=str(db_file),
            HL_MAX_HOLD_HOURS_STAGNANT=18,
        )
        anom_repo = AnomalyRepository(client)
        trade_repo = TradeRepository(client)
        ledger_repo = AccountLedgerRepository(client)
        await ledger_repo.initialize_ledger(Decimal("500.00"))
        await anom_repo.save_anomaly(mr_anom, passed_gate2=True)

        pm = PortfolioManager(
            settings=settings,
            trade_repo=trade_repo,
            ledger_repo=ledger_repo,
            anomaly_repo=anom_repo,
        )
        open_ts = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        trade = await pm.execute_approved_order(mr_order, mr_verif, now_utc=open_ts)

        # At 17h (stagnant at entry): MUST remain OPEN
        res_17h = await pm.reconcile_open_positions(
            live_prices={"BLOWOFF": trade.entry_price},
            now_utc=open_ts + timedelta(hours=17),
        )
        assert res_17h == []
        still_open = await trade_repo.get_trade(trade.order_id)
        assert still_open is not None and still_open.status == OrderStatus.OPEN

        # At 19h with strong profit (+0.60R > +0.40R): MUST remain OPEN (let winner run!)
        profit_px = trade.entry_price - (Decimal("0.60") * delta_sl)
        res_win = await pm.reconcile_open_positions(
            live_prices={"BLOWOFF": profit_px},
            now_utc=open_ts + timedelta(hours=19),
        )
        assert res_win == []

        # At 19h with stagnant price (+0.10R inside [-0.30R, +0.40R]): MUST close with TIME_STOP_STAGNANT!
        stag_px = trade.entry_price - (Decimal("0.10") * delta_sl)
        res_stag = await pm.reconcile_open_positions(
            live_prices={"BLOWOFF": stag_px},
            now_utc=open_ts + timedelta(hours=19),
        )
        assert len(res_stag) == 1
        assert res_stag[0].status == OrderStatus.CLOSED_MANUAL
        assert res_stag[0].close_reason == "TIME_STOP_STAGNANT"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_v20_legacy_v114_sqlite_migration_and_csv_export(tmp_path: Path) -> None:
    """
    Part 2 #10:
    Creates a genuine v1.1.4 SQLite database lacking all v2.0 columns
    (`raw_clv_ratio`, `strategy_type`, `quant_composite_score`, `trigger_candle_close_ts_ms`,
    `ev_r`, `conviction_tier`, `risk_multiplier`), runs `SQLiteClient.initialize()`, and
    verifies zero OperationalError plus full v2.0 read/write & CSV audit export.
    """
    db_file = tmp_path / "legacy_v114.db"
    async with aiosqlite.connect(str(db_file)) as raw_conn:
        await raw_conn.executescript(
            """
            CREATE TABLE anomalies (
                anomaly_id TEXT PRIMARY KEY,
                timestamp_utc TEXT NOT NULL,
                venue TEXT NOT NULL,
                symbol_or_market_id TEXT NOT NULL,
                asset_name_or_question TEXT NOT NULL,
                target_token_id TEXT,
                proposed_direction TEXT NOT NULL,
                current_price TEXT NOT NULL,
                rvol_ratio REAL NOT NULL,
                oi_delta_1h_pct REAL,
                funding_rate_hourly REAL,
                passed_gate2 INTEGER DEFAULT 0
            );
            CREATE TABLE ai_verifications (
                anomaly_id TEXT PRIMARY KEY,
                primary_catalyst_summary TEXT NOT NULL,
                source_timestamps_verified INTEGER NOT NULL,
                bull_thesis_score INTEGER NOT NULL,
                red_team_veto INTEGER NOT NULL,
                red_team_penalty INTEGER NOT NULL,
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
            INSERT INTO anomalies (
                anomaly_id, timestamp_utc, venue, symbol_or_market_id,
                asset_name_or_question, proposed_direction, current_price, rvol_ratio, passed_gate2
            ) VALUES (
                'legacy-anom-1', '2026-12-01T10:00:00+00:00', 'HYPERLIQUID', 'SOL',
                'SOL Hyperliquid Perpetuals', 'LONG', '180.0', 2.4, 1
            );
            INSERT INTO ai_verifications (
                anomaly_id, primary_catalyst_summary, source_timestamps_verified,
                bull_thesis_score, red_team_veto, red_team_penalty,
                estimated_win_probability, final_confidence_score, raw_json_response
            ) VALUES (
                'legacy-anom-1', 'Legacy v1.1.4 row', 1, 80, 0, 5, 0.62, 75, '{}'
            );
            """
        )
        await raw_conn.commit()

    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        anom_repo = AnomalyRepository(client)
        verif_repo = AIVerificationRepository(client)

        # Legacy row deserializes cleanly with v2.0 defaults
        leg_anom = await anom_repo.get_anomaly("legacy-anom-1")
        assert leg_anom is not None
        assert leg_anom.strategy_type == StrategyType.MOMENTUM_BREAKOUT
        leg_verif = await verif_repo.get_verification("legacy-anom-1")
        assert leg_verif is not None
        assert leg_verif.conviction_tier == "TIER_2_FULL"

        # Insert new v2.0 row and verify round-trip + CSV export
        v2_anom = MarketAnomalyDTO(
            anomaly_id="v2-anom-1",
            timestamp_utc=datetime(2026, 12, 2, 14, 0, 0, tzinfo=timezone.utc),
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id="NEAR",
            asset_name_or_question="NEAR Hyperliquid Perpetuals",
            current_price=Decimal("5.20"),
            rvol_ratio=2.9,
            oi_delta_1h_pct=0.05,
            bid_ask_spread=Decimal("0.001"),
            proposed_direction=SignalDirection.SHORT,
            clv_ratio=0.92,
            raw_clv_ratio=Decimal("0.08"),
            strategy_type=StrategyType.MEAN_REVERSION_SQUEEZE,
            quant_composite_score=Decimal("81.50"),
            trigger_candle_close_ts_ms=1_765_000_900_000,
            daily_vwap_price=Decimal("4.95"),
        )
        await anom_repo.save_anomaly(v2_anom, passed_gate2=True)
        v2_verif = AIVerificationResultDTO(
            anomaly_id="v2-anom-1",
            primary_catalyst_summary="Mean-reversion squeeze verified",
            source_timestamps_verified=True,
            bull_thesis_score=74,
            red_team_flaws_detected=[],
            red_team_veto=False,
            red_team_penalty=4,
            estimated_win_probability=0.62,
            final_confidence_score=70,
            ev_r=0.542,
            conviction_tier="TIER_2_FULL",
            risk_multiplier=Decimal("1.00"),
        )
        await verif_repo.save_verification(
            v2_verif,
            raw_json_response=json.dumps({"step2b_provider": "gemini-decision-1"}),
            is_paid_call=True,
            evaluated_at_utc=v2_anom.timestamp_utc,
        )

        loaded_v2 = await anom_repo.get_anomaly("v2-anom-1")
        assert loaded_v2 is not None
        assert loaded_v2.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
        assert loaded_v2.raw_clv_ratio == Decimal("0.08")
        assert loaded_v2.quant_composite_score == Decimal("81.5")

        loaded_v2_verif = await verif_repo.get_verification("v2-anom-1")
        assert loaded_v2_verif is not None
        assert loaded_v2_verif.ev_r == pytest.approx(0.542)
        assert loaded_v2_verif.conviction_tier == "TIER_2_FULL"
        assert loaded_v2_verif.risk_multiplier == Decimal("1.00")

        csv_out = tmp_path / "v2_audit.csv"
        out_path, row_cnt = await export_audit_report_csv(
            db_path=str(db_file), output_csv_path=str(csv_out)
        )
        assert row_cnt == 2
        with out_path.open("r", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        by_id = {r["anomaly_id"]: r for r in rows}
        assert by_id["v2-anom-1"]["strategy_type"] == "MEAN_REVERSION_SQUEEZE"
        assert by_id["v2-anom-1"]["raw_clv_ratio"] == "0.08"
        assert by_id["v2-anom-1"]["conviction_tier"] == "TIER_2_FULL"
        assert by_id["v2-anom-1"]["risk_multiplier"] == "1.00"
    finally:
        await client.close()


def test_v20_htf_ema_trend_alignment_and_rsi14_mean_reversion() -> None:
    """
    Calibrated BOLT v2.0 Quant Verification:
    1. `calculate_ema_series()` computes SMA-seeded EMA-50 and EMA-200 over 220+ bars.
    2. Engine A (`MOMENTUM_BREAKOUT`) rejects counter-trend LONG breakouts when `ema50 < ema200`
       even with strong RVOL/OI/CLV, and approves HTF-aligned LONG (`close > ema50 > ema200`
       and rising 4-bar `ema50` slope).
    3. `calculate_rsi_14()` computes exact Wilder's RSI-14 and Engine B (`MEAN_REVERSION_SQUEEZE`)
       triggers on LONG oversold exhaustion (`vwap_z <= -2.0`, `rsi_14 <= 24.0`, `RVOL >= 1.4`,
       `reversal CLV >= 0.58`) while rejecting neutral-RSI dips.
    """
    gate1 = Gate1QuantFilter()
    start_ms = 1_765_000_000_000

    # 1. Counter-trend bullish breakout in a 220-bar HTF downtrend (150 -> 100):
    #    EMA-50 < EMA-200 and falling -> Engine A MUST reject despite RVOL=3.2x, OI=+7%, CLV=0.90!
    bear_htf: List[CandleDTO] = []
    for i in range(219):
        px = Decimal("150.0") - Decimal(str(i)) * Decimal("0.22")
        bear_htf.append(
            CandleDTO(
                timestamp_open_ms=start_ms + i * 900_000,
                timestamp_close_ms=start_ms + (i + 1) * 900_000,
                symbol="SOL",
                interval="15m",
                open=px,
                high=px + Decimal("0.40"),
                low=px - Decimal("0.40"),
                close=px,
                volume=Decimal("1000"),
                num_trades=100,
            )
        )
    last_base = bear_htf[-1].close  # ~102.04
    bear_htf.append(
        CandleDTO(
            timestamp_open_ms=start_ms + 219 * 900_000,
            timestamp_close_ms=start_ms + 220 * 900_000,
            symbol="SOL",
            interval="15m",
            open=last_base,
            high=last_base + Decimal("2.20"),
            low=last_base - Decimal("0.10"),
            close=last_base + Decimal("2.00"),
            volume=Decimal("3200"),
            num_trades=300,
        )
    )
    ema50_bear = calculate_ema_series([c.close for c in bear_htf], 50)
    ema200_bear = calculate_ema_series([c.close for c in bear_htf], 200)
    assert ema50_bear[-1] < ema200_bear[-1]
    assert ema50_bear[-1] < ema50_bear[-5]

    counter_asset = HyperliquidAssetContextDTO(
        coin="SOL",
        asset_index=2,
        sz_decimals=2,
        max_leverage=20,
        day_ntl_vlm=Decimal("40000000"),
        funding_hourly=-0.00002,
        open_interest=5_000_000.0,
        mark_px=bear_htf[-1].close,
        mid_px=bear_htf[-1].close,
        oracle_px=bear_htf[-1].close,
        prev_day_px=bear_htf[-96].close,
    )
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=counter_asset,
            candles_15m=bear_htf,
            oi_delta_1h_pct=0.07,
            btc_1h_return_pct=0.01,
            now_ms=bear_htf[-1].timestamp_close_ms,
        )
        is None
    )

    # 2. HTF-aligned uptrend (70 -> 107 over 220 bars, healthy consolidation before breakout so |vwap_z| <= 1.5):
    #    close > EMA-50 > EMA-200 & rising EMA-50 -> PASSES!
    bull_htf: List[CandleDTO] = []
    for i in range(219):
        if i < 170:
            px = Decimal("70.0") + Decimal(str(i)) * Decimal("0.20")
        else:
            px = (
                Decimal("104.0")
                + Decimal(str(i - 170)) * Decimal("0.04")
                + (Decimal("1.60") if i % 2 == 0 else Decimal("-1.60"))
            )
        bull_htf.append(
            CandleDTO(
                timestamp_open_ms=start_ms + i * 900_000,
                timestamp_close_ms=start_ms + (i + 1) * 900_000,
                symbol="SOL",
                interval="15m",
                open=px,
                high=px + Decimal("0.40"),
                low=px - Decimal("0.40"),
                close=px,
                volume=Decimal("1000"),
                num_trades=100,
            )
        )
    bull_htf.append(
        CandleDTO(
            timestamp_open_ms=start_ms + 219 * 900_000,
            timestamp_close_ms=start_ms + 220 * 900_000,
            symbol="SOL",
            interval="15m",
            open=Decimal("105.80"),
            high=Decimal("107.30"),
            low=Decimal("105.70"),
            close=Decimal("107.20"),
            volume=Decimal("3200"),
            num_trades=300,
        )
    )
    ema50_bull = calculate_ema_series([c.close for c in bull_htf], 50)
    ema200_bull = calculate_ema_series([c.close for c in bull_htf], 200)
    assert float(bull_htf[-1].close) > ema50_bull[-1] > ema200_bull[-1]
    assert ema50_bull[-1] > ema50_bull[-5]

    bull_asset = counter_asset.model_copy(
        update={
            "mark_px": bull_htf[-1].close,
            "mid_px": bull_htf[-1].close,
            "oracle_px": bull_htf[-1].close,
            "prev_day_px": bull_htf[-96].close,
        }
    )
    bull_anom = gate1.evaluate_hyperliquid_asset(
        asset=bull_asset,
        candles_15m=bull_htf,
        oi_delta_1h_pct=0.07,
        btc_1h_return_pct=0.01,
        now_ms=bull_htf[-1].timestamp_close_ms,
    )
    assert bull_anom is not None
    assert bull_anom.strategy_type == StrategyType.MOMENTUM_BREAKOUT
    assert bull_anom.proposed_direction == SignalDirection.LONG
    assert bull_anom.quant_composite_score >= Decimal("76")

    # 3. Wilder's RSI-14 edge cases + Engine B LONG oversold exhaustion (`vwap_z <= -2.0`, `RSI <= 24.0`)
    os_start_ms = int(datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    oversold_candles: List[CandleDTO] = []
    for i in range(47):
        open_ms = os_start_ms + i * 900_000
        if i < 38:
            px = Decimal("100.0") + (Decimal("0.3") if i % 2 == 0 else Decimal("-0.3"))
            o_px, c_px = px, px
        else:
            step = Decimal(str(i - 37)) * Decimal("1.10")
            o_px = Decimal("100.0") - step + Decimal("0.80")
            c_px = Decimal("100.0") - step
        oversold_candles.append(
            CandleDTO(
                timestamp_open_ms=open_ms,
                timestamp_close_ms=open_ms + 900_000,
                symbol="ETH",
                interval="15m",
                open=o_px,
                high=max(o_px, c_px) + Decimal("0.30"),
                low=min(o_px, c_px) - Decimal("0.30"),
                close=c_px,
                volume=Decimal("1000"),
                num_trades=100,
            )
        )
    # Capitulation hammer closing near bar high (RVOL=1.6x >= 1.4, LONG reversal CLV = (89.5 - 85.0) / 5.0 = 0.90)
    oversold_candles.append(
        CandleDTO(
            timestamp_open_ms=os_start_ms + 47 * 900_000,
            timestamp_close_ms=os_start_ms + 48 * 900_000,
            symbol="ETH",
            interval="15m",
            open=Decimal("90.0"),
            high=Decimal("90.0"),
            low=Decimal("85.0"),
            close=Decimal("89.5"),
            volume=Decimal("1600"),
            num_trades=200,
        )
    )
    rsi_os = calculate_rsi_14(oversold_candles)
    assert rsi_os is not None and rsi_os <= 24.0

    os_asset = HyperliquidAssetContextDTO(
        coin="ETH",
        asset_index=1,
        sz_decimals=4,
        max_leverage=25,
        day_ntl_vlm=Decimal("50000000"),
        funding_hourly=-0.00004,  # Crowded shorts against LONG reversal
        open_interest=5_000_000.0,
        mark_px=Decimal("89.5"),
        mid_px=Decimal("89.5"),
        oracle_px=Decimal("89.5"),
        prev_day_px=Decimal("100.0"),
    )
    os_anom = gate1.evaluate_hyperliquid_asset(
        asset=os_asset,
        candles_15m=oversold_candles,
        oi_delta_1h_pct=-0.006,
        btc_1h_return_pct=0.0,
        now_ms=oversold_candles[-1].timestamp_close_ms,
    )
    assert os_anom is not None
    assert os_anom.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
    assert os_anom.proposed_direction == SignalDirection.LONG
    assert os_anom.vwap_zscore is not None and os_anom.vwap_zscore <= -2.0
