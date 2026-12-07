from datetime import datetime
from decimal import Decimal
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field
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


class MarketAnomalyDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    anomaly_id: str
    timestamp_utc: datetime
    venue: VenueType
    symbol_or_market_id: str
    asset_name_or_question: str = Field(
        ...,
        description="Coin ticker or full Polymarket question text for Grok search",
    )
    target_token_id: Optional[str] = Field(
        None,
        description="Polymarket CLOB token_id for execution",
    )
    no_token_id: Optional[str] = Field(
        None,
        description="Polymarket CLOB NO token_id for BUY_NO execution",
    )
    sz_decimals: Optional[int] = Field(
        None,
        ge=0,
        le=18,
        description="Hyperliquid integer lot-size decimals (0 for whole-unit coins)",
    )
    tick_size: Decimal = Field(
        Decimal("0.01"),
        description="Polymarket minimum_tick_size or venue price tick step",
    )
    sz_decimals_or_tick: Decimal = Field(
        Decimal("0.01"),
        description="Size step (HL) or minimum_tick_size (Polymarket) retained for compatibility",
    )
    current_price: Decimal
    rvol_ratio: float = Field(..., description="Relative volume vs 20-period mean")
    oi_delta_1h_pct: Optional[float] = Field(
        None,
        description="1h Open Interest change %",
    )
    funding_rate_hourly: Optional[float] = Field(
        None,
        description="Current hourly funding rate",
    )
    vwap_distance_pct: Optional[float] = Field(
        None,
        description="Distance from daily VWAP %",
    )
    btc_1h_return_pct: Optional[float] = Field(
        None,
        description="BTC 1h return % for regime filtering",
    )
    atr_14: Optional[Decimal] = Field(
        None,
        description="14-period Average True Range",
    )
    hours_to_resolution: Optional[float] = Field(
        None,
        description="Polymarket hours left",
    )
    market_volume_usd: Optional[Decimal] = Field(
        None,
        description="Observed market USD volume for Layer 3 ranking",
    )
    neg_risk: bool = Field(
        False,
        description="Polymarket neg_risk multi-outcome market flag",
    )
    bid_ask_spread: Decimal
    proposed_direction: SignalDirection
    spot_perp_basis_pct: Optional[float] = Field(
        None,
        description="Spot-perp basis %: ((mark_px - oracle_px) / oracle_px) * 100.0",
    )
    funding_rate_1h_delta: Optional[float] = Field(
        None,
        description="1h change in Hyperliquid hourly funding rate",
    )
    vwap_zscore: Optional[float] = Field(
        None,
        description="Distance from Daily VWAP in volume-weighted standard deviations",
    )
    clv_ratio: Optional[float] = Field(
        None,
        description="Directional Close Location Value ratio on trigger 15m candle (raw for LONG, 1 - raw for SHORT)",
    )
    raw_clv_ratio: Optional[Decimal] = Field(
        None,
        description="Uninverted Close Location Value (close - low) / (high - low) in [0, 1]",
    )
    pm_price_delta_1h: Optional[float] = Field(
        None,
        description="Polymarket 1h YES midpoint price shift",
    )
    strategy_type: StrategyType = Field(
        StrategyType.MOMENTUM_BREAKOUT,
        description="Quant strategy regime (MOMENTUM_BREAKOUT, MEAN_REVERSION_SQUEEZE, POLY_EVENT_SNIPER, POLY_STRUCTURAL_ARB)",
    )
    quant_composite_score: Decimal = Field(
        Decimal("0"),
        description="Deterministic Gate 1 composite score on [0, 100] scale",
    )
    trigger_candle_close_ts_ms: Optional[int] = Field(
        None,
        description="Trigger 15m candle close timestamp (epoch ms) for same-candle anti-duplicate locking",
    )
    daily_vwap_price: Optional[Decimal] = Field(
        None,
        description="Daily UTC VWAP price at Gate 1 detection (used for mean-reversion TP targeting)",
    )
    best_ask_yes: Optional[Decimal] = Field(
        None,
        description="Polymarket CLOB top-of-book YES ask price for structural arbitrage",
    )
    best_ask_no: Optional[Decimal] = Field(
        None,
        description="Polymarket CLOB top-of-book NO ask price for structural arbitrage",
    )
    arb_top_book_depth_usd: Optional[Decimal] = Field(
        None,
        description="Minimum top-of-book USD liquidity across Polymarket YES and NO asks",
    )


class CatalystExtractionDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    catalyst_found: bool
    primary_catalyst_summary: str
    bull_arguments: List[str] = Field(default_factory=list)
    bear_flaws_detected: List[str] = Field(default_factory=list)
    audit_reasoning_trace: str = ""
    earliest_post_timestamp_utc: str
    age_in_minutes: int
    verifiable_source_urls: List[str] = Field(default_factory=list)
    is_recycled_or_old_news: bool
    is_hazard_or_trap: bool = False


class GeminiDecisionOutputDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    is_fresh_and_verifiable_prob: float = Field(..., ge=0.0, le=1.0)
    is_bull_trap_or_manipulation_prob: float = Field(..., ge=0.0, le=1.0)
    win_probability: float = Field(..., ge=0.0, le=1.0)
    thesis_quality_score: float = Field(..., ge=0.0, le=100.0)
    raw_response_json: str = ""


class AIVerificationResultDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    anomaly_id: str
    primary_catalyst_summary: str
    source_timestamps_verified: bool
    bull_thesis_score: int = Field(..., ge=0, le=100)
    red_team_flaws_detected: List[str]
    red_team_veto: bool
    red_team_penalty: int = Field(..., ge=0, le=100)
    estimated_win_probability: float = Field(..., ge=0.0, le=1.0)
    final_confidence_score: int = Field(..., ge=0, le=100)
    ai_latency_ms: Optional[int] = Field(
        None,
        ge=0,
        description="Total Gate 2 AI wall-clock latency in milliseconds",
    )
    ev_r: Optional[float] = Field(
        None,
        description="Expected Value in R-multiples net of fee/slippage friction",
    )
    conviction_tier: str = Field(
        "TIER_2_FULL",
        description="EV-driven conviction tier: NONE | TIER_1_HALF | TIER_2_FULL | TIER_3_HIGH",
    )
    risk_multiplier: Decimal = Field(
        Decimal("1.00"),
        ge=Decimal("0"),
        le=Decimal("2.0"),
        description="Dynamic Gate 3 risk multiplier: 0.00, 0.50, 1.00, or 1.25",
    )


Gate2VerdictDTO = AIVerificationResultDTO


class ApprovedOrderDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    anomaly_id: str
    venue: VenueType
    symbol_or_market_id: str
    direction: SignalDirection
    entry_price_limit: Decimal
    stop_loss_price: Decimal
    take_profit_price: Decimal
    position_size_usd: Decimal
    position_size_units: Decimal
    risk_amount_usd: Decimal
    expected_value_ratio: float
    target_token_id: Optional[str] = Field(
        None,
        description="Polymarket resolved YES or NO token ID for order execution",
    )
    sz_decimals: Optional[int] = Field(
        None,
        ge=0,
        le=18,
        description="Hyperliquid integer lot-size decimals for exact price & size rounding",
    )
    tick_size: Decimal = Field(
        Decimal("0.01"),
        description="Polymarket minimum_tick_size for exact CLOB price rounding",
    )
    sz_decimals_or_tick: Decimal = Field(
        Decimal("0.01"),
        description="Precision rounding step for venue execution",
    )
    initial_atr_14: Optional[Decimal] = Field(
        None,
        description="Initial ATR-14 captured at entry for trailing stop calculations",
    )
    neg_risk: bool = Field(
        False,
        description="Polymarket neg_risk flag for live order signing",
    )
    bid_ask_spread: Decimal = Field(
        Decimal("0.0"),
        description="Observed bid-ask spread at approval time for slippage accounting",
    )
    strategy_type: StrategyType = Field(
        StrategyType.MOMENTUM_BREAKOUT,
        description="Strategy engine that generated this approved order",
    )
    trailing_be_multiplier: Optional[Decimal] = Field(
        None,
        description="Optional per-strategy trailing breakeven trigger multiple of 1R stop distance",
    )
    conviction_tier: str = Field(
        "TIER_2_FULL",
        description="Gate 2 EV conviction tier used for sizing",
    )
    risk_multiplier: Decimal = Field(
        Decimal("1.00"),
        description="Dynamic risk multiplier applied to base equity risk",
    )
    macro_theme: Optional[str] = Field(
        None,
        description="Normalized cross-venue macro theme key (e.g., BTC, ETH, SOL, MACRO_FED)",
    )
    quote_drift_pct: Optional[float] = Field(
        None,
        description="Signed post-Gate-2 live re-quote drift vs anomaly detection price (%)",
    )
    total_exec_delay_ms: Optional[int] = Field(
        None,
        ge=0,
        description="Wall-clock delay in milliseconds from anomaly detection to execution",
    )
    execution_order_type: str = Field(
        ExecutionOrderType.TAKER_FALLBACK.value,
        description="Fill execution route: MAKER or TAKER_FALLBACK",
    )
    risk_regime_mode: str = Field(
        RiskRegimeMode.BASE.value,
        description="Active House-Money risk regime mode at sizing time",
    )
    partial_tp_eligible: bool = Field(
        False,
        description="True when notional >= PARTIAL_TP_MIN_NOTIONAL_USD enabling 50% TP1 + ATR Runner",
    )
    max_leverage_applied: Decimal = Field(
        Decimal("2.5"),
        description="Effective dynamic leverage ceiling applied by active House-Money regime",
    )


class AccountLedgerDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    equity_usd: Decimal
    available_margin_usd: Decimal
    locked_margin_usd: Decimal = Decimal("0.0")
    realized_pnl_cumulative_usd: Decimal = Decimal("0.0")
    total_fees_paid_usd: Decimal = Decimal("0.0")
    peak_equity_usd: Optional[Decimal] = None
    updated_at_utc: datetime


class RiskStateDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    circuit_breaker_until_utc: Optional[datetime] = None
    circuit_breaker_reason: str = ""
    last_loss_streak_closed_at_utc: Optional[datetime] = None
    daily_equity_anchor_usd: Decimal = Decimal("100.00")
    daily_equity_anchor_date_utc: str = ""
    last_weekly_digest_utc: Optional[datetime] = None
    last_monthly_digest_utc: Optional[datetime] = None
    updated_at_utc: datetime


class FunnelMetricsDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    metric_date_utc: str
    hl_scanned: int = 0
    hl_passed_gate1: int = 0
    pm_scanned: int = 0
    pm_passed_gate1: int = 0
    pre_gate2_shield_blocked: int = 0
    gate2_approved: int = 0
    gate2_vetoed: int = 0
    trades_opened: int = 0


class OISnapshotDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: Optional[int] = None
    coin: str
    timestamp_epoch_ms: int
    open_interest: float
    mark_px: float
    funding_rate: float = 0.0


class PolymarketSnapshotDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: Optional[int] = None
    market_id: str
    timestamp_epoch_ms: int
    yes_midpoint: float
    volume_24h: float = 0.0
    volume_total: Optional[float] = None


class TradeRecordDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    anomaly_id: str
    venue: VenueType
    symbol_or_market_id: str
    execution_mode: ExecutionMode
    direction: SignalDirection
    status: OrderStatus
    entry_price: Decimal
    exit_price: Optional[Decimal] = None
    stop_loss_price: Decimal
    take_profit_price: Decimal
    position_size_usd: Decimal
    position_size_units: Decimal
    realized_pnl_usd: Decimal = Decimal("0.0")
    fees_paid_usd: Decimal = Decimal("0.0")
    slippage_est_usd: Decimal = Decimal("0.0")
    max_favorable_excursion_pct: float = 0.0
    max_adverse_excursion_pct: float = 0.0
    close_reason: Optional[str] = None
    opened_at_utc: datetime
    closed_at_utc: Optional[datetime] = None
    target_token_id: Optional[str] = None
    initial_atr_14: Optional[Decimal] = None
    trailing_be_activated: bool = False
    margin_locked_usd: Decimal = Decimal("0.0")
    sz_decimals: Optional[int] = None
    tick_size: Decimal = Decimal("0.01")
    neg_risk: bool = False
    exchange_order_id: Optional[str] = None
    sl_order_id: Optional[str] = None
    tp_order_id: Optional[str] = None
    cloid: Optional[str] = None
    filled_units: Optional[Decimal] = None
    strategy_type: StrategyType = StrategyType.MOMENTUM_BREAKOUT
    initial_stop_loss_price: Optional[Decimal] = None
    ratchet_stage: int = 0
    macro_theme: Optional[str] = None
    quote_drift_pct: Optional[float] = None
    total_exec_delay_ms: Optional[int] = None
    partial_tp_taken: bool = False
    initial_position_units: Optional[Decimal] = None
    realized_partial_pnl_usd: Decimal = Decimal("0.0")
    runner_peak_price: Optional[Decimal] = None
    entry_atr_15m: Optional[Decimal] = None
    execution_order_type: str = ExecutionOrderType.TAKER_FALLBACK.value
    risk_regime_mode: str = RiskRegimeMode.BASE.value


class PendingApprovalDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    anomaly: MarketAnomalyDTO
    verification: AIVerificationResultDTO
    order: ApprovedOrderDTO
    created_at_utc: datetime
    expires_at_utc: datetime
    status: str = "PENDING"
    resolution_reason: Optional[str] = None


class BrierTrackingDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    prediction_id: str
    anomaly_id: str
    predicted_prob: float = Field(..., ge=0.0, le=1.0)
    actual_outcome: Optional[int] = Field(None, ge=0, le=1)
    brier_score_component: Optional[float] = None
    recorded_at_utc: datetime


class HyperliquidAssetContextDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    coin: str
    asset_index: int
    sz_decimals: int
    max_leverage: int
    day_ntl_vlm: Decimal
    funding_hourly: float
    open_interest: float
    mark_px: Decimal
    mid_px: Decimal
    oracle_px: Decimal
    prev_day_px: Decimal
    impact_bid_px: Optional[Decimal] = None
    impact_ask_px: Optional[Decimal] = None


class CandleDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    timestamp_open_ms: int
    timestamp_close_ms: int
    symbol: str
    interval: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    num_trades: int = 0


class PolymarketCandidateDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    market_id: str
    question: str
    condition_id: Optional[str] = None
    yes_token_id: str
    no_token_id: str
    yes_price: Decimal
    no_price: Decimal
    midpoint_yes: Decimal
    spread_yes: Decimal
    volume_usd: Decimal
    volume_24h_usd: Decimal = Decimal("0")
    liquidity_usd: Decimal = Decimal("0")
    hours_to_resolution: float
    minimum_tick_size: Decimal = Decimal("0.01")
    neg_risk: bool = False
    best_ask_yes: Optional[Decimal] = None
    best_ask_no: Optional[Decimal] = None
    ask_depth_yes_usd: Optional[Decimal] = None
    ask_depth_no_usd: Optional[Decimal] = None


class CircuitBreakerStateDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    is_active: bool
    reason: str
    consecutive_losses: int
    rolling_24h_pnl_usd: Decimal
    daily_drawdown_pct: float
    triggered_at_utc: Optional[datetime] = None


class BtcMacroRegimeDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: BtcRegimeState = BtcRegimeState.NEUTRAL
    btc_price: Optional[Decimal] = None
    ema20_4h: Optional[Decimal] = None
    ema50_4h: Optional[Decimal] = None
    btc_6h_chg_pct: Optional[float] = None
    btc_24h_chg_pct: Optional[float] = None
    updated_at_utc: Optional[datetime] = None


class HazardBlacklistEntryDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    reason: str
    severity: str = "HIGH"
    created_at_utc: datetime
    expires_at_utc: datetime


class MacroRadarStateDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    macro_bias: MacroBias = MacroBias.NEUTRAL
    volatility_alert: bool = False
    confidence_0_to_1: float = Field(0.5, ge=0.0, le=1.0)
    summary: str = ""
    source_model: str = "DEFAULT"
    updated_at_utc: Optional[datetime] = None


class RiskRegimeProfileDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    mode: RiskRegimeMode = RiskRegimeMode.BASE
    base_risk_pct: Decimal = Decimal("0.015")
    max_portfolio_open_risk_pct: Decimal = Decimal("0.060")
    max_leverage: Decimal = Decimal("2.5")
    drawdown_from_peak_pct: float = 0.0
    reason: str = "NORMAL_BAND"


class EngineCRankEntryDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    coin: str
    composite_score: float
    momentum_score: float
    oi_volume_score: float
    funding_carry_score: float
    return_24h_pct: float
    return_72h_pct: float
    realized_vol_pct: float
    rank: int = 1
