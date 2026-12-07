export interface BtcRegimeOverview {
  state: "SEVERE_BEAR" | "NEUTRAL" | "SEVERE_BULL" | string;
  btc_6h_chg_pct: number | null;
  btc_24h_chg_pct: number | null;
}

export interface AiRadarOverview {
  macro_bias: "RISK_ON" | "NEUTRAL" | "RISK_OFF" | "PANIC" | string;
  volatility_alert: boolean;
  confidence_0_to_1: number;
  blacklist_count: number;
  blacklisted_symbols: string[];
  summary: string;
  updated_at_utc: string | null;
}

export interface SummaryMetrics {
  equity_usd: number;
  starting_equity_usd: number;
  available_margin_usd: number;
  locked_margin_usd: number;
  cumulative_net_pnl_usd: number;
  cumulative_net_pnl_pct: number;
  rolling_24h_pnl_usd: number;
  total_fees_paid_usd: number;
  open_positions_count: number;
  max_concurrent_positions: number;
  total_closed_trades: number;
  wins: number;
  losses: number;
  closed_be_count?: number;
  closed_tp_trail_count?: number;
  closed_tp_runner_count?: number;
  active_runners_count?: number;
  win_rate_pct: number;
  profit_factor: number | null;
  mean_brier_score: number | null;
  ai_calls_24h_used: number;
  ai_calls_24h_cap: number;
  portfolio_open_risk_usd?: number;
  portfolio_max_risk_usd?: number;
  peak_equity_usd?: number;
  risk_regime_mode?: "DEFENSE" | "BASE" | "BEAST_1" | "BEAST_2" | string;
  risk_regime_base_pct?: number;
  btc_regime?: BtcRegimeOverview;
  ai_radar?: AiRadarOverview;
  circuit_breaker_active: boolean;
  circuit_breaker_reason: string;
  circuit_breaker_until_utc: string | null;
  execution_mode: string;
  engine_alive: boolean;
  heartbeat_age_sec: number | null;
  updated_at_utc: string | null;
}

export interface EquityPoint {
  time: number;
  ts_utc: string;
  equity_usd: number;
  pnl_usd: number;
  symbol: string | null;
}

export interface LeaderboardEntry {
  symbol: string;
  venue: string;
  trade_count: number;
  wins: number;
  win_rate_pct: number;
  total_pnl_usd: number;
  avg_r_multiple: number | null;
  avg_mfe_pct: number;
  avg_mae_pct: number;
}

export interface StrategyBreakdownEntry {
  strategy: string;
  venue: string;
  trade_count: number;
  open_count: number;
  wins: number;
  win_rate_pct: number;
  profit_factor: number | null;
  total_pnl_usd: number;
}

export interface Funnel24hMetrics {
  hl_scanned: number;
  hl_passed_gate1: number;
  pm_scanned: number;
  pm_passed_gate1: number;
  pre_gate2_shield_blocked: number;
  gate2_approved: number;
  gate2_vetoed: number;
  trades_opened: number;
}

export interface OpenPositionItem {
  order_id: string;
  anomaly_id: string;
  venue: string;
  symbol: string;
  direction: string;
  strategy: string;
  execution_mode: string;
  entry_price: number;
  stop_loss_price: number;
  initial_stop_loss_price?: number | null;
  take_profit_price: number;
  position_size_usd: number;
  position_size_units: number;
  margin_locked_usd: number;
  leverage: number;
  mfe_pct: number;
  mae_pct: number;
  trailing_be_activated: boolean;
  ratchet_stage?: number;
  partial_tp_taken?: boolean;
  partial_tp_eligible?: boolean;
  realized_partial_pnl_usd?: number;
  runner_peak_price?: number | null;
  execution_order_type?: string;
  risk_regime_mode?: string;
  conviction_tier: string;
  risk_multiplier: number;
  opened_at_utc: string;
}

export interface TransactionItem {
  order_id: string;
  anomaly_id: string;
  venue: string;
  symbol: string;
  strategy: string;
  direction: string;
  status: string;
  execution_mode: string;
  entry_price: number;
  exit_price: number | null;
  stop_loss_price: number;
  take_profit_price: number;
  position_size_usd: number;
  position_size_units: number;
  realized_pnl_usd: number;
  fees_paid_usd: number;
  slippage_est_usd: number;
  mfe_pct: number;
  mae_pct: number;
  close_reason: string | null;
  conviction_tier: string;
  execution_order_type?: string;
  partial_tp_taken?: boolean;
  realized_partial_pnl_usd?: number;
  risk_regime_mode?: string;
  opened_at_utc: string;
  closed_at_utc: string | null;
}

export interface DecisionItem {
  anomaly_id: string;
  ts_utc: string;
  venue: string;
  symbol: string;
  strategy: string;
  direction: string;
  outcome: string;
  ev_r: number | null;
  conviction_tier: string;
  risk_multiplier: number;
  final_confidence_score: number;
  estimated_win_probability: number;
  red_team_veto: boolean;
  ai_latency_ms: number | null;
  summary: string;
  flaws: string[];
  rvol_ratio: number | null;
  vwap_zscore: number | null;
  clv_ratio: number | null;
}

export interface TelemetryEventItem {
  schema_version: string;
  event_id: string;
  ts_utc: string;
  venue: string;
  symbol: string;
  strategy: string;
  stage: string;
  outcome: string;
  direction: string;
  reason: string;
  metrics: Record<string, unknown>;
}

export interface SnapshotResponse {
  schema_version: string;
  generated_at_utc: string;
  db_connected: boolean;
  summary: SummaryMetrics;
  equity_curve: EquityPoint[];
  top_winners: LeaderboardEntry[];
  top_losers: LeaderboardEntry[];
  all_symbols: LeaderboardEntry[];
  strategy_breakdown: StrategyBreakdownEntry[];
  funnel_24h: Funnel24hMetrics;
  open_positions: OpenPositionItem[];
  recent_transactions: TransactionItem[];
  recent_decisions: DecisionItem[];
  recent_events: TelemetryEventItem[];
}

export type StreamConnectionState = "CONNECTED" | "RECONNECTING" | "OFFLINE";

export type MarketFeedStatus =
  | "IDLE"
  | "CONNECTING"
  | "LIVE"
  | "RECONNECTING"
  | "OFFLINE";

export interface LivePriceWireEntry {
  mid: number;
  prev: number;
  session_pct: number;
}

export interface LivePriceEntry extends LivePriceWireEntry {
  flash: "up" | "down" | null;
  updatedAtMs: number;
}

export interface MarketSnapshotMessage {
  type: "market_snapshot";
  ts_utc: string;
  feed_status: MarketFeedStatus;
  watchlist: string[];
  open_symbols: string[];
  prices: Record<string, LivePriceWireEntry>;
}

export interface MarketTickMessage {
  type: "market_tick";
  ts_utc: string;
  feed_status: MarketFeedStatus;
  prices: Record<string, LivePriceWireEntry>;
}

export interface MarketFeedStatusMessage {
  type: "feed_status";
  ts_utc: string;
  feed_status: MarketFeedStatus;
}

export type MarketWsMessage =
  | MarketSnapshotMessage
  | MarketTickMessage
  | MarketFeedStatusMessage;

export interface CandlePoint {
  t: number;
  o: number;
  h: number;
  l: number;
  c: number;
  v: number;
}

export type ChartInterval = "5m" | "15m" | "1h";

export interface PositionCandlesResponse {
  order_id: string;
  venue: string;
  symbol: string;
  direction: string;
  strategy: string;
  chart_mode: "CANDLES" | "BINARY_BRACKET" | string;
  interval: ChartInterval | string;
  cached: boolean;
  entry_price: number;
  stop_loss_price: number;
  initial_stop_loss_price: number;
  take_profit_price: number;
  ratchet_step1_price: number | null;
  ratchet_step2_price: number | null;
  ratchet_step1_trigger_r: number | null;
  ratchet_step2_trigger_r: number | null;
  ratchet_stage: number;
  partial_tp_taken?: boolean;
  partial_tp_eligible?: boolean;
  realized_partial_pnl_usd?: number;
  runner_peak_price?: number | null;
  tp1_partial_price?: number | null;
  execution_order_type?: string;
  opened_at_utc: string;
  candles: CandlePoint[];
}
