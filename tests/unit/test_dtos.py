import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import pytest
from pydantic import SecretStr, ValidationError

from src.config.settings import SecretRedactingFilter, Settings, redact_secrets
from src.domain.dtos import (
    AIVerificationResultDTO,
    ApprovedOrderDTO,
    BrierTrackingDTO,
    MarketAnomalyDTO,
    OISnapshotDTO,
    RiskStateDTO,
    TradeRecordDTO,
)
from src.domain.enums import ExecutionMode, OrderStatus, SignalDirection, VenueType
from src.infrastructure.db.repositories import (
    AIVerificationRepository,
    AccountLedgerRepository,
    AnomalyRepository,
    BrierRepository,
    OISnapshotRepository,
    RiskStateRepository,
    TradeRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient


def test_dtos_immutability_and_validation() -> None:
    now = datetime.now(timezone.utc)
    anomaly = MarketAnomalyDTO(
        anomaly_id="anom-hl-001",
        timestamp_utc=now,
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id="HYPE",
        asset_name_or_question="HYPE",
        sz_decimals=2,
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=Decimal("25.50"),
        rvol_ratio=3.2,
        oi_delta_1h_pct=0.08,
        funding_rate_hourly=0.00002,
        vwap_distance_pct=0.03,
        btc_1h_return_pct=0.005,
        atr_14=Decimal("0.85"),
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=SignalDirection.LONG,
    )
    assert anomaly.venue == VenueType.HYPERLIQUID
    assert anomaly.proposed_direction == SignalDirection.LONG
    assert anomaly.sz_decimals == 2

    with pytest.raises(ValidationError):
        anomaly.current_price = Decimal("30.00")  # type: ignore[misc]

    verification = AIVerificationResultDTO(
        anomaly_id="anom-hl-001",
        primary_catalyst_summary="Mainnet upgrade announced 30 minutes ago",
        source_timestamps_verified=True,
        bull_thesis_score=88,
        red_team_flaws_detected=["Minor short-term funding uptick"],
        red_team_veto=False,
        red_team_penalty=6,
        estimated_win_probability=0.72,
        final_confidence_score=82,
    )
    assert verification.final_confidence_score == 82

    with pytest.raises(ValidationError):
        AIVerificationResultDTO(
            anomaly_id="anom-hl-001",
            primary_catalyst_summary="Invalid score",
            source_timestamps_verified=True,
            bull_thesis_score=120,
            red_team_flaws_detected=[],
            red_team_veto=False,
            red_team_penalty=0,
            estimated_win_probability=0.5,
            final_confidence_score=100,
        )

    order = ApprovedOrderDTO(
        order_id="ord-001",
        anomaly_id="anom-hl-001",
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id="HYPE",
        direction=SignalDirection.LONG,
        entry_price_limit=Decimal("25.50"),
        stop_loss_price=Decimal("23.97"),
        take_profit_price=Decimal("30.09"),
        position_size_usd=Decimal("3333.33"),
        position_size_units=Decimal("130.72"),
        risk_amount_usd=Decimal("200.00"),
        expected_value_ratio=2.16,
    )
    assert order.position_size_usd == Decimal("3333.33")


def test_settings_defaults_isolated_from_dotenv_and_secret_masking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for env_key in (
        "EXECUTION_MODE",
        "PAPER_INITIAL_EQUITY_USD",
        "SQLITE_DB_PATH",
        "DB_PATH",
        "REPORTS_DIR",
        "ANOMALY_COOLDOWN_MINUTES",
        "MAX_GATE2_CALLS_PER_SCAN",
        "MAX_HOURLY_AI_CALLS",
        "MAX_DAILY_AI_CALLS",
        "MAX_CONCURRENT_OPEN_POSITIONS",
        "MAX_MARGIN_ALLOCATION_PER_TRADE_PCT",
        "MAX_GATE2_CALLS_PER_SCAN",
        "MAX_HOURLY_AI_CALLS",
        "MAX_DAILY_AI_CALLS",
        "DAILY_AI_BREAKOUT_RESERVE",
        "HL_MIN_RVOL",
        "HL_MIN_OI_DELTA_1H",
        "HL_SL_ATR_MULTIPLIER",
        "TRAILING_BE_MULTIPLIER",
        "TRAILING_BE_MULTIPLIER_MEAN_REV",
        "RUNNER_MAX_TP_R",
        "RATCHET_S1_TRIGGER_R",
        "RATCHET_S1_LOCK_R",
        "RATCHET_S2_TRIGGER_R",
        "RATCHET_S2_LOCK_R",
        "RATCHET_S3_TRIGGER_R",
        "RATCHET_S3_FLOOR_R",
        "RATCHET_S3_TRAIL_OFFSET_R",
        "MR_RATCHET_S1_TRIGGER_R",
        "MR_RATCHET_S1_LOCK_R",
        "MR_RATCHET_S2_TRIGGER_R",
        "MR_RATCHET_S2_LOCK_R",
        "PM_MAX_ENTRY_PRICE",
        "PM_MIN_RR_RATIO",
        "PM_MAX_CHASE_DRIFT",
        "PM_STALE_COOLDOWN_MINUTES",
        "PM_RATCHET_S1_PCT",
        "PM_RATCHET_S2_PCT",
        "ENABLE_POLYMARKET",
        "TIER1_RISK_PCT",
        "TIER2_RISK_PCT",
        "TIER3_LOCKED_RISK_PCT",
        "TIER3_UNLOCKED_RISK_PCT",
        "TIER3_MIN_TRADES_UNLOCK",
        "TIER3_BRIER_UNLOCK_THRESHOLD",
        "MAX_PORTFOLIO_OPEN_RISK_PCT",
        "HL_MAX_BREAKOUT_VWAP_ZSCORE",
        "HL_MIN_SL_DISTANCE_PCT",
        "HL_MAX_SL_DISTANCE_PCT",
        "SYMBOL_SL_COOLDOWN_HOURS",
        "COUNTER_TREND_RISK_SCALE",
        "PAPER_SL_TRIGGER_SLIPPAGE_BPS",
        "POSITION_MONITOR_INTERVAL_SECONDS",
        "CIRCUIT_BREAKER_HOURS",
        "MAX_CHASE_DRIFT_R",
        "MAX_CHASE_DRIFT_PCT",
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_MODEL",
        "DEEPSEEK_MAX_SEARCH_CALLS",
        "XAI_JUDGE_EFFORT",
        "XAI_API_KEY",
        "GEMINI_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_ALLOWED_USER_ID",
        "HYPERLIQUID_PRIVATE_KEY",
        "POLYMARKET_PRIVATE_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.execution_mode == ExecutionMode.PAPER
    assert settings.deepseek_base_url == "https://api.deepseek.com"
    assert settings.deepseek_model == "deepseek-flash"
    assert settings.deepseek_max_search_calls == 2
    assert isinstance(settings.deepseek_api_key, SecretStr)
    assert settings.xai_model == "grok-4.7"
    assert settings.xai_judge_effort == "medium"
    assert settings.anomaly_cooldown_minutes == 90
    assert settings.max_concurrent_open_positions == 5
    assert settings.max_margin_allocation_per_trade_pct == Decimal("0.25")
    assert settings.max_gate2_calls_per_scan == 3
    assert settings.max_hourly_ai_calls == 4
    assert settings.max_daily_ai_calls == 40
    assert settings.daily_ai_breakout_reserve == 6
    assert settings.enable_polymarket is False
    assert settings.effective_hyperliquid_allocation_pct == pytest.approx(1.0)
    assert settings.effective_polymarket_allocation_pct == pytest.approx(0.0)
    assert settings.runner_max_tp_r == Decimal("4.0")
    assert settings.ratchet_s1_trigger_r == Decimal("1.00")
    assert settings.ratchet_s1_lock_r == Decimal("0.15")
    assert settings.ratchet_s2_trigger_r == Decimal("1.45")
    assert settings.ratchet_s2_lock_r == Decimal("0.70")
    assert settings.ratchet_s3_trigger_r == Decimal("1.85")
    assert settings.ratchet_s3_floor_r == Decimal("1.35")
    assert settings.ratchet_s3_trail_offset_r == Decimal("0.50")
    assert settings.mr_ratchet_s1_trigger_r == Decimal("0.85")
    assert settings.mr_ratchet_s1_lock_r == Decimal("0.15")
    assert settings.mr_ratchet_s2_trigger_r == Decimal("1.25")
    assert settings.mr_ratchet_s2_lock_r == Decimal("0.65")
    assert settings.pm_max_entry_price == Decimal("0.58")
    assert settings.pm_min_rr_ratio == Decimal("0.45")
    assert settings.pm_stale_cooldown_minutes == 240
    assert settings.pm_ratchet_s1_pct == Decimal("0.35")
    assert settings.pm_ratchet_s2_pct == Decimal("0.60")
    assert settings.tier1_risk_pct == Decimal("0.010")
    assert settings.tier2_risk_pct == Decimal("0.015")
    assert settings.tier3_locked_risk_pct == Decimal("0.015")
    assert settings.tier3_unlocked_risk_pct == Decimal("0.01875")
    assert settings.tier3_min_trades_unlock == 20
    assert settings.tier3_brier_unlock_threshold == pytest.approx(0.22)
    assert settings.max_portfolio_open_risk_pct == Decimal("0.060")
    assert settings.hl_max_breakout_vwap_zscore == pytest.approx(1.5)
    assert settings.hl_min_sl_distance_pct == Decimal("0.005")
    assert settings.hl_max_sl_distance_pct == Decimal("0.035")
    assert settings.symbol_sl_cooldown_hours == 4
    assert settings.counter_trend_risk_scale == Decimal("0.50")
    assert settings.paper_sl_trigger_slippage_bps == Decimal("8.0")
    assert settings.position_monitor_interval_seconds == 15
    assert settings.circuit_breaker_hours == 8
    assert settings.pm_max_chase_drift == Decimal("0.05")
    assert settings.max_chase_drift_r == Decimal("0.75")
    assert settings.max_chase_drift_pct == Decimal("0.015")
    assert settings.gemini_decision_model == "gemini-decision-1"
    assert settings.paper_initial_equity_usd == Decimal("100.00")
    assert settings.sqlite_db_path == "data/bolt.db"
    assert settings.db_path == "data/bolt.db"
    assert settings.reports_dir == "reports"
    assert settings.hl_taker_fee_bps == Decimal("3.5")
    assert settings.hl_min_order_usd == Decimal("10.00")
    assert settings.hl_min_rvol == Decimal("2.2")
    assert settings.hl_min_oi_delta_1h == Decimal("0.018")
    assert settings.hl_sl_atr_multiplier == Decimal("2.4")
    assert settings.extreme_breakout_min_cooldown_minutes == 30
    assert settings.tp_sl_ratio == Decimal("2.0")
    assert settings.tp_sl_ratio_mean_rev == Decimal("1.6")
    assert settings.trailing_be_multiplier == Decimal("1.80")
    assert settings.trailing_be_multiplier_mean_rev == Decimal("1.25")
    assert settings.hl_max_hold_hours_stagnant == 18
    assert settings.polymarket_min_shares == Decimal("5.0")
    assert settings.polymarket_min_edge == Decimal("0.06")
    assert settings.hyperliquid_allocation_pct == pytest.approx(0.70)
    assert settings.polymarket_allocation_pct == pytest.approx(0.30)
    assert isinstance(settings.hyperliquid_private_key, SecretStr)
    assert isinstance(settings.xai_api_key, SecretStr)
    assert isinstance(settings.telegram_bot_token, SecretStr)

    # Secrets must NEVER leak in repr(settings) or redacted logs
    fake_pk = "0x" + "ab" * 32
    fake_tg = "123456789:AAFakeSecretTokenValueXYZ"
    secret_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        HYPERLIQUID_PRIVATE_KEY=fake_pk,
        TELEGRAM_BOT_TOKEN=fake_tg,
        XAI_API_KEY="xai-live-secret-token-9999",
    )
    rendered = repr(secret_settings)
    assert fake_pk not in rendered
    assert fake_tg not in rendered
    assert "xai-live-secret-token-9999" not in rendered

    scrubbed = redact_secrets(
        f"POST https://api.telegram.org/bot{fake_tg}/sendMessage failed key={fake_pk}",
        extra_secrets=secret_settings.iter_secret_values(),
    )
    assert fake_tg not in scrubbed
    assert fake_pk not in scrubbed
    assert "bot<REDACTED>" in scrubbed

    log_filter = SecretRedactingFilter(extra_secrets=secret_settings.iter_secret_values())
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Error calling https://api.telegram.org/bot%s/sendMessage",
        args=(fake_tg,),
        exc_info=None,
    )
    assert log_filter.filter(rec) is True
    assert fake_tg not in rec.getMessage()


def test_settings_live_startup_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wave 2 + v1.1.2: Settings startup validator rejects SEMI_AUTO/FULL_AUTO or group chats with missing/zero credentials."""
    for env_key in (
        "EXECUTION_MODE",
        "DEEPSEEK_API_KEY",
        "XAI_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_ALLOWED_USER_ID",
        "HYPERLIQUID_PRIVATE_KEY",
        "HYPERLIQUID_WALLET_ADDRESS",
        "POLYMARKET_PRIVATE_KEY",
        "POLYMARKET_FUNDER_ADDRESS",
        "POLYMARKET_SIGNATURE_TYPE",
    ):
        monkeypatch.delenv(env_key, raising=False)

    base_valid = {
        "EXECUTION_MODE": ExecutionMode.FULL_AUTO,
        "DEEPSEEK_API_KEY": "sk-deepseek-live-key",
        "TELEGRAM_BOT_TOKEN": "123456:AAGLiveToken",
        "TELEGRAM_CHAT_ID": "555001",
        "TELEGRAM_ALLOWED_USER_ID": "777001",
        "HYPERLIQUID_PRIVATE_KEY": "0x" + "11" * 32,
        "HYPERLIQUID_WALLET_ADDRESS": "0x1111111111111111111111111111111111111111",
    }
    valid_live = Settings(_env_file=None, **base_valid)  # type: ignore[arg-type]
    assert valid_live.polymarket_signature_type == 1
    assert not hasattr(valid_live, "initial_account_equity_usd")

    # Legacy XAI_API_KEY without DEEPSEEK_API_KEY is also accepted
    valid_legacy_xai = Settings(
        _env_file=None,  # type: ignore[arg-type]
        **{**base_valid, "DEEPSEEK_API_KEY": "", "XAI_API_KEY": "xai-live-key"},
    )
    assert valid_legacy_xai.get_xai_api_key() == "xai-live-key"

    # Missing/MOCK search keys rejected
    with pytest.raises(ValidationError, match="DEEPSEEK_API_KEY"):
        Settings(_env_file=None, **{**base_valid, "DEEPSEEK_API_KEY": "MOCK", "XAI_API_KEY": ""})  # type: ignore[arg-type]

    # Missing Telegram credentials (including TELEGRAM_ALLOWED_USER_ID) rejected in SEMI_AUTO and FULL_AUTO
    with pytest.raises(ValidationError, match="TELEGRAM_BOT_TOKEN"):
        Settings(_env_file=None, **{**base_valid, "TELEGRAM_BOT_TOKEN": ""})  # type: ignore[arg-type]

    with pytest.raises(ValidationError, match="TELEGRAM_ALLOWED_USER_ID"):
        Settings(_env_file=None, **{**base_valid, "TELEGRAM_ALLOWED_USER_ID": ""})  # type: ignore[arg-type]

    with pytest.raises(ValidationError, match="TELEGRAM_BOT_TOKEN"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            **{**base_valid, "EXECUTION_MODE": ExecutionMode.SEMI_AUTO, "TELEGRAM_CHAT_ID": ""},
        )

    # MED-05: Negative group chat ID requires TELEGRAM_ALLOWED_USER_ID even in PAPER mode
    with pytest.raises(ValidationError, match="TELEGRAM_ALLOWED_USER_ID"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            EXECUTION_MODE=ExecutionMode.PAPER,
            TELEGRAM_BOT_TOKEN="123456:AAGPaperGroupToken",
            TELEGRAM_CHAT_ID="-1001234567890",
            TELEGRAM_ALLOWED_USER_ID="",
        )
    paper_group_ok = Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.PAPER,
        TELEGRAM_BOT_TOKEN="123456:AAGPaperGroupToken",
        TELEGRAM_CHAT_ID="-1001234567890",
        TELEGRAM_ALLOWED_USER_ID="777001",
    )
    assert paper_group_ok.telegram_allowed_user_id == "777001"

    # Zero Hyperliquid wallet address rejected when HL private key set
    with pytest.raises(ValidationError, match="HYPERLIQUID_WALLET_ADDRESS"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            **{**base_valid, "HYPERLIQUID_WALLET_ADDRESS": "0x0000000000000000000000000000000000000000"},
        )

    # Zero Polymarket funder address rejected when PM private key set
    with pytest.raises(ValidationError, match="POLYMARKET_FUNDER_ADDRESS"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            **{
                **base_valid,
                "HYPERLIQUID_PRIVATE_KEY": "",
                "POLYMARKET_PRIVATE_KEY": "0x" + "22" * 32,
                "POLYMARKET_FUNDER_ADDRESS": "0x0000000000000000000000000000000000000000",
            },
        )

    # Missing both venue private keys rejected
    with pytest.raises(ValidationError, match="At least one venue private key"):
        Settings(_env_file=None, **{**base_valid, "HYPERLIQUID_PRIVATE_KEY": ""})  # type: ignore[arg-type]

    # Invalid signature_type outside [0, 2] rejected
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{**base_valid, "POLYMARKET_SIGNATURE_TYPE": 3})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_sqlite_wal_and_repositories(tmp_path: Path) -> None:
    db_file = tmp_path / "test_bolt.db"
    client = SQLiteClient(str(db_file))
    await client.initialize()

    try:
        journal_mode = await client.get_journal_mode()
        assert journal_mode == "wal"

        oi_repo = OISnapshotRepository(client)
        t0 = 1_760_000_000_000
        t_minus_2h = t0 - 2 * 3_600_000
        t_minus_1h = t0 - 3_600_000

        await oi_repo.insert_snapshots_bulk(
            [
                OISnapshotDTO(
                    coin="HYPE",
                    timestamp_epoch_ms=t_minus_2h,
                    open_interest=900.0,
                    mark_px=22.0,
                ),
                OISnapshotDTO(
                    coin="HYPE",
                    timestamp_epoch_ms=t_minus_1h,
                    open_interest=1000.0,
                    mark_px=24.0,
                ),
            ]
        )

        delta_1h = await oi_repo.calculate_oi_delta_1h_pct(
            coin="HYPE",
            current_oi=1080.0,
            current_epoch_ms=t0,
        )
        assert delta_1h is not None
        assert delta_1h == pytest.approx(0.08)

        pruned = await oi_repo.prune_old_snapshots(older_than_epoch_ms=t_minus_1h)
        assert pruned == 1

        anomaly_repo = AnomalyRepository(client)
        now = datetime.now(timezone.utc)
        anomaly = MarketAnomalyDTO(
            anomaly_id="anom-pm-001",
            timestamp_utc=now,
            venue=VenueType.POLYMARKET,
            symbol_or_market_id="mkt-100",
            asset_name_or_question="Will Fed cut rates this meeting?",
            target_token_id="tok-yes-100",
            no_token_id="tok-no-100",
            tick_size=Decimal("0.01"),
            sz_decimals_or_tick=Decimal("0.01"),
            current_price=Decimal("0.45"),
            rvol_ratio=2.8,
            hours_to_resolution=24.0,
            market_volume_usd=Decimal("125000"),
            bid_ask_spread=Decimal("0.02"),
            proposed_direction=SignalDirection.BUY_YES,
            spot_perp_basis_pct=0.12,
            funding_rate_1h_delta=0.000004,
            vwap_zscore=1.35,
            clv_ratio=0.81,
            pm_price_delta_1h=0.045,
        )
        await anomaly_repo.save_anomaly(anomaly, passed_gate2=False)
        await anomaly_repo.mark_passed_gate2("anom-pm-001", passed=True)

        loaded_anomaly = await anomaly_repo.get_anomaly("anom-pm-001")
        assert loaded_anomaly is not None
        assert loaded_anomaly.asset_name_or_question == "Will Fed cut rates this meeting?"
        assert loaded_anomaly.no_token_id == "tok-no-100"
        assert loaded_anomaly.bid_ask_spread == Decimal("0.02")
        assert loaded_anomaly.market_volume_usd == Decimal("125000")
        assert loaded_anomaly.spot_perp_basis_pct == pytest.approx(0.12)
        assert loaded_anomaly.funding_rate_1h_delta == pytest.approx(0.000004)
        assert loaded_anomaly.vwap_zscore == pytest.approx(1.35)
        assert loaded_anomaly.clv_ratio == pytest.approx(0.81)
        assert loaded_anomaly.pm_price_delta_1h == pytest.approx(0.045)

        ai_repo = AIVerificationRepository(client)
        # Verify fail-closed attempt recording counts toward 24h cap & cooldown BEFORE completion
        await ai_repo.record_evaluation_attempt(
            anomaly_id="anom-pm-001", is_paid_call=True, evaluated_at_utc=now
        )
        assert (
            await ai_repo.count_rolling_24h_ai_calls(
                since_utc_iso=(now - timedelta(hours=1)).isoformat()
            )
            == 1
        )
        assert (
            await anomaly_repo.has_recent_gate2_evaluation(
                symbol_or_market_id="mkt-100",
                since_utc_iso=(now - timedelta(hours=1)).isoformat(),
                venue=VenueType.POLYMARKET,
            )
            is True
        )

        verif = AIVerificationResultDTO(
            anomaly_id="anom-pm-001",
            primary_catalyst_summary="FOMC statement leaked early",
            source_timestamps_verified=True,
            bull_thesis_score=85,
            red_team_flaws_detected=["Low liquidity on NO side"],
            red_team_veto=False,
            red_team_penalty=5,
            estimated_win_probability=0.65,
            final_confidence_score=80,
        )
        await ai_repo.save_verification(verif, verif.model_dump_json(), evaluated_at_utc=now)
        loaded_verif = await ai_repo.get_verification("anom-pm-001")
        assert loaded_verif is not None
        assert loaded_verif.final_confidence_score == 80
        assert loaded_verif.red_team_flaws_detected == ["Low liquidity on NO side"]

        trade_repo = TradeRepository(client)
        trade = TradeRecordDTO(
            order_id="ord-pm-001",
            anomaly_id="anom-pm-001",
            venue=VenueType.POLYMARKET,
            symbol_or_market_id="mkt-100",
            execution_mode=ExecutionMode.PAPER,
            direction=SignalDirection.BUY_YES,
            status=OrderStatus.OPEN,
            entry_price=Decimal("0.45"),
            stop_loss_price=Decimal("0.30"),
            take_profit_price=Decimal("0.75"),
            position_size_usd=Decimal("500.00"),
            position_size_units=Decimal("1111.11"),
            opened_at_utc=now,
            target_token_id="tok-yes-100",
            margin_locked_usd=Decimal("500.00"),
        )
        await trade_repo.create_trade(trade)
        open_trades = await trade_repo.list_open_trades()
        assert len(open_trades) == 1
        assert open_trades[0].target_token_id == "tok-yes-100"

        await trade_repo.update_excursions("ord-pm-001", mfe_pct=12.5, mae_pct=2.1)
        await trade_repo.close_trade(
            order_id="ord-pm-001",
            status=OrderStatus.CLOSED_TP,
            exit_price=Decimal("0.75"),
            realized_pnl_usd=Decimal("333.33"),
            closed_at_utc_iso=now.isoformat(),
            fees_paid_usd=Decimal("0.35"),
            slippage_est_usd=Decimal("0.15"),
            close_reason="TAKE_PROFIT_HIT",
        )
        closed_trade = await trade_repo.get_trade("ord-pm-001")
        assert closed_trade is not None
        assert closed_trade.max_favorable_excursion_pct == pytest.approx(12.5)
        assert closed_trade.max_adverse_excursion_pct == pytest.approx(2.1)
        assert closed_trade.fees_paid_usd == Decimal("0.35")
        assert closed_trade.close_reason == "TAKE_PROFIT_HIT"

        # 6-decimal ledger precision: $0.0035 entry/exit fees on $10.00 trades must NOT round to $0.00!
        ledger_repo = AccountLedgerRepository(client)
        ledger0 = await ledger_repo.initialize_ledger(Decimal("100.00"), now_utc=now)
        assert ledger0.equity_usd == Decimal("100.00")
        ledger_small_open = await ledger_repo.lock_margin_and_deduct_entry_fee(
            margin_to_lock_usd=Decimal("5.00"),
            entry_fee_usd=Decimal("0.0035"),
            now_utc=now,
        )
        assert ledger_small_open.total_fees_paid_usd == Decimal("0.003500")
        assert ledger_small_open.equity_usd == Decimal("99.996500")
        ledger_small_close = await ledger_repo.release_margin_and_settle_pnl(
            margin_unlocked_usd=Decimal("5.00"),
            net_realized_pnl_usd=Decimal("0.493000"),
            exit_fee_usd=Decimal("0.0035"),
            entry_fee_already_deducted_usd=Decimal("0.0035"),
            now_utc=now,
        )
        assert ledger_small_close.total_fees_paid_usd == Decimal("0.007000")
        assert ledger_small_close.equity_usd == Decimal("100.493000")
        assert ledger_small_close.locked_margin_usd == Decimal("0.000000")

        # RiskStateRepository round-trip persistence
        risk_repo = RiskStateRepository(client)
        rs0 = await risk_repo.get_or_init_risk_state(Decimal("100.00"), now_utc=now)
        assert rs0.daily_equity_anchor_usd == Decimal("100.00")
        rs1 = RiskStateDTO(
            circuit_breaker_until_utc=now + timedelta(hours=24),
            circuit_breaker_reason="TEST_HALT",
            last_loss_streak_closed_at_utc=now,
            daily_equity_anchor_usd=Decimal("100.493000"),
            daily_equity_anchor_date_utc=now.strftime("%Y-%m-%d"),
            updated_at_utc=now,
        )
        await risk_repo.save_risk_state(rs1)
        rs_loaded = await risk_repo.get_or_init_risk_state(Decimal("100.00"), now_utc=now)
        assert rs_loaded.circuit_breaker_reason == "TEST_HALT"
        assert rs_loaded.last_loss_streak_closed_at_utc is not None

        pnl_24h = await trade_repo.get_rolling_24h_realized_pnl(
            since_utc_iso=(now.replace(year=now.year - 1)).isoformat()
        )
        assert pnl_24h == Decimal("333.33")

        brier_repo = BrierRepository(client)
        await brier_repo.record_prediction(
            BrierTrackingDTO(
                prediction_id="pred-001",
                anomaly_id="anom-pm-001",
                predicted_prob=0.80,
                recorded_at_utc=now,
            )
        )
        resolved = await brier_repo.resolve_prediction("pred-001", actual_outcome=1)
        assert resolved is not None
        assert resolved.brier_score_component == pytest.approx(0.04)
        mean_brier = await brier_repo.get_mean_brier_score()
        assert mean_brier == pytest.approx(0.04)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_legacy_sqlite_migration_pre_v111_without_operational_error(
    tmp_path: Path,
) -> None:
    """
    HIGH-04 & MED-01 regression:
    A pre-v1.1.1 SQLite DB missing `ai_verifications.evaluated_at_utc`, `is_paid_call`, `status`
    and `pm_market_snapshots.volume_total` must migrate cleanly on `SQLiteClient.initialize()`
    without OperationalError, add all missing columns, and create `idx_ai_verif_eval_ts`.
    """
    import sqlite3

    db_file = tmp_path / "legacy_pre_v111.db"
    raw = sqlite3.connect(str(db_file))
    try:
        raw.executescript(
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
            CREATE TABLE pm_market_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT NOT NULL,
                timestamp_epoch_ms INTEGER NOT NULL,
                yes_midpoint REAL NOT NULL,
                volume_24h REAL NOT NULL
            );
            INSERT INTO anomalies (
                anomaly_id, timestamp_utc, venue, symbol_or_market_id,
                asset_name_or_question, proposed_direction, current_price, rvol_ratio
            ) VALUES (
                'legacy-anom-1', '2026-11-10T00:00:00+00:00', 'HYPERLIQUID', 'SOL',
                'SOL Perp', 'LONG', '100.0', 3.0
            );
            INSERT INTO ai_verifications (
                anomaly_id, primary_catalyst_summary, source_timestamps_verified,
                bull_thesis_score, red_team_veto, red_team_penalty,
                estimated_win_probability, final_confidence_score, raw_json_response
            ) VALUES (
                'legacy-anom-1', 'Old catalyst', 1, 85, 0, 5, 0.7, 80, '{}'
            );
            INSERT INTO pm_market_snapshots (
                market_id, timestamp_epoch_ms, yes_midpoint, volume_24h
            ) VALUES ('mkt-leg', 1760000000000, 0.50, 12000.0);
            """
        )
        raw.commit()
    finally:
        raw.close()

    client = SQLiteClient(str(db_file))
    await client.initialize()
    try:
        conn = await client.get_connection()
        async with conn.execute("PRAGMA table_info(ai_verifications);") as cur:
            ai_cols = {str(r[1]) for r in await cur.fetchall()}
        assert {"is_paid_call", "status", "evaluated_at_utc"}.issubset(ai_cols)

        async with conn.execute("PRAGMA table_info(pm_market_snapshots);") as cur:
            pm_cols = {str(r[1]) for r in await cur.fetchall()}
        assert "volume_total" in pm_cols

        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_ai_verif_eval_ts';"
        ) as cur:
            idx_row = await cur.fetchone()
        assert idx_row is not None
    finally:
        await client.close()
