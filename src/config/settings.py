import logging
import re
from decimal import Decimal
from typing import Iterable, List
from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from src.domain.enums import ExecutionMode


_TELEGRAM_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{10,}")
_HEX_PRIVATE_KEY_RE = re.compile(r"\b(?:0x)?[0-9a-fA-F]{64}\b")
_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_ZERO_EVM_ADDRESS = "0x0000000000000000000000000000000000000000"


def _is_valid_non_zero_evm_address(address: str) -> bool:
    cleaned = address.strip()
    if not _EVM_ADDRESS_RE.match(cleaned):
        return False
    return cleaned.lower() != _ZERO_EVM_ADDRESS


class SecretRedactingFilter(logging.Filter):
    """
    Logging filter that scrubs Telegram bot tokens, 64-hex private keys,
    and configured secret strings before log records are emitted.
    """

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: List[str] = [
            s.strip() for s in extra_secrets if s and len(s.strip()) >= 6 and s.strip().upper() != "MOCK"
        ]

    def _scrub_text(self, text: str) -> str:
        cleaned = _TELEGRAM_TOKEN_RE.sub("bot<REDACTED>", text)
        cleaned = _HEX_PRIVATE_KEY_RE.sub("<REDACTED_KEY>", cleaned)
        for secret in self._secrets:
            if secret in cleaned:
                cleaned = cleaned.replace(secret, "<REDACTED>")
        return cleaned

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            scrubbed = self._scrub_text(rendered)
            if scrubbed != rendered:
                record.msg = scrubbed
                record.args = None
        except Exception:
            if isinstance(record.msg, str):
                record.msg = self._scrub_text(record.msg)
        return True


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Standalone helper for sanitizing exception strings before logging."""
    flt = SecretRedactingFilter(extra_secrets=extra_secrets)
    return flt._scrub_text(text)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    execution_mode: ExecutionMode = Field(
        default=ExecutionMode.PAPER,
        alias="EXECUTION_MODE",
    )
    paper_initial_equity_usd: Decimal = Field(
        default=Decimal("100.00"),
        alias="PAPER_INITIAL_EQUITY_USD",
    )
    max_margin_allocation_per_trade_pct: Decimal = Field(
        default=Decimal("0.35"),
        alias="MAX_MARGIN_ALLOCATION_PER_TRADE_PCT",
    )
    max_portfolio_open_risk_pct: Decimal = Field(
        default=Decimal("0.060"),
        gt=Decimal("0"),
        lt=Decimal("1"),
        alias="MAX_PORTFOLIO_OPEN_RISK_PCT",
    )
    max_concurrent_open_positions: int = Field(
        default=5,
        alias="MAX_CONCURRENT_OPEN_POSITIONS",
    )
    max_same_direction_positions: int = Field(
        default=3,
        ge=1,
        alias="MAX_SAME_DIRECTION_POSITIONS",
    )
    enable_polymarket: bool = Field(
        default=False,
        alias="ENABLE_POLYMARKET",
    )
    legacy_sync_gate2_enabled: bool = Field(
        default=False,
        alias="LEGACY_SYNC_GATE2_ENABLED",
    )
    ai_radar_interval_minutes: int = Field(
        default=60,
        ge=5,
        alias="AI_RADAR_INTERVAL_MINUTES",
    )
    enable_engine_c: bool = Field(
        default=False,
        alias="ENABLE_ENGINE_C",
    )
    engine_c_interval_hours: int = Field(
        default=12,
        ge=1,
        alias="ENGINE_C_INTERVAL_HOURS",
    )
    engine_c_min_hold_hours: int = Field(
        default=24,
        ge=0,
        alias="ENGINE_C_MIN_HOLD_HOURS",
    )
    engine_c_hold_top_k: int = Field(
        default=5,
        ge=2,
        alias="ENGINE_C_HOLD_TOP_K",
    )
    engine_c_min_zscore_spread: float = Field(
        default=1.0,
        ge=0.0,
        alias="ENGINE_C_MIN_ZSCORE_SPREAD",
    )
    max_daily_new_trades: int = Field(
        default=6,
        ge=1,
        alias="MAX_DAILY_NEW_TRADES",
    )
    circuit_breaker_hours: int = Field(
        default=8,
        ge=1,
        alias="CIRCUIT_BREAKER_HOURS",
    )
    max_daily_drawdown_pct: Decimal = Field(
        default=Decimal("0.080"),
        gt=Decimal("0"),
        lt=Decimal("1"),
        alias="MAX_DAILY_DRAWDOWN_PCT",
    )
    anomaly_cooldown_minutes: int = Field(
        default=90,
        ge=5,
        alias="ANOMALY_COOLDOWN_MINUTES",
    )
    pm_stale_cooldown_minutes: int = Field(
        default=240,
        ge=30,
        alias="PM_STALE_COOLDOWN_MINUTES",
    )
    extreme_breakout_min_cooldown_minutes: int = Field(
        default=30,
        ge=5,
        alias="EXTREME_BREAKOUT_MIN_COOLDOWN_MINUTES",
    )
    max_gate2_calls_per_scan: int = Field(
        default=2,
        ge=1,
        alias="MAX_GATE2_CALLS_PER_SCAN",
    )
    max_hourly_ai_calls: int = Field(
        default=3,
        ge=1,
        alias="MAX_HOURLY_AI_CALLS",
    )
    max_daily_ai_calls: int = Field(
        default=30,
        ge=1,
        alias="MAX_DAILY_AI_CALLS",
    )
    daily_ai_breakout_reserve: int = Field(
        default=6,
        ge=0,
        alias="DAILY_AI_BREAKOUT_RESERVE",
    )
    hyperliquid_wallet_address: str = Field(
        default="0x0000000000000000000000000000000000000000",
        alias="HYPERLIQUID_WALLET_ADDRESS",
    )
    hyperliquid_private_key: SecretStr = Field(
        default=SecretStr(""),
        alias="HYPERLIQUID_PRIVATE_KEY",
    )
    hl_taker_fee_bps: Decimal = Field(
        default=Decimal("4.5"),
        alias="HL_TAKER_FEE_BPS",
    )
    hl_maker_fee_bps: Decimal = Field(
        default=Decimal("1.5"),
        ge=Decimal("0"),
        alias="HL_MAKER_FEE_BPS",
    )
    maker_first_enabled: bool = Field(
        default=True,
        alias="MAKER_FIRST_ENABLED",
    )
    maker_timeout_seconds: float = Field(
        default=3.0,
        ge=0.1,
        le=30.0,
        alias="MAKER_TIMEOUT_SECONDS",
    )
    hl_min_order_usd: Decimal = Field(
        default=Decimal("10.00"),
        alias="HL_MIN_ORDER_USD",
    )
    hl_min_rvol: Decimal = Field(
        default=Decimal("2.2"),
        gt=Decimal("0"),
        alias="HL_MIN_RVOL",
    )
    hl_min_oi_delta_1h: Decimal = Field(
        default=Decimal("0.018"),
        ge=Decimal("0"),
        alias="HL_MIN_OI_DELTA_1H",
    )
    hl_min_adx_15m: float = Field(
        default=25.0,
        ge=0.0,
        le=60.0,
        alias="HL_MIN_ADX_15M",
    )
    hl_require_1h_ema_trend: bool = Field(
        default=True,
        alias="HL_REQUIRE_1H_EMA_TREND",
    )
    hl_donchian_breakout_bars: int = Field(
        default=20,
        ge=0,
        le=100,
        alias="HL_DONCHIAN_BREAKOUT_BARS",
    )
    hl_max_climax_rvol: float = Field(
        default=8.0,
        gt=0.0,
        alias="HL_MAX_CLIMAX_RVOL",
    )
    hl_unconditional_climax_rvol: float = Field(
        default=10.0,
        gt=0.0,
        alias="HL_UNCONDITIONAL_CLIMAX_RVOL",
    )
    radar_counter_bias_min_score: Decimal = Field(
        default=Decimal("92"),
        ge=Decimal("0"),
        le=Decimal("100"),
        alias="RADAR_COUNTER_BIAS_MIN_SCORE",
    )
    enable_fast_counter_radar_ai_check: bool = Field(
        default=False,
        alias="ENABLE_FAST_COUNTER_RADAR_AI_CHECK",
    )
    symbol_sl_cooldown_hours: int = Field(
        default=6,
        ge=0,
        alias="SYMBOL_SL_COOLDOWN_HOURS",
    )
    hl_prefilter_top_liquid_coins: int = Field(
        default=30,
        ge=0,
        le=100,
        alias="HL_PREFILTER_TOP_LIQUID_COINS",
    )
    hl_sl_atr_multiplier: Decimal = Field(
        default=Decimal("2.4"),
        gt=Decimal("0"),
        alias="HL_SL_ATR_MULTIPLIER",
    )
    hl_min_sl_distance_pct: Decimal = Field(
        default=Decimal("0.005"),
        gt=Decimal("0"),
        lt=Decimal("1"),
        alias="HL_MIN_SL_DISTANCE_PCT",
    )
    hl_max_sl_distance_pct: Decimal = Field(
        default=Decimal("0.040"),
        gt=Decimal("0"),
        lt=Decimal("1"),
        alias="HL_MAX_SL_DISTANCE_PCT",
    )
    partial_tp_min_notional_usd: Decimal = Field(
        default=Decimal("24.00"),
        ge=Decimal("10.00"),
        alias="PARTIAL_TP_MIN_NOTIONAL_USD",
    )
    ratchet_be_trigger_r: Decimal = Field(
        default=Decimal("0.95"),
        gt=Decimal("0"),
        alias="RATCHET_BE_TRIGGER_R",
    )
    ratchet_be_lock_r: Decimal = Field(
        default=Decimal("0.10"),
        ge=Decimal("0"),
        alias="RATCHET_BE_LOCK_R",
    )
    partial_tp1_trigger_r: Decimal = Field(
        default=Decimal("1.00"),
        gt=Decimal("0"),
        alias="PARTIAL_TP1_TRIGGER_R",
    )
    partial_tp1_fraction: Decimal = Field(
        default=Decimal("0.50"),
        gt=Decimal("0"),
        lt=Decimal("1"),
        alias="PARTIAL_TP1_FRACTION",
    )
    runner_floor_lock_r: Decimal = Field(
        default=Decimal("0.30"),
        ge=Decimal("0"),
        alias="RUNNER_FLOOR_LOCK_R",
    )
    runner_atr_multiplier: Decimal = Field(
        default=Decimal("1.2"),
        gt=Decimal("0"),
        alias="RUNNER_ATR_MULTIPLIER",
    )
    runner_exhaustion_atr_multiplier: Decimal = Field(
        default=Decimal("0.75"),
        gt=Decimal("0"),
        alias="RUNNER_EXHAUSTION_ATR_MULTIPLIER",
    )
    tp_sl_ratio: Decimal = Field(
        default=Decimal("2.0"),
        gt=Decimal("0"),
        alias="TP_SL_RATIO",
    )
    tp_sl_ratio_mean_rev: Decimal = Field(
        default=Decimal("1.6"),
        gt=Decimal("0"),
        alias="TP_SL_RATIO_MEAN_REV",
    )
    trailing_be_multiplier: Decimal = Field(
        default=Decimal("1.25"),
        gt=Decimal("0"),
        alias="TRAILING_BE_MULTIPLIER",
    )
    trailing_be_multiplier_mean_rev: Decimal = Field(
        default=Decimal("1.00"),
        gt=Decimal("0"),
        alias="TRAILING_BE_MULTIPLIER_MEAN_REV",
    )
    hl_max_hold_hours_stagnant: int = Field(
        default=18,
        ge=1,
        alias="HL_MAX_HOLD_HOURS_STAGNANT",
    )
    max_chase_drift_r: Decimal = Field(
        default=Decimal("0.30"),
        gt=Decimal("0"),
        alias="MAX_CHASE_DRIFT_R",
    )
    max_chase_drift_pct: Decimal = Field(
        default=Decimal("0.006"),
        gt=Decimal("0"),
        lt=Decimal("1"),
        alias="MAX_CHASE_DRIFT_PCT",
    )
    tier3_brier_unlock_threshold: float = Field(
        default=0.22,
        gt=0.0,
        lt=1.0,
        alias="TIER3_BRIER_UNLOCK_THRESHOLD",
    )
    tier3_min_trades_unlock: int = Field(
        default=20,
        ge=1,
        alias="TIER3_MIN_TRADES_UNLOCK",
    )
    polymarket_private_key: SecretStr = Field(
        default=SecretStr(""),
        alias="POLYMARKET_PRIVATE_KEY",
    )
    polymarket_funder_address: str = Field(
        default="0x0000000000000000000000000000000000000000",
        alias="POLYMARKET_FUNDER_ADDRESS",
    )
    polymarket_signature_type: int = Field(
        default=1,
        ge=0,
        le=2,
        alias="POLYMARKET_SIGNATURE_TYPE",
    )
    polymarket_min_shares: Decimal = Field(
        default=Decimal("5.0"),
        alias="POLYMARKET_MIN_SHARES",
    )
    polymarket_min_edge: Decimal = Field(
        default=Decimal("0.06"),
        gt=Decimal("0"),
        lt=Decimal("1"),
        alias="POLYMARKET_MIN_EDGE",
    )
    pm_max_entry_price: Decimal = Field(
        default=Decimal("0.58"),
        gt=Decimal("0"),
        lt=Decimal("1"),
        alias="PM_MAX_ENTRY_PRICE",
    )
    pm_min_rr_ratio: Decimal = Field(
        default=Decimal("0.45"),
        ge=Decimal("0"),
        alias="PM_MIN_RR_RATIO",
    )
    custom_dns_doh_url: str = Field(
        default="https://cloudflare-dns.com/dns-query",
        alias="CUSTOM_DNS_DOH_URL",
    )
    deepseek_api_key: SecretStr = Field(
        default=SecretStr(""),
        alias="DEEPSEEK_API_KEY",
    )
    deepseek_base_url: str = Field(
        default="https://api.deepseek.com",
        alias="DEEPSEEK_BASE_URL",
    )
    deepseek_model: str = Field(
        default="deepseek-flash",
        alias="DEEPSEEK_MODEL",
    )
    deepseek_max_search_calls: int = Field(
        default=2,
        ge=0,
        le=4,
        alias="DEEPSEEK_MAX_SEARCH_CALLS",
    )
    xai_api_key: SecretStr = Field(
        default=SecretStr(""),
        alias="XAI_API_KEY",
    )
    xai_model: str = Field(
        default="grok-4.7",
        alias="XAI_MODEL",
    )
    xai_search_effort: str = Field(
        default="low",
        alias="XAI_SEARCH_EFFORT",
    )
    xai_judge_effort: str = Field(
        default="medium",
        alias="XAI_JUDGE_EFFORT",
    )
    gemini_api_key: SecretStr = Field(
        default=SecretStr(""),
        alias="GEMINI_API_KEY",
    )
    gemini_decision_model: str = Field(
        default="gemini-decision-1",
        alias="GEMINI_DECISION_MODEL",
    )
    gemini_decisions_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta/decisions",
        alias="GEMINI_DECISIONS_URL",
    )
    telegram_bot_token: SecretStr = Field(
        default=SecretStr(""),
        alias="TELEGRAM_BOT_TOKEN",
    )
    telegram_chat_id: str = Field(
        default="",
        alias="TELEGRAM_CHAT_ID",
    )
    telegram_allowed_user_id: str = Field(
        default="",
        alias="TELEGRAM_ALLOWED_USER_ID",
    )
    sqlite_db_path: str = Field(
        default="data/bolt.db",
        validation_alias=AliasChoices("SQLITE_DB_PATH", "DB_PATH"),
    )
    reports_dir: str = Field(
        default="reports",
        alias="REPORTS_DIR",
    )
    logs_dir: str = Field(
        default="logs",
        alias="LOGS_DIR",
    )
    telemetry_events_path: str = Field(
        default="data/telemetry_events.jsonl",
        alias="TELEMETRY_EVENTS_PATH",
    )
    telemetry_max_events: int = Field(
        default=500,
        ge=10,
        le=5000,
        alias="TELEMETRY_MAX_EVENTS",
    )
    hyperliquid_allocation_pct: float = Field(
        default=0.70,
        alias="HYPERLIQUID_ALLOCATION_PCT",
    )
    polymarket_allocation_pct: float = Field(
        default=0.30,
        alias="POLYMARKET_ALLOCATION_PCT",
    )
    hyperliquid_info_url: str = Field(
        default="https://api.hyperliquid.xyz/info",
        alias="HYPERLIQUID_INFO_URL",
    )
    hyperliquid_exchange_url: str = Field(
        default="https://api.hyperliquid.xyz/exchange",
        alias="HYPERLIQUID_EXCHANGE_URL",
    )
    polymarket_gamma_url: str = Field(
        default="https://gamma-api.polymarket.com",
        alias="POLYMARKET_GAMMA_URL",
    )
    polymarket_clob_url: str = Field(
        default="https://clob.polymarket.com",
        alias="POLYMARKET_CLOB_URL",
    )
    polymarket_data_url: str = Field(
        default="https://data-api.polymarket.com",
        alias="POLYMARKET_DATA_URL",
    )
    xai_responses_url: str = Field(
        default="https://api.x.ai/v1/responses",
        alias="XAI_RESPONSES_URL",
    )

    @property
    def db_path(self) -> str:
        return self.sqlite_db_path

    def get_deepseek_api_key(self) -> str:
        return self.deepseek_api_key.get_secret_value().strip()

    def get_xai_api_key(self) -> str:
        return self.xai_api_key.get_secret_value().strip()

    def get_gemini_api_key(self) -> str:
        return self.gemini_api_key.get_secret_value().strip()

    def get_telegram_bot_token(self) -> str:
        return self.telegram_bot_token.get_secret_value().strip()

    def get_hyperliquid_private_key(self) -> str:
        return self.hyperliquid_private_key.get_secret_value().strip()

    def get_polymarket_private_key(self) -> str:
        return self.polymarket_private_key.get_secret_value().strip()

    def iter_secret_values(self) -> List[str]:
        return [
            self.get_hyperliquid_private_key(),
            self.get_polymarket_private_key(),
            self.get_deepseek_api_key(),
            self.get_xai_api_key(),
            self.get_gemini_api_key(),
            self.get_telegram_bot_token(),
        ]

    @field_validator("xai_judge_effort")
    @classmethod
    def _validate_xai_judge_effort(cls, value: str) -> str:
        normalized = str(value).strip().lower()
        if normalized not in {"low", "medium", "high"}:
            raise ValueError("XAI_JUDGE_EFFORT must be one of: low, medium, high")
        return normalized

    @model_validator(mode="after")
    def _validate_startup_config(self) -> "Settings":
        self.validate_live_readiness()
        return self

    def validate_live_readiness(self) -> None:
        """
        Startup validator rejecting invalid allocation splits and failing fast if
        SEMI_AUTO or FULL_AUTO modes are requested without required private keys,
        non-zero wallet addresses, live XAI_API_KEY, or Telegram C2 credentials.
        """
        if (
            self.hyperliquid_allocation_pct < 0.0
            or self.polymarket_allocation_pct < 0.0
            or (self.hyperliquid_allocation_pct + self.polymarket_allocation_pct) > 1.0001
        ):
            raise ValueError(
                "HYPERLIQUID_ALLOCATION_PCT + POLYMARKET_ALLOCATION_PCT must be within [0.0, 1.0]"
            )

        if (
            self.telegram_chat_id.strip().startswith("-")
            and not self.telegram_allowed_user_id.strip()
        ):
            raise ValueError(
                "TELEGRAM_ALLOWED_USER_ID is required when TELEGRAM_CHAT_ID is a group chat"
            )

        if self.execution_mode == ExecutionMode.PAPER:
            return

        ds_key = self.get_deepseek_api_key()
        xai_key = self.get_xai_api_key()
        has_live_search_key = (bool(ds_key) and ds_key.upper() != "MOCK") or (
            bool(xai_key) and xai_key.upper() != "MOCK"
        )
        if not has_live_search_key:
            raise ValueError(
                "DEEPSEEK_API_KEY (or legacy XAI_API_KEY) must be configured with a live key "
                "for SEMI_AUTO/FULL_AUTO modes"
            )
        if (
            not self.get_telegram_bot_token()
            or not self.telegram_chat_id.strip()
            or not self.telegram_allowed_user_id.strip()
        ):
            raise ValueError(
                "TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, and TELEGRAM_ALLOWED_USER_ID "
                "are required for SEMI_AUTO/FULL_AUTO modes"
            )

        hl_key = self.get_hyperliquid_private_key()
        pm_key = self.get_polymarket_private_key()
        if not hl_key and not pm_key:
            raise ValueError(
                "At least one venue private key (HYPERLIQUID_PRIVATE_KEY or POLYMARKET_PRIVATE_KEY) "
                "must be configured for SEMI_AUTO/FULL_AUTO modes"
            )
        if hl_key and not _is_valid_non_zero_evm_address(self.hyperliquid_wallet_address):
            raise ValueError(
                "HYPERLIQUID_WALLET_ADDRESS must be a valid non-zero 42-char 0x address when HYPERLIQUID_PRIVATE_KEY is set"
            )
        if pm_key and not _is_valid_non_zero_evm_address(self.polymarket_funder_address):
            raise ValueError(
                "POLYMARKET_FUNDER_ADDRESS must be a valid non-zero 42-char 0x address when POLYMARKET_PRIVATE_KEY is set"
            )


def install_secret_redaction_filter(settings: Settings) -> SecretRedactingFilter:
    """Attaches a SecretRedactingFilter to the root logger and all its handlers."""
    redactor = SecretRedactingFilter(extra_secrets=settings.iter_secret_values())
    root_logger = logging.getLogger()
    # Replace any previously installed SecretRedactingFilter to stay idempotent
    root_logger.filters = [
        f for f in root_logger.filters if not isinstance(f, SecretRedactingFilter)
    ]
    root_logger.addFilter(redactor)
    for handler in root_logger.handlers:
        handler.filters = [
            f for f in handler.filters if not isinstance(f, SecretRedactingFilter)
        ]
        handler.addFilter(redactor)
    return redactor


def get_settings() -> Settings:
    return Settings()
