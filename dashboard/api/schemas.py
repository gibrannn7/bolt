from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field


class HealthResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    schema_version: str = "1.0"
    db_connected: bool
    read_only_enforced: bool = True
    engine_alive: bool
    heartbeat_age_sec: Optional[int] = None
    heartbeat_ts_utc: Optional[str] = None
    auth_required: bool = False


class CircuitBreakerOverview(BaseModel):
    model_config = ConfigDict(frozen=True)

    active: bool = False
    reason: Optional[str] = None
    resume_at_utc: Optional[str] = None


class BtcRegimeOverview(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: str = "NEUTRAL"
    btc_6h_chg_pct: Optional[float] = None
    btc_24h_chg_pct: Optional[float] = None


class AiRadarOverview(BaseModel):
    model_config = ConfigDict(frozen=True)

    macro_bias: str = "NEUTRAL"
    volatility_alert: bool = False
    confidence_0_to_1: float = 0.5
    blacklist_count: int = 0
    blacklisted_symbols: List[str] = Field(default_factory=list)
    summary: str = ""
    updated_at_utc: Optional[str] = None


class SummaryMetrics(BaseModel):
    model_config = ConfigDict(frozen=True)

    equity_usd: float
    starting_equity_usd: float
    available_margin_usd: float
    locked_margin_usd: float
    cumulative_net_pnl_usd: float
    cumulative_net_pnl_pct: float
    rolling_24h_pnl_usd: float
    total_fees_paid_usd: float
    open_positions_count: int
    max_concurrent_positions: int
    total_closed_trades: int
    wins: int
    losses: int
    closed_be_count: int = 0
    closed_tp_trail_count: int = 0
    closed_tp_runner_count: int = 0
    active_runners_count: int = 0
    win_rate_pct: float
    profit_factor: Optional[float] = None
    mean_brier_score: Optional[float] = None
    ai_calls_24h_used: int
    ai_calls_24h_cap: int
    portfolio_open_risk_usd: float = 0.0
    portfolio_max_risk_usd: float = 6.0
    peak_equity_usd: float = 100.0
    risk_regime_mode: str = "BASE"
    risk_regime_base_pct: float = 1.5
    btc_regime: BtcRegimeOverview = Field(default_factory=BtcRegimeOverview)
    ai_radar: AiRadarOverview = Field(default_factory=AiRadarOverview)
    circuit_breaker_active: bool
    circuit_breaker_reason: str = ""
    circuit_breaker_until_utc: Optional[str] = None
    execution_mode: str = "PAPER"
    engine_alive: bool = False
    heartbeat_age_sec: Optional[int] = None
    updated_at_utc: Optional[str] = None


class EquityPoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    time: int
    ts_utc: str
    equity_usd: float
    pnl_usd: float = 0.0
    symbol: Optional[str] = None


class LeaderboardEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    venue: str
    trade_count: int
    wins: int
    win_rate_pct: float
    total_pnl_usd: float
    avg_r_multiple: Optional[float] = None
    avg_mfe_pct: float = 0.0
    avg_mae_pct: float = 0.0


class StrategyBreakdownEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    strategy: str
    venue: str
    trade_count: int
    open_count: int
    wins: int
    win_rate_pct: float
    profit_factor: Optional[float] = None
    total_pnl_usd: float


class Funnel24hMetrics(BaseModel):
    model_config = ConfigDict(frozen=True)

    hl_scanned: int = 0
    hl_passed_gate1: int = 0
    pm_scanned: int = 0
    pm_passed_gate1: int = 0
    pre_gate2_shield_blocked: int = 0
    gate2_approved: int = 0
    gate2_vetoed: int = 0
    trades_opened: int = 0


class OpenPositionItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    anomaly_id: str
    venue: str
    symbol: str
    direction: str
    strategy: str
    execution_mode: str
    entry_price: float
    stop_loss_price: float
    initial_stop_loss_price: Optional[float] = None
    take_profit_price: float
    position_size_usd: float
    position_size_units: float
    margin_locked_usd: float
    leverage: float
    mfe_pct: float
    mae_pct: float
    trailing_be_activated: bool
    ratchet_stage: int = 0
    partial_tp_taken: bool = False
    partial_tp_eligible: bool = False
    realized_partial_pnl_usd: float = 0.0
    runner_peak_price: Optional[float] = None
    execution_order_type: str = "TAKER_FALLBACK"
    risk_regime_mode: str = "BASE"
    conviction_tier: str = "TIER_2_FULL"
    risk_multiplier: float = 1.0
    opened_at_utc: str


class TransactionItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    anomaly_id: str
    venue: str
    symbol: str
    strategy: str
    direction: str
    status: str
    execution_mode: str
    entry_price: float
    exit_price: Optional[float] = None
    stop_loss_price: float
    take_profit_price: float
    position_size_usd: float
    position_size_units: float
    realized_pnl_usd: float
    fees_paid_usd: float
    slippage_est_usd: float
    mfe_pct: float
    mae_pct: float
    close_reason: Optional[str] = None
    conviction_tier: str = "NONE"
    execution_order_type: str = "TAKER_FALLBACK"
    partial_tp_taken: bool = False
    realized_partial_pnl_usd: float = 0.0
    risk_regime_mode: str = "BASE"
    opened_at_utc: str
    closed_at_utc: Optional[str] = None


class DecisionItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    anomaly_id: str
    ts_utc: str
    venue: str
    symbol: str
    strategy: str
    direction: str
    outcome: str
    ev_r: Optional[float] = None
    conviction_tier: str = "NONE"
    risk_multiplier: float = 0.0
    final_confidence_score: int = 0
    estimated_win_probability: float = 0.0
    red_team_veto: bool = False
    ai_latency_ms: Optional[int] = None
    summary: str = ""
    flaws: List[str] = Field(default_factory=list)
    rvol_ratio: Optional[float] = None
    vwap_zscore: Optional[float] = None
    clv_ratio: Optional[float] = None


class TelemetryEventItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: str = "1.0"
    event_id: str
    ts_utc: str
    venue: str
    symbol: str
    strategy: str
    stage: str
    outcome: str
    direction: str = "NONE"
    reason: str = ""
    metrics: Dict[str, Any] = Field(default_factory=dict)


class SnapshotResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: str = "1.0"
    generated_at_utc: str
    db_connected: bool
    summary: SummaryMetrics
    equity_curve: List[EquityPoint]
    top_winners: List[LeaderboardEntry]
    top_losers: List[LeaderboardEntry]
    all_symbols: List[LeaderboardEntry]
    strategy_breakdown: List[StrategyBreakdownEntry]
    funnel_24h: Funnel24hMetrics
    open_positions: List[OpenPositionItem]
    recent_transactions: List[TransactionItem]
    recent_decisions: List[DecisionItem]
    recent_events: List[TelemetryEventItem]


class OverviewResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: str = "1.0"
    generated_at_utc: str
    db_connected: bool
    circuit_breaker: CircuitBreakerOverview
    btc_regime: BtcRegimeOverview
    ai_radar: AiRadarOverview = Field(default_factory=AiRadarOverview)
    risk_regime_mode: str = "BASE"
    risk_regime_base_pct: float = 1.5
    portfolio_open_risk_usd: float
    portfolio_max_risk_usd: float
    closed_be_count: int
    closed_tp_trail_count: int
    closed_tp_runner_count: int = 0
    active_runners_count: int = 0
    wins: int
    losses: int
    total_closed_trades: int
    win_rate_pct: float
    equity_usd: float
    peak_equity_usd: float = 100.0
    ai_calls_24h_used: int = 0
    ai_calls_used_24h: int = 0
    ai_calls_24h_cap: int = 30


class CandlePoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    t: int
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0


class PositionCandlesResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    venue: str
    symbol: str
    direction: str
    strategy: str
    chart_mode: str = "CANDLES"
    interval: str = "15m"
    cached: bool = False
    entry_price: float
    stop_loss_price: float
    initial_stop_loss_price: float
    take_profit_price: float
    ratchet_step1_price: Optional[float] = None
    ratchet_step2_price: Optional[float] = None
    ratchet_step1_trigger_r: Optional[float] = None
    ratchet_step2_trigger_r: Optional[float] = None
    ratchet_stage: int = 0
    partial_tp_taken: bool = False
    partial_tp_eligible: bool = False
    realized_partial_pnl_usd: float = 0.0
    runner_peak_price: Optional[float] = None
    tp1_partial_price: Optional[float] = None
    execution_order_type: str = "TAKER_FALLBACK"
    opened_at_utc: str
    candles: List[CandlePoint] = Field(default_factory=list)
