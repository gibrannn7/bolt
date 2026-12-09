import logging
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from typing import Any, Callable, Coroutine, Optional, Sequence, Tuple

from src.domain.dtos import (
    AIVerificationResultDTO,
    ApprovedOrderDTO,
    BtcMacroRegimeDTO,
    CircuitBreakerStateDTO,
    MacroRadarStateDTO,
    MarketAnomalyDTO,
    RiskRegimeProfileDTO,
    RiskStateDTO,
    TradeRecordDTO,
)
from src.domain.enums import (
    BtcRegimeState,
    MacroBias,
    OrderStatus,
    RiskRegimeMode,
    SignalDirection,
    StrategyType,
    VenueType,
)
from src.domain.interfaces import (
    AccountLedgerRepositoryProtocol,
    BrierRepositoryProtocol,
    RiskStateRepositoryProtocol,
    TelemetryEventBusProtocol,
    TradeRepositoryProtocol,
)
from src.domain.precision import (
    hyperliquid_size_quantum,
    infer_sz_decimals_from_step,
    round_hyperliquid_price,
    round_polymarket_price,
)
from src.use_cases.gate2_ai_verifier import Gate2AIVerifier

logger = logging.getLogger(__name__)

_THEME_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("BTC", re.compile(r"(?i)\b(?:bitcoin|btc)\b")),
    ("ETH", re.compile(r"(?i)\b(?:ethereum|ether|eth)\b")),
    ("SOL", re.compile(r"(?i)\b(?:solana|sol)\b")),
    ("XRP", re.compile(r"(?i)\b(?:ripple|xrp)\b")),
    ("DOGE", re.compile(r"(?i)\b(?:dogecoin|doge)\b")),
    (
        "MACRO_FED",
        re.compile(
            r"(?i)\b(?:fed|fomc|federal\s+reserve|powell|interest\s+rate|rate\s+cut|"
            r"rate\s+hike|cpi|ppi|inflation|nonfarm|payroll|gdp|recession|treasury)\b"
        ),
    ),
    ("CRYPTO_REG", re.compile(r"(?i)\b(?:sec|spot\s+etf|crypto\s+etf)\b")),
)
_PM_BEARISH_QUESTION_RE = re.compile(
    r"(?i)\b(?:dip|drop|fall|below|under|crash|lower|decline|recession|lose|reject|fail)\b"
)
_CRYPTO_BETA_THEMES = frozenset({"BTC", "ETH", "SOL", "XRP", "DOGE", "CRYPTO_REG"})


def extract_macro_theme(
    venue: VenueType,
    symbol_or_market_id: str,
    question: str = "",
) -> str:
    """Extracts a normalized cross-venue macro theme key (e.g., BTC, ETH, SOL, MACRO_FED)."""
    if venue == VenueType.HYPERLIQUID:
        return symbol_or_market_id.strip().upper()
    text = f"{question} {symbol_or_market_id}".strip()
    for theme_key, pattern in _THEME_PATTERNS:
        if pattern.search(text):
            return theme_key
    return f"PM:{symbol_or_market_id.strip().upper()}"


def infer_macro_direction(
    venue: VenueType,
    direction: SignalDirection,
    question: str = "",
) -> str:
    """Maps venue + direction (+ Polymarket question polarity) to 'BULL', 'BEAR', or 'NEUTRAL'."""
    if venue == VenueType.HYPERLIQUID:
        if direction == SignalDirection.LONG:
            return "BULL"
        if direction == SignalDirection.SHORT:
            return "BEAR"
        return "NEUTRAL"
    is_bearish_q = bool(_PM_BEARISH_QUESTION_RE.search(question or ""))
    if direction == SignalDirection.BUY_YES:
        return "BEAR" if is_bearish_q else "BULL"
    if direction == SignalDirection.BUY_NO:
        return "BULL" if is_bearish_q else "BEAR"
    return "NEUTRAL"


def is_crypto_beta_theme(venue: VenueType, macro_theme: str) -> bool:
    if venue == VenueType.HYPERLIQUID:
        return True
    return macro_theme in _CRYPTO_BETA_THEMES


class Gate3RiskEngine:
    """
    Gate 3 Pure Python Mathematical Risk Engine & Persistent Automated Circuit Breaker (BOLT v2.2):
    - Universal Volatility-Adjusted Risk Cap across HL & PM:
      TIER_1_HALF = 1.00% equity, TIER_2_FULL = 1.50% equity,
      TIER_3_HIGH = 1.50% (1.00x) locked -> auto-unlocks 1.875% (1.25x) when
      closed_trades >= 20 AND rolling_mean_brier_score < 0.22.
    - Hyperliquid Volatility Cliff Guard (`HL_MAX_SL_DISTANCE_PCT = 4.0%`).
    - Portfolio Total Open-Risk Cap (`MAX_PORTFOLIO_OPEN_RISK_PCT = 4.5%`) with partial
      down-scaling down to `0.75%` remaining risk room.
    - Cross-Venue Macro Theme Correlation Lock (max 1 PM per theme; max 2 concurrent
      same-direction macro/crypto bets across HL + PM).
    - Polymarket Institutional Guardrails (`PM_MAX_ENTRY_PRICE = 0.58`, `PM_MIN_RR_RATIO = 0.45`,
      wide binary SL preserved with risk-capped stake `<= 3%` equity).
    - Stepped Ratchet SL (Engine A: 1.25R->+0.10R, 1.60R->+0.80R; Engine B: 1.00R->+0.10R, 1.35R->+0.65R).
    - Post-Gate-2 Live Re-Quote Max-Chase Guard (`min(0.30R, 0.60%)` HL; `3c` PM).
    """

    RISK_PER_TRADE_PCT: Decimal = Decimal("0.015")
    TIER_1_RISK_PCT: Decimal = Decimal("0.010")
    TIER_2_RISK_PCT: Decimal = Decimal("0.015")
    TIER_3_UNLOCKED_RISK_PCT: Decimal = Decimal("0.01875")
    MAX_FLOOR_SCALED_RISK_PCT: Decimal = Decimal("0.01875")
    MAX_SINGLE_TRADE_RISK_PCT: Decimal = Decimal("0.0275")
    MAX_MARGIN_ALLOCATION_PER_TRADE_PCT: Decimal = Decimal("0.35")
    MAX_CONCURRENT_OPEN_POSITIONS: int = 5
    DEFAULT_MAX_SAME_DIRECTION_POSITIONS: int = 3
    DEFAULT_HL_MIN_SL_DISTANCE_PCT: Decimal = Decimal("0.005")
    DEFAULT_HL_MAX_SL_DISTANCE_PCT: Decimal = Decimal("0.040")
    DEFAULT_ENGINE_C_MAX_SL_DISTANCE_PCT: Decimal = Decimal("0.035")
    DEFAULT_MAX_PORTFOLIO_OPEN_RISK_PCT: Decimal = Decimal("0.060")
    DEFAULT_PARTIAL_TP_MIN_NOTIONAL_USD: Decimal = Decimal("24.00")
    DEFAULT_RUNNER_ATR_MULTIPLIER: Decimal = Decimal("1.2")
    RUNNER_TIGHT_ATR_MULTIPLIER: Decimal = Decimal("1.1")
    RUNNER_TIGHT_TRIGGER_R: Decimal = Decimal("4.0")
    RUNNER_EXHAUSTION_ATR_MULTIPLIER: Decimal = Decimal("0.75")
    RUNNER_EXHAUSTION_TRIGGER_R: Decimal = Decimal("2.0")
    RUNNER_FLOOR_LOCK_R: Decimal = Decimal("0.30")
    PARTIAL_TP1_TRIGGER_R: Decimal = Decimal("1.00")
    PARTIAL_TP1_FRACTION: Decimal = Decimal("0.50")
    PARTIAL_STAGE1_TRIGGER_R: Decimal = Decimal("0.95")
    PARTIAL_STAGE1_LOCK_R: Decimal = Decimal("0.10")
    DEFAULT_RADAR_COUNTER_BIAS_MIN_SCORE: Decimal = Decimal("92")
    DEFAULT_SYMBOL_SL_COOLDOWN_HOURS: int = 6
    TP_SL_RATIO_SMALL_NOTIONAL: Decimal = Decimal("2.2")
    MIN_PARTIAL_RISK_BUDGET_PCT: Decimal = Decimal("0.0075")
    ATR_STOP_MULTIPLIER: Decimal = Decimal("2.4")
    TP_SL_RATIO: Decimal = Decimal("2.0")
    TP_SL_RATIO_MEAN_REV: Decimal = Decimal("1.6")
    TP_R_MULTIPLIER: Decimal = Decimal("2.0")
    TRAILING_BE_MULTIPLIER: Decimal = Decimal("1.25")
    TRAILING_BE_MULTIPLIER_MEAN_REV: Decimal = Decimal("1.00")
    RATCHET_STEP1_LOCK_R: Decimal = Decimal("0.10")
    RATCHET_STEP2_TRIGGER_R: Decimal = Decimal("1.60")
    RATCHET_STEP2_LOCK_R: Decimal = Decimal("0.80")
    RATCHET_STEP2_TRIGGER_R_MEAN_REV: Decimal = Decimal("1.35")
    RATCHET_STEP2_LOCK_R_MEAN_REV: Decimal = Decimal("0.65")
    TRAILING_BE_SLIPPAGE_BUFFER: Decimal = Decimal("0.0004")
    BREAKEVEN_SCRATCH_TOLERANCE_PCT: Decimal = Decimal("0.002")
    MAX_LEVERAGE_MULTIPLIER: Decimal = Decimal("2.5")

    MIN_POLYMARKET_EDGE: float = 0.06
    MAX_PM_ARB_COMBINED_ASK: Decimal = Decimal("0.985")
    KELLY_FRACTION: Decimal = Decimal("0.25")
    MAX_POLYMARKET_BANKROLL_PCT: Decimal = Decimal("0.05")
    MAX_POLYMARKET_EVENT_STAKE_PCT: Decimal = Decimal("0.03")
    DEFAULT_PM_MAX_ENTRY_PRICE: Decimal = Decimal("0.58")
    DEFAULT_PM_MIN_RR_RATIO: Decimal = Decimal("0.45")
    POLYMARKET_MIN_ORDER_USD: Decimal = Decimal("1.00")
    DEFAULT_MAX_CHASE_DRIFT_R: Decimal = Decimal("0.30")
    DEFAULT_MAX_CHASE_DRIFT_PCT: Decimal = Decimal("0.006")
    DEFAULT_PM_MAX_CHASE_CENTS: Decimal = Decimal("0.03")
    DEFAULT_TIER3_BRIER_UNLOCK: float = 0.22
    DEFAULT_TIER3_MIN_TRADES_UNLOCK: int = 20

    MAX_CONSECUTIVE_LOSSES: int = 3
    MAX_DAILY_DRAWDOWN_PCT: float = -0.08
    LOCKOUT_DURATION_HOURS: int = 8

    def __init__(
        self,
        trade_repo: Optional[TradeRepositoryProtocol] = None,
        ledger_repo: Optional[AccountLedgerRepositoryProtocol] = None,
        risk_state_repo: Optional[RiskStateRepositoryProtocol] = None,
        brier_repo: Optional[BrierRepositoryProtocol] = None,
        starting_daily_equity_usd: Decimal = Decimal("100.00"),
        hl_min_order_usd: Decimal = Decimal("10.00"),
        polymarket_min_shares: Decimal = Decimal("5.0"),
        polymarket_min_edge: Optional[float | Decimal] = None,
        max_margin_allocation_per_trade_pct: Decimal = Decimal("0.35"),
        max_concurrent_open_positions: int = 5,
        hyperliquid_allocation_pct: Decimal = Decimal("0.70"),
        polymarket_allocation_pct: Decimal = Decimal("0.30"),
        hl_sl_atr_multiplier: Optional[Decimal] = None,
        hl_min_sl_distance_pct: Optional[Decimal] = None,
        hl_max_sl_distance_pct: Optional[Decimal] = None,
        max_portfolio_open_risk_pct: Optional[Decimal] = None,
        pm_max_entry_price: Optional[Decimal] = None,
        pm_min_rr_ratio: Optional[Decimal] = None,
        max_chase_drift_r: Optional[Decimal] = None,
        max_chase_drift_pct: Optional[Decimal] = None,
        tier3_brier_unlock_threshold: Optional[float] = None,
        tier3_min_trades_unlock: Optional[int] = None,
        tp_sl_ratio: Optional[Decimal] = None,
        tp_sl_ratio_mean_rev: Optional[Decimal] = None,
        trailing_be_multiplier: Optional[Decimal] = None,
        trailing_be_multiplier_mean_rev: Optional[Decimal] = None,
        partial_tp_min_notional_usd: Optional[Decimal] = None,
        ratchet_be_trigger_r: Optional[Decimal] = None,
        ratchet_be_lock_r: Optional[Decimal] = None,
        partial_tp1_trigger_r: Optional[Decimal] = None,
        partial_tp1_fraction: Optional[Decimal] = None,
        runner_floor_lock_r: Optional[Decimal] = None,
        runner_atr_multiplier: Optional[Decimal] = None,
        runner_exhaustion_atr_multiplier: Optional[Decimal] = None,
        radar_counter_bias_min_score: Optional[Decimal] = None,
        symbol_sl_cooldown_hours: Optional[int] = None,
        circuit_breaker_hours: Optional[int] = None,
        max_daily_drawdown_pct: Optional[Decimal | float] = None,
        max_same_direction_positions: Optional[int] = None,
        max_daily_new_trades: Optional[int] = None,
        enable_polymarket: Optional[bool] = None,
        on_emergency_halt: Optional[
            Callable[[datetime, str], Coroutine[Any, Any, int]]
        ] = None,
        telemetry_bus: Optional[TelemetryEventBusProtocol] = None,
    ) -> None:
        self._trade_repo = trade_repo
        self._ledger_repo = ledger_repo
        self._brier_repo = brier_repo
        self._telemetry_bus = telemetry_bus
        self._risk_state_repo = risk_state_repo
        self._starting_daily_equity_usd = starting_daily_equity_usd
        self._hl_min_order_usd = hl_min_order_usd
        self._polymarket_min_shares = polymarket_min_shares
        self._polymarket_min_edge = (
            float(polymarket_min_edge)
            if polymarket_min_edge is not None
            else self.MIN_POLYMARKET_EDGE
        )
        self._max_margin_allocation_per_trade_pct = max_margin_allocation_per_trade_pct
        self._max_concurrent_open_positions = max_concurrent_open_positions
        self._enable_polymarket = enable_polymarket
        self._hyperliquid_allocation_pct = (
            Decimal("1.00")
            if enable_polymarket is False
            else hyperliquid_allocation_pct
        )
        self._polymarket_allocation_pct = (
            Decimal("0.00")
            if enable_polymarket is False
            else polymarket_allocation_pct
        )
        self._hl_sl_atr_multiplier = (
            hl_sl_atr_multiplier
            if hl_sl_atr_multiplier is not None
            else self.ATR_STOP_MULTIPLIER
        )
        self._hl_min_sl_distance_pct = (
            hl_min_sl_distance_pct
            if hl_min_sl_distance_pct is not None
            else self.DEFAULT_HL_MIN_SL_DISTANCE_PCT
        )
        self._hl_max_sl_distance_pct = (
            hl_max_sl_distance_pct
            if hl_max_sl_distance_pct is not None
            else self.DEFAULT_HL_MAX_SL_DISTANCE_PCT
        )
        self._max_portfolio_open_risk_pct = (
            max_portfolio_open_risk_pct
            if max_portfolio_open_risk_pct is not None
            else self.DEFAULT_MAX_PORTFOLIO_OPEN_RISK_PCT
        )
        self._partial_tp_min_notional_usd = (
            partial_tp_min_notional_usd
            if partial_tp_min_notional_usd is not None
            else self.DEFAULT_PARTIAL_TP_MIN_NOTIONAL_USD
        )
        self._ratchet_be_trigger_r = (
            ratchet_be_trigger_r
            if ratchet_be_trigger_r is not None
            else self.PARTIAL_STAGE1_TRIGGER_R
        )
        self._ratchet_be_lock_r = (
            ratchet_be_lock_r
            if ratchet_be_lock_r is not None
            else self.PARTIAL_STAGE1_LOCK_R
        )
        self._partial_tp1_trigger_r = (
            partial_tp1_trigger_r
            if partial_tp1_trigger_r is not None
            else self.PARTIAL_TP1_TRIGGER_R
        )
        self._partial_tp1_fraction = (
            partial_tp1_fraction
            if partial_tp1_fraction is not None
            else self.PARTIAL_TP1_FRACTION
        )
        self._runner_floor_lock_r = (
            runner_floor_lock_r
            if runner_floor_lock_r is not None
            else self.RUNNER_FLOOR_LOCK_R
        )
        self._runner_atr_multiplier = (
            runner_atr_multiplier
            if runner_atr_multiplier is not None
            else self.DEFAULT_RUNNER_ATR_MULTIPLIER
        )
        self._runner_exhaustion_atr_multiplier = (
            runner_exhaustion_atr_multiplier
            if runner_exhaustion_atr_multiplier is not None
            else self.RUNNER_EXHAUSTION_ATR_MULTIPLIER
        )
        self._radar_counter_bias_min_score = (
            radar_counter_bias_min_score
            if radar_counter_bias_min_score is not None
            else self.DEFAULT_RADAR_COUNTER_BIAS_MIN_SCORE
        )
        self._symbol_sl_cooldown_hours = (
            max(0, int(symbol_sl_cooldown_hours))
            if symbol_sl_cooldown_hours is not None
            else self.DEFAULT_SYMBOL_SL_COOLDOWN_HOURS
        )
        self._lockout_duration_hours = (
            int(circuit_breaker_hours)
            if circuit_breaker_hours is not None
            else self.LOCKOUT_DURATION_HOURS
        )
        if max_daily_drawdown_pct is not None:
            dd_val = float(max_daily_drawdown_pct)
            self._max_daily_drawdown_pct = -abs(dd_val)
        else:
            self._max_daily_drawdown_pct = self.MAX_DAILY_DRAWDOWN_PCT
        self._max_same_direction_positions = (
            int(max_same_direction_positions)
            if max_same_direction_positions is not None
            else self.DEFAULT_MAX_SAME_DIRECTION_POSITIONS
        )
        self._max_daily_new_trades: Optional[int] = (
            max(1, int(max_daily_new_trades))
            if max_daily_new_trades is not None
            else None
        )
        self._explicit_portfolio_risk_cap = max_portfolio_open_risk_pct is not None
        self._pm_max_entry_price = (
            pm_max_entry_price
            if pm_max_entry_price is not None
            else self.DEFAULT_PM_MAX_ENTRY_PRICE
        )
        self._pm_min_rr_ratio = (
            pm_min_rr_ratio
            if pm_min_rr_ratio is not None
            else self.DEFAULT_PM_MIN_RR_RATIO
        )
        self._max_chase_drift_r = (
            max_chase_drift_r
            if max_chase_drift_r is not None
            else self.DEFAULT_MAX_CHASE_DRIFT_R
        )
        self._max_chase_drift_pct = (
            max_chase_drift_pct
            if max_chase_drift_pct is not None
            else self.DEFAULT_MAX_CHASE_DRIFT_PCT
        )
        self._tier3_brier_unlock_threshold = (
            float(tier3_brier_unlock_threshold)
            if tier3_brier_unlock_threshold is not None
            else self.DEFAULT_TIER3_BRIER_UNLOCK
        )
        self._tier3_min_trades_unlock = (
            int(tier3_min_trades_unlock)
            if tier3_min_trades_unlock is not None
            else self.DEFAULT_TIER3_MIN_TRADES_UNLOCK
        )
        self._tp_sl_ratio = (
            tp_sl_ratio if tp_sl_ratio is not None else self.TP_SL_RATIO
        )
        self._tp_sl_ratio_mean_rev = (
            tp_sl_ratio_mean_rev
            if tp_sl_ratio_mean_rev is not None
            else self.TP_SL_RATIO_MEAN_REV
        )
        self._trailing_be_multiplier = (
            trailing_be_multiplier
            if trailing_be_multiplier is not None
            else self.TRAILING_BE_MULTIPLIER
        )
        self._trailing_be_multiplier_mean_rev = (
            trailing_be_multiplier_mean_rev
            if trailing_be_multiplier_mean_rev is not None
            else self.TRAILING_BE_MULTIPLIER_MEAN_REV
        )
        self._on_emergency_halt = on_emergency_halt
        self.last_rejection_code: str = ""
        self.last_rejection_reason: str = ""

        # Fallback in-memory state when no risk_state_repo is injected (e.g. pure unit tests)
        self._memory_state: RiskStateDTO = RiskStateDTO(
            circuit_breaker_until_utc=None,
            circuit_breaker_reason="",
            last_loss_streak_closed_at_utc=None,
            daily_equity_anchor_usd=starting_daily_equity_usd,
            daily_equity_anchor_date_utc="",
            updated_at_utc=datetime.now(timezone.utc),
        )

    def set_emergency_halt_handler(
        self,
        handler: Optional[Callable[[datetime, str], Coroutine[Any, Any, int]]],
    ) -> None:
        self._on_emergency_halt = handler

    def _reject(self, code: str, reason: str) -> None:
        self.last_rejection_code = code
        self.last_rejection_reason = reason

    def is_tier3_unlocked(
        self,
        closed_trades_count: int = 0,
        rolling_mean_brier: Optional[float] = None,
    ) -> bool:
        """
        BOLT v2.2 Self-Calibrating TIER_3_HIGH Unlock:
        Unlocks 1.25x (1.875% equity risk) ONLY when `closed_trades >= 20`
        AND `rolling_mean_brier < 0.22`; otherwise capped at 1.00x (1.50%).
        """
        return (
            int(closed_trades_count) >= self._tier3_min_trades_unlock
            and rolling_mean_brier is not None
            and math.isfinite(rolling_mean_brier)
            and float(rolling_mean_brier) < self._tier3_brier_unlock_threshold
        )

    def resolve_tier_risk_pct(
        self,
        conviction_tier: str,
        risk_multiplier: Decimal,
        closed_trades_count: int = 0,
        rolling_mean_brier: Optional[float] = None,
    ) -> Tuple[Decimal, Decimal]:
        """
        Returns `(tier_risk_pct, effective_multiplier_vs_tier2)`:
        - TIER_1_HALF -> 1.00% equity (0.667x of Tier 2)
        - TIER_2_FULL -> 1.50% equity (1.00x)
        - TIER_3_HIGH -> 1.50% (1.00x) locked; 1.875% (1.25x) once Brier < 0.22 & N >= 20
        - NONE / <= 0 -> 0.00%
        """
        if not risk_multiplier.is_finite() or risk_multiplier <= Decimal("0"):
            return Decimal("0"), Decimal("0")
        tier = (conviction_tier or "").strip().upper()
        if tier == "NONE":
            return Decimal("0"), Decimal("0")
        if tier == "TIER_1_HALF":
            return self.TIER_1_RISK_PCT, Decimal("0.50")
        if tier == "TIER_3_HIGH":
            if self.is_tier3_unlocked(closed_trades_count, rolling_mean_brier):
                return self.TIER_3_UNLOCKED_RISK_PCT, Decimal("1.25")
            return self.TIER_2_RISK_PCT, Decimal("1.00")
        if tier == "TIER_2_FULL":
            return self.TIER_2_RISK_PCT, Decimal("1.00")
        scaled = min(self.TIER_3_UNLOCKED_RISK_PCT, self.TIER_2_RISK_PCT * risk_multiplier)
        return scaled, risk_multiplier

    @staticmethod
    def compute_open_portfolio_risk_usd(
        open_trades: Sequence[TradeRecordDTO],
    ) -> Decimal:
        """
        Computes total worst-case dollar stop-loss exposure across all currently open positions.
        Positions whose SL has already ratcheted to breakeven or profit contribute $0.00 risk.
        """
        total_risk = Decimal("0.000000")
        for trade in open_trades:
            units = (
                trade.filled_units
                if trade.filled_units is not None and trade.filled_units > Decimal("0")
                else trade.position_size_units
            )
            if units <= Decimal("0"):
                continue
            if trade.direction in (
                SignalDirection.LONG,
                SignalDirection.BUY_YES,
                SignalDirection.BUY_NO,
            ):
                dist = max(Decimal("0"), trade.entry_price - trade.stop_loss_price)
            elif trade.direction == SignalDirection.SHORT:
                dist = max(Decimal("0"), trade.stop_loss_price - trade.entry_price)
            else:
                dist = Decimal("0")
            total_risk += dist * units
        return total_risk

    @classmethod
    def resolve_risk_regime_profile(
        cls,
        current_equity_usd: Decimal,
        starting_equity_usd: Decimal,
        peak_equity_usd: Optional[Decimal] = None,
        consecutive_losses: int = 0,
        post_cb_defense: bool = False,
    ) -> RiskRegimeProfileDTO:
        """
        BOLT v3.0 Anti-Martingale House-Money Risk Scaling:
        - DEFENSE (`equity < starting * 0.95` OR `dd_from_peak >= 6.0%` OR `consecutive_losses >= 2`
          OR recovering from circuit breaker): 1.00% base risk, 4.0% max portfolio risk, 2.0x max lev.
        - BEAST_2 (`equity > starting * 1.15` AND `dd_from_peak < 3.0%` AND `consecutive_losses == 0`):
          2.50% base risk, 8.5% max portfolio risk, 3.5x max lev.
        - BEAST_1 (`equity > starting * 1.05` AND `dd_from_peak < 4.0%` AND `consecutive_losses == 0`):
          2.00% base risk, 7.5% max portfolio risk, 3.0x max lev.
        - BASE (normal operating band): 1.50% base risk, 6.0% max portfolio risk, 2.5x max lev.
        """
        start_eq = (
            starting_equity_usd
            if starting_equity_usd.is_finite() and starting_equity_usd > Decimal("0")
            else Decimal("100.00")
        )
        cur_eq = (
            current_equity_usd
            if current_equity_usd.is_finite() and current_equity_usd > Decimal("0")
            else start_eq
        )
        eff_peak = max(
            peak_equity_usd if (peak_equity_usd is not None and peak_equity_usd.is_finite()) else cur_eq,
            start_eq,
            cur_eq,
        )
        dd_from_peak = float((eff_peak - cur_eq) / eff_peak) if eff_peak > Decimal("0") else 0.0
        dd_from_peak = max(0.0, dd_from_peak)
        loss_streak = max(0, int(consecutive_losses))

        if (
            post_cb_defense
            or cur_eq < (start_eq * Decimal("0.95"))
            or dd_from_peak >= 0.06
            or loss_streak >= 2
        ):
            reason = (
                "POST_CB_RECOVERY"
                if post_cb_defense
                else (
                    f"DD_FROM_PEAK_{dd_from_peak * 100.0:.1f}%"
                    if dd_from_peak >= 0.06
                    else (
                        f"LOSS_STREAK_{loss_streak}"
                        if loss_streak >= 2
                        else "EQUITY_BELOW_95PCT_START"
                    )
                )
            )
            return RiskRegimeProfileDTO(
                mode=RiskRegimeMode.DEFENSE,
                base_risk_pct=Decimal("0.0100"),
                max_portfolio_open_risk_pct=Decimal("0.040"),
                max_leverage=Decimal("2.0"),
                drawdown_from_peak_pct=round(dd_from_peak * 100.0, 2),
                reason=reason,
            )

        if (
            cur_eq > (start_eq * Decimal("1.15"))
            and dd_from_peak < 0.03
            and loss_streak == 0
        ):
            return RiskRegimeProfileDTO(
                mode=RiskRegimeMode.BEAST_2,
                base_risk_pct=Decimal("0.0250"),
                max_portfolio_open_risk_pct=Decimal("0.085"),
                max_leverage=Decimal("3.5"),
                drawdown_from_peak_pct=round(dd_from_peak * 100.0, 2),
                reason="HOUSE_MONEY_GT_15PCT",
            )

        if (
            cur_eq > (start_eq * Decimal("1.05"))
            and dd_from_peak < 0.04
            and loss_streak == 0
        ):
            return RiskRegimeProfileDTO(
                mode=RiskRegimeMode.BEAST_1,
                base_risk_pct=Decimal("0.0200"),
                max_portfolio_open_risk_pct=Decimal("0.075"),
                max_leverage=Decimal("3.0"),
                drawdown_from_peak_pct=round(dd_from_peak * 100.0, 2),
                reason="HOUSE_MONEY_GT_5PCT",
            )

        return RiskRegimeProfileDTO(
            mode=RiskRegimeMode.BASE,
            base_risk_pct=Decimal("0.0150"),
            max_portfolio_open_risk_pct=Decimal("0.060"),
            max_leverage=Decimal("2.5"),
            drawdown_from_peak_pct=round(dd_from_peak * 100.0, 2),
            reason="NORMAL_BAND",
        )

    @staticmethod
    def compute_quant_score_multiplier(quant_composite_score: Decimal) -> Decimal:
        """
        Quant Score Fine-Multiplier:
        - `score >= 85` -> `1.15x`
        - `75 <= score < 85` -> `1.00x`
        - `65 <= score < 75` -> `0.85x`
        """
        if quant_composite_score >= Decimal("85"):
            return Decimal("1.15")
        if quant_composite_score >= Decimal("75"):
            return Decimal("1.00")
        return Decimal("0.85")

    @staticmethod
    def check_macro_correlation_lock(
        anomaly: MarketAnomalyDTO,
        open_trades: Sequence[TradeRecordDTO],
        resolved_direction: Optional[SignalDirection] = None,
        max_same_direction_positions: int = 3,
    ) -> Tuple[bool, str]:
        """
        BOLT v3.0 Net Directional Cap & Cross-Venue Theme Correlation Lock:
        - Rule A (Polymarket Theme Lock): Max 1 active Polymarket position per shared macro theme.
        - Rule B (Net Directional Cap): Max `max_same_direction_positions` (default 3) concurrent
          same-direction (`LONG`/`BULL` or `SHORT`/`BEAR`) positions across Hyperliquid/crypto beta.
          Paired opposite-direction legs (e.g., Engine C SHORT vs LONG) do NOT collide.
        Returns `(allowed, reason)`.
        """
        if anomaly.strategy_type == StrategyType.POLY_STRUCTURAL_ARB:
            return True, "OK"

        cand_dir = resolved_direction or anomaly.proposed_direction
        cand_theme = extract_macro_theme(
            anomaly.venue,
            anomaly.symbol_or_market_id,
            anomaly.asset_name_or_question,
        )
        cand_macro_dir = infer_macro_direction(
            anomaly.venue,
            cand_dir,
            anomaly.asset_name_or_question,
        )

        # Rule A: Max 1 active Polymarket position per shared macro theme
        if anomaly.venue == VenueType.POLYMARKET and not cand_theme.startswith("PM:"):
            for t in open_trades:
                if t.venue != VenueType.POLYMARKET:
                    continue
                if t.strategy_type == StrategyType.POLY_STRUCTURAL_ARB:
                    continue
                raw_t_theme = t.macro_theme or extract_macro_theme(
                    t.venue, t.symbol_or_market_id
                )
                base_t_theme = (
                    raw_t_theme.split(":", 1)[0]
                    if not raw_t_theme.startswith("PM:")
                    else raw_t_theme
                )
                if base_t_theme == cand_theme:
                    return (
                        False,
                        f"CORR_LOCK: Polymarket theme {cand_theme} already open ({t.symbol_or_market_id})",
                    )

        # Rule B: Net Directional Cap (max 3 concurrent same-direction crypto/HL positions)
        dir_cap = max(1, int(max_same_direction_positions))
        if cand_macro_dir in ("BULL", "BEAR"):
            cand_is_crypto = is_crypto_beta_theme(anomaly.venue, cand_theme)
            same_thesis_count = 0
            for t in open_trades:
                if t.strategy_type == StrategyType.POLY_STRUCTURAL_ARB:
                    continue
                t_theme = t.macro_theme or extract_macro_theme(
                    t.venue, t.symbol_or_market_id
                )
                t_dir = infer_macro_direction(t.venue, t.direction)
                if t.venue == VenueType.POLYMARKET and t.macro_theme and t.macro_theme.endswith(":BEAR"):
                    t_theme_clean = t.macro_theme[:-5]
                    t_dir = "BEAR"
                elif t.venue == VenueType.POLYMARKET and t.macro_theme and t.macro_theme.endswith(":BULL"):
                    t_theme_clean = t.macro_theme[:-5]
                    t_dir = "BULL"
                else:
                    t_theme_clean = t_theme

                if cand_is_crypto and is_crypto_beta_theme(t.venue, t_theme_clean):
                    if t_dir == cand_macro_dir:
                        same_thesis_count += 1
                elif (
                    not cand_theme.startswith("PM:")
                    and t_theme_clean == cand_theme
                    and t_dir == cand_macro_dir
                ):
                    same_thesis_count += 1

            if same_thesis_count >= dir_cap:
                bucket = "CRYPTO" if cand_is_crypto else cand_theme
                return (
                    False,
                    f"DIR_CAP: Max {dir_cap} concurrent {bucket} {cand_macro_dir} positions reached ({same_thesis_count}/{dir_cap})",
                )

        return True, "OK"

    def get_venue_allocation_pct(self, venue: VenueType) -> Decimal:
        if venue == VenueType.HYPERLIQUID:
            return self._hyperliquid_allocation_pct
        return self._polymarket_allocation_pct

    @classmethod
    def compute_venue_locked_margin_usd(
        cls,
        venue: VenueType,
        open_trades: Sequence[TradeRecordDTO],
    ) -> Decimal:
        total = Decimal("0.000000")
        for trade in open_trades:
            if trade.venue != venue:
                continue
            if trade.margin_locked_usd > Decimal("0"):
                total += trade.margin_locked_usd
            elif venue == VenueType.HYPERLIQUID:
                total += trade.position_size_usd / cls.MAX_LEVERAGE_MULTIPLIER
            else:
                total += trade.position_size_usd
        return total

    def compute_venue_remaining_allocation_usd(
        self,
        venue: VenueType,
        account_equity_usd: Decimal,
        open_trades: Sequence[TradeRecordDTO],
    ) -> Decimal:
        """
        Enforces the 70% Hyperliquid / 30% Polymarket capital allocation split dynamically
        against live account equity and currently locked venue margin.
        """
        venue_cap = account_equity_usd * self.get_venue_allocation_pct(venue)
        venue_locked = self.compute_venue_locked_margin_usd(venue, open_trades)
        return max(Decimal("0.000000"), venue_cap - venue_locked)

    async def _load_risk_state(
        self,
        ref_now: datetime,
        current_equity_usd: Optional[Decimal] = None,
    ) -> RiskStateDTO:
        default_eq = (
            current_equity_usd
            if current_equity_usd is not None and current_equity_usd > Decimal("0")
            else self._starting_daily_equity_usd
        )
        if self._risk_state_repo is not None:
            state = await self._risk_state_repo.get_or_init_risk_state(
                default_equity_usd=default_eq,
                now_utc=ref_now,
            )
        else:
            state = self._memory_state

        today_utc = ref_now.astimezone(timezone.utc).strftime("%Y-%m-%d")
        if state.daily_equity_anchor_date_utc != today_utc:
            anchor_eq = (
                current_equity_usd
                if current_equity_usd is not None and current_equity_usd > Decimal("0")
                else state.daily_equity_anchor_usd
            )
            if anchor_eq <= Decimal("0"):
                anchor_eq = self._starting_daily_equity_usd
            state = state.model_copy(
                update={
                    "daily_equity_anchor_usd": anchor_eq,
                    "daily_equity_anchor_date_utc": today_utc,
                    "updated_at_utc": ref_now,
                }
            )
            await self._save_risk_state(state)
        return state

    async def _save_risk_state(self, state: RiskStateDTO) -> None:
        self._memory_state = state
        if self._risk_state_repo is not None:
            await self._risk_state_repo.save_risk_state(state)

    async def trigger_manual_halt(
        self,
        now_utc: Optional[datetime] = None,
        reason: str = "MANUAL_HALT_COMMAND",
    ) -> CircuitBreakerStateDTO:
        ref_now = now_utc or datetime.now(timezone.utc)
        state = await self._load_risk_state(ref_now=ref_now)
        until_utc = ref_now + timedelta(hours=self._lockout_duration_hours)
        new_state = state.model_copy(
            update={
                "circuit_breaker_until_utc": until_utc,
                "circuit_breaker_reason": reason,
                "updated_at_utc": ref_now,
            }
        )
        await self._save_risk_state(new_state)
        logger.warning("[VETO] Circuit breaker manually halted until %s: %s", until_utc.isoformat(), reason)
        return CircuitBreakerStateDTO(
            is_active=True,
            reason=reason,
            consecutive_losses=0,
            rolling_24h_pnl_usd=Decimal("0.0"),
            daily_drawdown_pct=0.0,
            triggered_at_utc=ref_now,
        )

    async def check_circuit_breaker(
        self,
        current_equity_usd: Optional[Decimal] = None,
        unrealized_pnl_usd: Decimal = Decimal("0.0"),
        now_utc: Optional[datetime] = None,
    ) -> CircuitBreakerStateDTO:
        """
        Evaluates Persistent Automated Circuit Breaker Rules (Section 6.4):
        - Rule 1 (Consecutive Losses): Last 3 closed trades AFTER `last_loss_streak_closed_at_utc`
          resulted in net losses (< 0). Persists the triggering timestamp so the same 3 historical
          losses cannot deadlock the engine forever after the 24h lockout expires.
        - Rule 2 (Daily Drawdown Limit): Rolling 24h realized + unrealized PnL <= -5.0% of
          the UTC daily equity anchor. Cancels open trades and releases locked margin.
        """
        ref_now = now_utc or datetime.now(timezone.utc)

        resolved_equity = current_equity_usd
        if resolved_equity is None and self._ledger_repo is not None:
            ledger = await self._ledger_repo.get_ledger(
                default_initial_equity_usd=self._starting_daily_equity_usd
            )
            resolved_equity = ledger.equity_usd

        state = await self._load_risk_state(
            ref_now=ref_now,
            current_equity_usd=resolved_equity,
        )

        if (
            state.circuit_breaker_until_utc is not None
            and ref_now < state.circuit_breaker_until_utc
        ):
            return CircuitBreakerStateDTO(
                is_active=True,
                reason=state.circuit_breaker_reason or "CIRCUIT_BREAKER_ACTIVE",
                consecutive_losses=0,
                rolling_24h_pnl_usd=unrealized_pnl_usd,
                daily_drawdown_pct=0.0,
                triggered_at_utc=state.updated_at_utc,
            )

        if self._trade_repo is None:
            return CircuitBreakerStateDTO(
                is_active=False,
                reason="OK",
                consecutive_losses=0,
                rolling_24h_pnl_usd=unrealized_pnl_usd,
                daily_drawdown_pct=0.0,
                triggered_at_utc=None,
            )

        since_24h_iso = (ref_now - timedelta(hours=24)).isoformat()
        realized_24h = await self._trade_repo.get_rolling_24h_realized_pnl(since_24h_iso)
        total_24h_pnl = realized_24h + unrealized_pnl_usd

        anchor_equity = (
            state.daily_equity_anchor_usd
            if state.daily_equity_anchor_usd > Decimal("0")
            else self._starting_daily_equity_usd
        )
        drawdown_pct = (
            float(total_24h_pnl / anchor_equity)
            if anchor_equity > Decimal("0")
            else 0.0
        )

        after_streak_iso = (
            state.last_loss_streak_closed_at_utc.isoformat()
            if state.last_loss_streak_closed_at_utc is not None
            else None
        )
        recent_closed = await self._trade_repo.get_recent_closed_trades(
            limit=self.MAX_CONSECUTIVE_LOSSES,
            after_closed_at_utc_iso=after_streak_iso,
            since_utc_iso=since_24h_iso,
        )
        loss_threshold_usd = -(self.BREAKEVEN_SCRATCH_TOLERANCE_PCT * anchor_equity)
        consecutive_losses = 0
        for t in recent_closed:
            if t.status == OrderStatus.CLOSED_BE:
                break
            if t.realized_pnl_usd < loss_threshold_usd:
                consecutive_losses += 1
            else:
                break

        # Rule 2 check first: Daily Drawdown <= -8.0% persists 8h lockout, cancels/flattens exposure, and unlocks margin
        if drawdown_pct <= self._max_daily_drawdown_pct:
            reason = (
                f"CIRCUIT_BREAKER_ACTIVE: Daily drawdown {drawdown_pct * 100.0:.2f}% "
                f"<= {self._max_daily_drawdown_pct * 100.0:.1f}%"
            )
            new_state = state.model_copy(
                update={
                    "circuit_breaker_until_utc": ref_now
                    + timedelta(hours=self._lockout_duration_hours),
                    "circuit_breaker_reason": reason,
                    "updated_at_utc": ref_now,
                }
            )
            await self._save_risk_state(new_state)
            if self._on_emergency_halt is not None:
                await self._on_emergency_halt(ref_now, reason)
            else:
                await self._trade_repo.cancel_all_open_trades(ref_now.isoformat())
                if self._ledger_repo is not None:
                    await self._ledger_repo.release_all_locked_margin(now_utc=ref_now)
            logger.warning("[VETO] %s", reason)
            return CircuitBreakerStateDTO(
                is_active=True,
                reason=reason,
                consecutive_losses=consecutive_losses,
                rolling_24h_pnl_usd=total_24h_pnl,
                daily_drawdown_pct=drawdown_pct,
                triggered_at_utc=ref_now,
            )

        # Rule 1 check: 3 consecutive closed full losses locks for 8h and records watermark timestamp
        if consecutive_losses >= self.MAX_CONSECUTIVE_LOSSES:
            watermark_dt = (
                recent_closed[0].closed_at_utc
                if recent_closed and recent_closed[0].closed_at_utc is not None
                else ref_now
            )
            reason = f"CIRCUIT_BREAKER_ACTIVE: {consecutive_losses} consecutive losses"
            new_state = state.model_copy(
                update={
                    "circuit_breaker_until_utc": ref_now
                    + timedelta(hours=self._lockout_duration_hours),
                    "circuit_breaker_reason": reason,
                    "last_loss_streak_closed_at_utc": watermark_dt,
                    "updated_at_utc": ref_now,
                }
            )
            await self._save_risk_state(new_state)
            logger.warning("[VETO] %s", reason)
            return CircuitBreakerStateDTO(
                is_active=True,
                reason=reason,
                consecutive_losses=consecutive_losses,
                rolling_24h_pnl_usd=total_24h_pnl,
                daily_drawdown_pct=drawdown_pct,
                triggered_at_utc=ref_now,
            )

        return CircuitBreakerStateDTO(
            is_active=False,
            reason="OK",
            consecutive_losses=consecutive_losses,
            rolling_24h_pnl_usd=total_24h_pnl,
            daily_drawdown_pct=drawdown_pct,
            triggered_at_utc=None,
        )

    def size_hyperliquid_order(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        account_equity_usd: Decimal,
        available_margin_usd: Optional[Decimal] = None,
        *,
        closed_trades_count: int = 0,
        rolling_mean_brier: Optional[float] = None,
        max_risk_budget_usd: Optional[Decimal] = None,
        regime_risk_scale: Decimal = Decimal("1.00"),
        risk_regime_profile: Optional[RiskRegimeProfileDTO] = None,
    ) -> Optional[ApprovedOrderDTO]:
        """
        BOLT v3.0 House-Money & Volatility-Adjusted Risk-Capped Hyperliquid Sizer:
        - Enforces `HL_MIN_SL_DISTANCE_PCT` (0.5%) AND `HL_MAX_SL_DISTANCE_PCT` (4.0%; 3.5% Engine C).
        - Applies Anti-Martingale House-Money regime (`DEFENSE 1.0%`, `BASE 1.5%`, `BEAST_1 2.0%`,
          `BEAST_2 2.5%`) * Quant Score Fine-Multiplier (`0.85x`/`1.00x`/`1.15x`), strictly clamped
          so single-trade risk NEVER exceeds `2.75%` of equity.
        - Sets TP1 at `+1.80R` and `partial_tp_eligible=True` when `notional >= $24.00` (enabling
          50% partial harvest + uncapped ATR trailing runner); falls back to fixed `2.2R` TP with
          2-stage stepped ratchet SL when `notional < $24.00`.
        """
        self._reject("", "")
        if not Gate2AIVerifier.passes_gate2(verification):
            self._reject("GATE2_FAILED", "Verification did not pass Gate 2")
            return None
        if not account_equity_usd.is_finite() or account_equity_usd <= Decimal("0"):
            self._reject("INVALID_EQUITY", "Non-positive account equity")
            return None
        if anomaly.atr_14 is None or not anomaly.atr_14.is_finite() or anomaly.atr_14 <= Decimal("0"):
            self._reject("INVALID_ATR", "Missing or non-positive ATR-14")
            return None
        if not anomaly.current_price.is_finite() or anomaly.current_price <= Decimal("0"):
            self._reject("INVALID_PRICE", "Non-positive anomaly price")
            return None

        p_win = verification.estimated_win_probability
        if not math.isfinite(p_win):
            self._reject("INVALID_PROB", "Non-finite win probability")
            return None

        active_profile = risk_regime_profile or RiskRegimeProfileDTO(
            mode=RiskRegimeMode.BASE,
            base_risk_pct=self.TIER_2_RISK_PCT,
            max_portfolio_open_risk_pct=self._max_portfolio_open_risk_pct,
            max_leverage=self.MAX_LEVERAGE_MULTIPLIER,
            reason="DEFAULT_BASE",
        )

        if risk_regime_profile is not None:
            if (
                (verification.conviction_tier or "").strip().upper() == "NONE"
                or not verification.risk_multiplier.is_finite()
                or verification.risk_multiplier <= Decimal("0")
            ):
                self._reject("ZERO_RISK_TIER", "Conviction tier risk budget is zero")
                return None
            if anomaly.quant_composite_score >= Decimal("65"):
                eff_risk_mult = self.compute_quant_score_multiplier(
                    anomaly.quant_composite_score
                )
            else:
                _, legacy_mult = self.resolve_tier_risk_pct(
                    conviction_tier=verification.conviction_tier,
                    risk_multiplier=verification.risk_multiplier,
                    closed_trades_count=closed_trades_count,
                    rolling_mean_brier=rolling_mean_brier,
                )
                eff_risk_mult = (
                    Decimal("0.6667") if legacy_mult == Decimal("0.50") else legacy_mult
                )
            tier_risk_pct = min(
                self.MAX_SINGLE_TRADE_RISK_PCT,
                active_profile.base_risk_pct * eff_risk_mult,
            )
        else:
            tier_risk_pct, eff_risk_mult = self.resolve_tier_risk_pct(
                conviction_tier=verification.conviction_tier,
                risk_multiplier=verification.risk_multiplier,
                closed_trades_count=closed_trades_count,
                rolling_mean_brier=rolling_mean_brier,
            )
            tier_risk_pct = min(self.MAX_SINGLE_TRADE_RISK_PCT, tier_risk_pct)

        if tier_risk_pct <= Decimal("0") or regime_risk_scale <= Decimal("0"):
            self._reject("ZERO_RISK_TIER", "Conviction tier risk budget is zero")
            return None

        is_mean_rev = anomaly.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
        is_engine_c = anomaly.strategy_type == StrategyType.CROSS_SECTIONAL_ROTATION
        eff_tp_ratio = self._tp_sl_ratio_mean_rev if is_mean_rev else self._tp_sl_ratio
        eff_be_mult = (
            self._trailing_be_multiplier_mean_rev
            if is_mean_rev
            else self._trailing_be_multiplier
        )
        eff_max_leverage = active_profile.max_leverage
        eff_max_sl_pct = (
            min(self._hl_max_sl_distance_pct, self.DEFAULT_ENGINE_C_MAX_SL_DISTANCE_PCT)
            if is_engine_c
            else self._hl_max_sl_distance_pct
        )

        resolved_sz_decimals = infer_sz_decimals_from_step(
            sz_decimals=anomaly.sz_decimals,
            sz_decimals_or_tick=anomaly.sz_decimals_or_tick,
        )
        quantum = hyperliquid_size_quantum(
            sz_decimals=resolved_sz_decimals,
            fallback_step=anomaly.sz_decimals_or_tick,
        )

        avail_margin = (
            available_margin_usd
            if available_margin_usd is not None
            else account_equity_usd
        )
        entry_px_raw = anomaly.current_price
        delta_sl_raw = self._hl_sl_atr_multiplier * anomaly.atr_14
        if delta_sl_raw <= Decimal("0"):
            self._reject("INVALID_SL", "Non-positive stop-loss distance")
            return None

        if anomaly.proposed_direction == SignalDirection.LONG:
            stop_px_raw = entry_px_raw - delta_sl_raw
            tp_px_raw = entry_px_raw + (eff_tp_ratio * delta_sl_raw)
            if (
                is_mean_rev
                and anomaly.daily_vwap_price is not None
                and anomaly.daily_vwap_price.is_finite()
                and anomaly.daily_vwap_price > entry_px_raw
            ):
                tp_px_raw = min(tp_px_raw, anomaly.daily_vwap_price)
            if stop_px_raw <= Decimal("0"):
                self._reject("INVALID_SL", "Computed LONG stop-loss <= 0")
                return None
        elif anomaly.proposed_direction == SignalDirection.SHORT:
            stop_px_raw = entry_px_raw + delta_sl_raw
            tp_px_raw = entry_px_raw - (eff_tp_ratio * delta_sl_raw)
            if (
                is_mean_rev
                and anomaly.daily_vwap_price is not None
                and anomaly.daily_vwap_price.is_finite()
                and Decimal("0") < anomaly.daily_vwap_price < entry_px_raw
            ):
                tp_px_raw = max(tp_px_raw, anomaly.daily_vwap_price)
            if tp_px_raw <= Decimal("0"):
                self._reject("INVALID_TP", "Computed SHORT take-profit <= 0")
                return None
        else:
            self._reject("INVALID_DIR", "Unsupported Hyperliquid direction")
            return None

        entry_px = round_hyperliquid_price(entry_px_raw, sz_decimals=resolved_sz_decimals)
        stop_px = round_hyperliquid_price(stop_px_raw, sz_decimals=resolved_sz_decimals)
        tp_px = round_hyperliquid_price(tp_px_raw, sz_decimals=resolved_sz_decimals)

        if anomaly.proposed_direction == SignalDirection.LONG:
            if not (Decimal("0") < stop_px < entry_px < tp_px):
                self._reject("INVALID_BRACKET", "Degenerate LONG SL/Entry/TP bracket")
                return None
        else:
            if not (Decimal("0") < tp_px < entry_px < stop_px):
                self._reject("INVALID_BRACKET", "Degenerate SHORT SL/Entry/TP bracket")
                return None

        delta_sl = abs(entry_px - stop_px)
        delta_tp = abs(tp_px - entry_px)
        if delta_sl <= Decimal("0") or delta_tp <= Decimal("0"):
            self._reject("INVALID_BRACKET", "Zero SL or TP distance")
            return None

        # Volatility Cliff & Noise-Stop Guards (`HL_MIN_SL_DISTANCE_PCT` .. `HL_MAX_SL_DISTANCE_PCT`)
        sl_distance_pct = delta_sl / entry_px
        if sl_distance_pct > eff_max_sl_pct:
            reason = (
                f"WIDE_SL_VOLATILITY_REJECT: SL distance {float(sl_distance_pct) * 100.0:.2f}% "
                f"> max {float(eff_max_sl_pct) * 100.0:.2f}%"
            )
            self._reject("WIDE_SL", reason)
            logger.info("[VETO] Gate 3 %s on %s", reason, anomaly.symbol_or_market_id)
            return None
        if sl_distance_pct < self._hl_min_sl_distance_pct:
            reason = (
                f"TIGHT_SL_NOISE_REJECT: SL distance {float(sl_distance_pct) * 100.0:.2f}% "
                f"< min {float(self._hl_min_sl_distance_pct) * 100.0:.2f}%"
            )
            self._reject("TIGHT_SL", reason)
            logger.info("[VETO] Gate 3 %s on %s", reason, anomaly.symbol_or_market_id)
            return None

        realized_rr = float(delta_tp / delta_sl)
        ev_ratio = (p_win * realized_rr) - ((1.0 - p_win) * 1.0)
        if ev_ratio <= 0.0:
            self._reject("NEGATIVE_EV", f"Negative expected value ratio ({ev_ratio:.4f})")
            return None

        # Universal Hard Risk-Cap per Trade (clamped <= 2.75% equity and remaining portfolio risk room)
        effective_trade_risk_pct = min(
            self.MAX_SINGLE_TRADE_RISK_PCT,
            tier_risk_pct * regime_risk_scale,
        )
        target_risk_usd = account_equity_usd * effective_trade_risk_pct
        if max_risk_budget_usd is not None:
            target_risk_usd = min(target_risk_usd, max_risk_budget_usd)
        if target_risk_usd <= Decimal("0"):
            self._reject("RISK_CAP", "PORTFOLIO_RISK_CAP_REACHED")
            return None

        max_margin_per_trade = (
            self._max_margin_allocation_per_trade_pct * account_equity_usd
        )
        effective_margin_cap = min(max_margin_per_trade, avail_margin)
        max_notional_usd = min(
            eff_max_leverage * account_equity_usd,
            eff_max_leverage * effective_margin_cap,
        )

        notional_usd = min(target_risk_usd / sl_distance_pct, max_notional_usd)
        units_q = notional_usd / entry_px

        units_rounded = units_q.quantize(quantum, rounding=ROUND_DOWN)
        notional_rounded = (units_rounded * entry_px).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        risk_rounded = (units_rounded * delta_sl).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )

        # Enforce $10.00 Hyperliquid minimum order notional floor WITHOUT violating tier risk budget
        if notional_rounded < self._hl_min_order_usd:
            min_units_needed = (self._hl_min_order_usd / entry_px).quantize(
                quantum, rounding=ROUND_CEILING
            )
            scaled_notional = (min_units_needed * entry_px).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            scaled_risk = (min_units_needed * delta_sl).quantize(
                Decimal("0.01"), rounding=ROUND_CEILING
            )
            max_allowed_risk = target_risk_usd.quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            margin_needed = scaled_notional / eff_max_leverage

            if (
                scaled_notional >= self._hl_min_order_usd
                and scaled_risk <= max_allowed_risk
                and scaled_notional <= max_notional_usd
                and margin_needed <= avail_margin
            ):
                units_rounded = min_units_needed
                notional_rounded = scaled_notional
                risk_rounded = scaled_risk
            else:
                reason = (
                    f"Exchange min notional ${self._hl_min_order_usd} risk ${scaled_risk} "
                    f"exceeds tier budget ${max_allowed_risk} or margin"
                )
                self._reject("FLOOR_RISK_EXCEEDED", reason)
                logger.warning(
                    "[WARN] Insufficient equity/risk budget for exchange minimum notional on %s "
                    "(equity=$%s, min_notional=$%s, scaled_risk=$%s, tier_cap=$%s)",
                    anomaly.symbol_or_market_id,
                    account_equity_usd,
                    self._hl_min_order_usd,
                    scaled_risk,
                    max_allowed_risk,
                )
                return None

        if units_rounded <= Decimal("0"):
            self._reject("ZERO_UNITS", "Rounded order units <= 0")
            return None

        # BOLT v3.0 / v3.1 Partial-TP Runner Eligibility (`notional >= PARTIAL_TP_MIN_NOTIONAL_USD`)
        partial_tp_eligible = notional_rounded >= self._partial_tp_min_notional_usd
        if partial_tp_eligible and not is_mean_rev:
            tp1_raw = (
                entry_px + (self._partial_tp1_trigger_r * delta_sl)
                if anomaly.proposed_direction == SignalDirection.LONG
                else entry_px - (self._partial_tp1_trigger_r * delta_sl)
            )
            tp1_rounded = round_hyperliquid_price(tp1_raw, sz_decimals=resolved_sz_decimals)
            if (
                anomaly.proposed_direction == SignalDirection.LONG
                and tp1_rounded > entry_px
            ) or (
                anomaly.proposed_direction == SignalDirection.SHORT
                and Decimal("0") < tp1_rounded < entry_px
            ):
                tp_px = tp1_rounded
        elif (
            not partial_tp_eligible
            and not is_mean_rev
            and self._tp_sl_ratio == self.TP_SL_RATIO
            and risk_regime_profile is not None
        ):
            # Small-notional fallback uses v2.2 2-stage stepped ratchet + fixed 2.2R TP
            tp_small_raw = (
                entry_px + (self.TP_SL_RATIO_SMALL_NOTIONAL * delta_sl)
                if anomaly.proposed_direction == SignalDirection.LONG
                else entry_px - (self.TP_SL_RATIO_SMALL_NOTIONAL * delta_sl)
            )
            tp_small = round_hyperliquid_price(tp_small_raw, sz_decimals=resolved_sz_decimals)
            if (
                anomaly.proposed_direction == SignalDirection.LONG
                and tp_small > entry_px
            ) or (
                anomaly.proposed_direction == SignalDirection.SHORT
                and Decimal("0") < tp_small < entry_px
            ):
                tp_px = tp_small

        return ApprovedOrderDTO(
            order_id=f"ord-hl-{uuid.uuid4().hex[:10]}",
            anomaly_id=anomaly.anomaly_id,
            venue=VenueType.HYPERLIQUID,
            symbol_or_market_id=anomaly.symbol_or_market_id,
            direction=anomaly.proposed_direction,
            entry_price_limit=entry_px,
            stop_loss_price=stop_px,
            take_profit_price=tp_px,
            position_size_usd=notional_rounded,
            position_size_units=units_rounded,
            risk_amount_usd=risk_rounded,
            expected_value_ratio=round(ev_ratio, 4),
            target_token_id=None,
            sz_decimals=resolved_sz_decimals,
            tick_size=quantum,
            sz_decimals_or_tick=quantum,
            initial_atr_14=anomaly.atr_14,
            neg_risk=False,
            bid_ask_spread=anomaly.bid_ask_spread,
            strategy_type=anomaly.strategy_type,
            trailing_be_multiplier=eff_be_mult,
            conviction_tier=verification.conviction_tier,
            risk_multiplier=(eff_risk_mult * regime_risk_scale).quantize(Decimal("0.01")),
            macro_theme=extract_macro_theme(
                VenueType.HYPERLIQUID, anomaly.symbol_or_market_id
            ),
            risk_regime_mode=active_profile.mode.value,
            partial_tp_eligible=partial_tp_eligible,
            max_leverage_applied=eff_max_leverage,
        )

    def size_polymarket_order(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        account_equity_usd: Decimal,
        available_margin_usd: Optional[Decimal] = None,
        *,
        closed_trades_count: int = 0,
        rolling_mean_brier: Optional[float] = None,
        max_risk_budget_usd: Optional[Decimal] = None,
    ) -> Optional[ApprovedOrderDTO]:
        """
        BOLT v2.2 Polymarket Institutional Sizer:
        - Mode 1 (`POLY_STRUCTURAL_ARB`): Zero-AI paired CLOB ask arb (`best_ask_yes + best_ask_no < 0.985`),
          sizing safely within <= 5% equity per leg and available margin.
        - Mode 2 (`POLY_EVENT_SNIPER`): Dual-sided (`BUY_YES` vs `BUY_NO`) with:
          * Entry price cap (`entry_px <= PM_MAX_ENTRY_PRICE = 0.58`)
          * Reward-to-Risk floor (`(tp - entry) / (entry - sl) >= PM_MIN_RR_RATIO = 0.45`)
          * Preserved wide binary SL (-75%) paired with strict dollar-risk sizing:
            `stake_usd = min(kelly_stake, risk_usd / sl_distance_pct, equity * 0.03)`
            so worst-case SL loss NEVER exceeds the tier budget.
        """
        self._reject("", "")
        if not Gate2AIVerifier.passes_gate2(verification):
            self._reject("GATE2_FAILED", "Verification did not pass Gate 2")
            return None
        if not account_equity_usd.is_finite() or account_equity_usd <= Decimal("0"):
            self._reject("INVALID_EQUITY", "Non-positive account equity")
            return None
        if not math.isfinite(verification.estimated_win_probability):
            self._reject("INVALID_PROB", "Non-finite win probability")
            return None

        avail_margin = (
            available_margin_usd
            if available_margin_usd is not None
            else account_equity_usd
        )
        tick = (
            anomaly.tick_size
            if (anomaly.tick_size.is_finite() and Decimal("0") < anomaly.tick_size < Decimal("1"))
            else (
                anomaly.sz_decimals_or_tick
                if (
                    anomaly.sz_decimals_or_tick.is_finite()
                    and Decimal("0") < anomaly.sz_decimals_or_tick < Decimal("1")
                )
                else Decimal("0.01")
            )
        )

        if anomaly.strategy_type == StrategyType.POLY_STRUCTURAL_ARB:
            ask_yes = anomaly.best_ask_yes
            ask_no = anomaly.best_ask_no
            if (
                ask_yes is None
                or ask_no is None
                or not (ask_yes.is_finite() and ask_no.is_finite())
                or ask_yes <= Decimal("0")
                or ask_no <= Decimal("0")
            ):
                self._reject("INVALID_ARB", "Missing YES/NO ask quotes")
                return None
            combined_ask = ask_yes + ask_no
            if combined_ask >= self.MAX_PM_ARB_COMBINED_ASK:
                self._reject("ARB_NO_EDGE", "Combined YES+NO ask >= 0.985")
                return None
            if not anomaly.target_token_id or not anomaly.no_token_id:
                self._reject("MISSING_TOKEN", "Missing YES or NO token_id")
                return None

            per_leg_cap_usd = self.MAX_POLYMARKET_BANKROLL_PCT * account_equity_usd
            pair_margin_cap_usd = min(per_leg_cap_usd * Decimal("2"), avail_margin)
            if anomaly.arb_top_book_depth_usd is not None and anomaly.arb_top_book_depth_usd > Decimal("0"):
                per_leg_cap_usd = min(per_leg_cap_usd, anomaly.arb_top_book_depth_usd)
                pair_margin_cap_usd = min(pair_margin_cap_usd, per_leg_cap_usd * Decimal("2"))

            if per_leg_cap_usd < self.POLYMARKET_MIN_ORDER_USD or pair_margin_cap_usd < self.POLYMARKET_MIN_ORDER_USD:
                self._reject("MARGIN_LOW", "Insufficient margin/depth for PM structural arb")
                return None

            max_units_yes = per_leg_cap_usd / ask_yes
            max_units_no = per_leg_cap_usd / ask_no
            max_units_pair = pair_margin_cap_usd / combined_ask
            units = min(max_units_yes, max_units_no, max_units_pair).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            position_usd = (units * combined_ask).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            if units < self._polymarket_min_shares or position_usd < self.POLYMARKET_MIN_ORDER_USD:
                self._reject("FLOOR_REJECT", "Below Polymarket min shares or $1 notional")
                return None

            entry_px = round_polymarket_price(combined_ask, tick_size=tick, rounding=ROUND_DOWN)
            tp_px = round_polymarket_price(
                min(Decimal("0.99"), Decimal("1.0") - tick), tick_size=tick, rounding=ROUND_DOWN
            )
            stop_px = tick
            ev_ratio = float((Decimal("1.0") - combined_ask) / combined_ask)
            return ApprovedOrderDTO(
                order_id=f"ord-pm-arb-{uuid.uuid4().hex[:8]}",
                anomaly_id=anomaly.anomaly_id,
                venue=VenueType.POLYMARKET,
                symbol_or_market_id=anomaly.symbol_or_market_id,
                direction=SignalDirection.BUY_YES,
                entry_price_limit=entry_px,
                stop_loss_price=stop_px,
                take_profit_price=tp_px,
                position_size_usd=position_usd,
                position_size_units=units,
                risk_amount_usd=Decimal("0.01"),
                expected_value_ratio=round(ev_ratio, 4),
                target_token_id=anomaly.target_token_id,
                sz_decimals=None,
                tick_size=tick,
                sz_decimals_or_tick=tick,
                initial_atr_14=None,
                neg_risk=anomaly.neg_risk,
                bid_ask_spread=anomaly.bid_ask_spread,
                strategy_type=StrategyType.POLY_STRUCTURAL_ARB,
                conviction_tier=verification.conviction_tier,
                risk_multiplier=verification.risk_multiplier,
                macro_theme=extract_macro_theme(
                    VenueType.POLYMARKET,
                    anomaly.symbol_or_market_id,
                    anomaly.asset_name_or_question,
                ),
            )

        p_model = Decimal(f"{verification.estimated_win_probability:.6f}")
        p_yes = anomaly.current_price
        if not p_yes.is_finite() or not (Decimal("0") < p_yes < Decimal("1")):
            self._reject("INVALID_PRICE", "Polymarket YES price out of (0, 1)")
            return None
        p_no = Decimal("1.0") - p_yes

        edge_yes = p_model - p_yes
        edge_no = (Decimal("1.0") - p_model) - p_no
        min_edge = Decimal(f"{self._polymarket_min_edge:.4f}")

        if edge_yes >= min_edge:
            direction = SignalDirection.BUY_YES
            edge = edge_yes
            cost_c_raw = p_yes
            if not anomaly.target_token_id:
                self._reject("MISSING_TOKEN", "Missing yes target_token_id")
                logger.warning(
                    "[WARN] Rejecting Polymarket BUY_YES on %s: missing yes target_token_id",
                    anomaly.symbol_or_market_id,
                )
                return None
            target_token = anomaly.target_token_id
        elif edge_no >= min_edge:
            direction = SignalDirection.BUY_NO
            edge = edge_no
            cost_c_raw = p_no
            if not anomaly.no_token_id:
                self._reject("MISSING_TOKEN", "Missing no_token_id for BUY_NO")
                logger.warning(
                    "[WARN] Rejecting Polymarket BUY_NO on %s: missing no_token_id (refusing YES fallback)",
                    anomaly.symbol_or_market_id,
                )
                return None
            target_token = anomaly.no_token_id
        else:
            self._reject("INSUFFICIENT_EDGE", f"Polymarket edge below {self._polymarket_min_edge:.2f}")
            return None

        entry_px = round_polymarket_price(cost_c_raw, tick_size=tick, rounding=ROUND_DOWN)
        denom = Decimal("1.0") - entry_px
        if denom <= Decimal("0") or entry_px <= Decimal("0"):
            self._reject("INVALID_PRICE", "Degenerate rounded Polymarket entry price")
            return None

        # v2.2 Polymarket Max Entry Price Cap (prevents asymmetric > 0.58 bets)
        if entry_px > self._pm_max_entry_price:
            reason = (
                f"PM_MAX_ENTRY_PRICE_REJECT: entry={entry_px} > max {self._pm_max_entry_price}"
            )
            self._reject("PM_MAX_ENTRY", reason)
            logger.info("[VETO] Gate 3 %s on %s", reason, anomaly.symbol_or_market_id)
            return None

        stop_px = round_polymarket_price(
            max(tick, entry_px * Decimal("0.25")), tick_size=tick, rounding=ROUND_DOWN
        )
        tp_px = round_polymarket_price(
            min(Decimal("0.98"), entry_px + (Decimal("0.85") * edge)),
            tick_size=tick,
            rounding=ROUND_DOWN,
        )
        if stop_px >= entry_px:
            stop_px = max(tick, entry_px - tick)
        if tp_px <= entry_px:
            tp_px = min(Decimal("1") - tick, entry_px + tick)

        sl_dist = entry_px - stop_px
        tp_dist = tp_px - entry_px
        if sl_dist <= Decimal("0") or tp_dist <= Decimal("0"):
            self._reject("INVALID_BRACKET", "Degenerate Polymarket SL/TP bracket")
            return None

        # v2.2 Polymarket Reward-to-Risk Floor (eliminates suicidal 1:0.18 bets)
        implied_rr = tp_dist / sl_dist
        if implied_rr < self._pm_min_rr_ratio:
            reason = (
                f"PM_MIN_RR_REJECT: implied R:R={float(implied_rr):.2f} "
                f"< min {float(self._pm_min_rr_ratio):.2f}"
            )
            self._reject("PM_MIN_RR", reason)
            logger.info("[VETO] Gate 3 %s on %s", reason, anomaly.symbol_or_market_id)
            return None

        tier_risk_pct, eff_risk_mult = self.resolve_tier_risk_pct(
            conviction_tier=verification.conviction_tier,
            risk_multiplier=verification.risk_multiplier,
            closed_trades_count=closed_trades_count,
            rolling_mean_brier=rolling_mean_brier,
        )
        if tier_risk_pct <= Decimal("0"):
            self._reject("ZERO_RISK_TIER", "Conviction tier risk budget is zero")
            return None

        target_risk_usd = account_equity_usd * tier_risk_pct
        if max_risk_budget_usd is not None:
            target_risk_usd = min(target_risk_usd, max_risk_budget_usd)
        if target_risk_usd <= Decimal("0"):
            self._reject("RISK_CAP", "PORTFOLIO_RISK_CAP_REACHED")
            return None

        kelly_f = self.KELLY_FRACTION * (edge / denom)
        if kelly_f <= Decimal("0"):
            self._reject("ZERO_KELLY", "Non-positive Kelly fraction")
            return None

        sl_distance_pct = sl_dist / entry_px
        risk_capped_stake_usd = target_risk_usd / sl_distance_pct
        equity_stake_cap_usd = min(
            self.MAX_POLYMARKET_EVENT_STAKE_PCT * account_equity_usd,
            avail_margin,
        )
        hard_cap_usd = min(risk_capped_stake_usd, equity_stake_cap_usd).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        if hard_cap_usd < self.POLYMARKET_MIN_ORDER_USD:
            self._reject(
                "RISK_CAP",
                f"Polymarket risk-capped stake (${hard_cap_usd}) < $1.00 floor",
            )
            logger.warning(
                "[WARN] Insufficient risk/margin cap on Polymarket %s (hard_cap=$%s)",
                anomaly.symbol_or_market_id,
                hard_cap_usd,
            )
            return None

        uncapped_usd = kelly_f * account_equity_usd
        position_usd = min(uncapped_usd, hard_cap_usd).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        if position_usd <= Decimal("0"):
            self._reject("ZERO_SIZE", "Computed Polymarket position USD <= 0")
            return None

        units = (position_usd / entry_px).quantize(Decimal("0.01"), rounding=ROUND_DOWN)

        # Minimum shares & $1.00 notional floor strictly bounded by risk-capped stake & 3% equity cap
        min_units_for_notional = (self.POLYMARKET_MIN_ORDER_USD / entry_px).quantize(
            Decimal("0.01"), rounding=ROUND_CEILING
        )
        min_units_required = max(self._polymarket_min_shares, min_units_for_notional)
        min_floor_usd = (min_units_required * entry_px).quantize(
            Decimal("0.01"), rounding=ROUND_CEILING
        )

        if units < min_units_required or position_usd < self.POLYMARKET_MIN_ORDER_USD:
            min_floor_risk = (min_units_required * sl_dist).quantize(
                Decimal("0.01"), rounding=ROUND_CEILING
            )
            max_floor_risk_usd = (Decimal("0.020") * account_equity_usd).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            if max_risk_budget_usd is not None:
                max_floor_risk_usd = min(
                    max_floor_risk_usd,
                    max_risk_budget_usd.quantize(Decimal("0.01"), rounding=ROUND_DOWN),
                )
            if (
                min_floor_usd <= equity_stake_cap_usd
                and min_floor_risk <= max_floor_risk_usd
            ):
                units = min_units_required
                position_usd = (units * entry_px).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                )
            else:
                self._reject(
                    "FLOOR_RISK_EXCEEDED",
                    f"Polymarket min floor ${min_floor_usd} (risk=${min_floor_risk}) exceeds cap (stake_cap=${equity_stake_cap_usd}, risk_cap=${max_floor_risk_usd})",
                )
                logger.warning(
                    "[WARN] Polymarket floor ($%s for %s shares) exceeds risk-capped stake ($%s) on %s",
                    min_floor_usd,
                    min_units_required,
                    hard_cap_usd,
                    anomaly.symbol_or_market_id,
                )
                return None

        if (
            units < self._polymarket_min_shares
            or position_usd < self.POLYMARKET_MIN_ORDER_USD
            or position_usd > equity_stake_cap_usd
        ):
            self._reject("FLOOR_REJECT", "Polymarket sizing failed floor/cap constraints")
            return None

        risk_usd = (sl_dist * units).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        ev_ratio = float(edge / entry_px)

        base_theme = extract_macro_theme(
            VenueType.POLYMARKET,
            anomaly.symbol_or_market_id,
            anomaly.asset_name_or_question,
        )
        macro_dir = infer_macro_direction(
            VenueType.POLYMARKET, direction, anomaly.asset_name_or_question
        )
        stored_theme = (
            f"{base_theme}:{macro_dir}"
            if (not base_theme.startswith("PM:") and macro_dir in ("BULL", "BEAR"))
            else base_theme
        )

        return ApprovedOrderDTO(
            order_id=f"ord-pm-{uuid.uuid4().hex[:10]}",
            anomaly_id=anomaly.anomaly_id,
            venue=VenueType.POLYMARKET,
            symbol_or_market_id=anomaly.symbol_or_market_id,
            direction=direction,
            entry_price_limit=entry_px,
            stop_loss_price=stop_px,
            take_profit_price=tp_px,
            position_size_usd=position_usd,
            position_size_units=units,
            risk_amount_usd=risk_usd,
            expected_value_ratio=round(ev_ratio, 4),
            target_token_id=target_token,
            sz_decimals=None,
            tick_size=tick,
            sz_decimals_or_tick=tick,
            initial_atr_14=None,
            neg_risk=anomaly.neg_risk,
            bid_ask_spread=anomaly.bid_ask_spread,
            strategy_type=anomaly.strategy_type,
            conviction_tier=verification.conviction_tier,
            risk_multiplier=eff_risk_mult,
            macro_theme=stored_theme,
        )

    @classmethod
    def compute_stepped_ratchet_stop(
        cls,
        entry_price: Decimal,
        current_price: Decimal,
        current_stop_loss: Decimal,
        initial_r_distance: Decimal,
        direction: SignalDirection,
        strategy_type: StrategyType = StrategyType.MOMENTUM_BREAKOUT,
        current_ratchet_stage: int = 0,
        fee_rate: Decimal = Decimal("0.0007"),
        slippage_buffer: Optional[Decimal] = None,
        sz_decimals: Optional[int] = None,
        step1_trigger_r: Optional[Decimal] = None,
        step2_trigger_r: Optional[Decimal] = None,
        step1_lock_r: Optional[Decimal] = None,
    ) -> Optional[Tuple[Decimal, int]]:
        """
        BOLT v2.2 Two-Step Monotonic Ratchet Stop-Loss:
        - Engine A (`MOMENTUM_BREAKOUT`):
          * Step 1 (>= 1.25R): move SL to `entry +/- max(0.10R, fee + slippage buffer)` (`ratchet_stage = 1`)
          * Step 2 (>= 1.60R): move SL to `entry +/- 0.80R` (`ratchet_stage = 2`)
        - Engine B (`MEAN_REVERSION_SQUEEZE`):
          * Step 1 (>= 1.00R): move SL to `entry +/- max(0.10R, fee + slippage buffer)` (`ratchet_stage = 1`)
          * Step 2 (>= 1.35R): move SL to `entry +/- 0.65R` (`ratchet_stage = 2`)
        Strictly monotonic: SL only moves in the favorable direction and `new_stage > current_ratchet_stage`.
        """
        if (
            not entry_price.is_finite()
            or not current_price.is_finite()
            or not initial_r_distance.is_finite()
            or entry_price <= Decimal("0")
            or initial_r_distance <= Decimal("0")
        ):
            return None

        is_mr = strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
        trig1 = (
            step1_trigger_r
            if step1_trigger_r is not None
            else (cls.TRAILING_BE_MULTIPLIER_MEAN_REV if is_mr else cls.TRAILING_BE_MULTIPLIER)
        )
        trig2 = (
            step2_trigger_r
            if step2_trigger_r is not None
            else (cls.RATCHET_STEP2_TRIGGER_R_MEAN_REV if is_mr else cls.RATCHET_STEP2_TRIGGER_R)
        )
        lock1_r = step1_lock_r if step1_lock_r is not None else cls.RATCHET_STEP1_LOCK_R
        lock2_r = cls.RATCHET_STEP2_LOCK_R_MEAN_REV if is_mr else cls.RATCHET_STEP2_LOCK_R

        slip_buf = (
            slippage_buffer
            if slippage_buffer is not None
            else cls.TRAILING_BE_SLIPPAGE_BUFFER
        )
        min_fee_buf = entry_price * (fee_rate + slip_buf)

        if direction == SignalDirection.LONG:
            favorable_move = current_price - entry_price
        elif direction == SignalDirection.SHORT:
            favorable_move = entry_price - current_price
        else:
            return None

        if favorable_move <= Decimal("0"):
            return None

        favorable_r = favorable_move / initial_r_distance
        target_stage = 0
        lock_offset = Decimal("0")
        if favorable_r >= trig2 and current_ratchet_stage < 2:
            target_stage = 2
            lock_offset = max(lock2_r * initial_r_distance, min_fee_buf)
        elif favorable_r >= trig1 and current_ratchet_stage < 1:
            target_stage = 1
            lock_offset = max(lock1_r * initial_r_distance, min_fee_buf)
        else:
            return None

        if direction == SignalDirection.LONG:
            raw_sl = entry_price + lock_offset
            rounded_sl = (
                round_hyperliquid_price(raw_sl, sz_decimals=sz_decimals)
                if sz_decimals is not None
                else raw_sl.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
            )
            if rounded_sl > current_stop_loss:
                return rounded_sl, target_stage
        elif direction == SignalDirection.SHORT:
            raw_sl = entry_price - lock_offset
            if raw_sl <= Decimal("0"):
                return None
            rounded_sl = (
                round_hyperliquid_price(raw_sl, sz_decimals=sz_decimals)
                if sz_decimals is not None
                else raw_sl.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
            )
            if rounded_sl < current_stop_loss:
                return rounded_sl, target_stage
        return None

    @classmethod
    def compute_runner_chandelier_stop(
        cls,
        entry_price: Decimal,
        current_price: Decimal,
        runner_peak_price: Optional[Decimal],
        current_stop_loss: Decimal,
        initial_r_distance: Decimal,
        atr_15m: Decimal,
        direction: SignalDirection,
        runner_atr_multiplier: Optional[Decimal] = None,
        tight_atr_multiplier: Optional[Decimal] = None,
        tight_trigger_r: Optional[Decimal] = None,
        floor_lock_r: Optional[Decimal] = None,
        sz_decimals: Optional[int] = None,
        exhaustion_detected: bool = False,
        exhaustion_atr_multiplier: Optional[Decimal] = None,
        exhaustion_trigger_r: Optional[Decimal] = None,
    ) -> Tuple[Decimal, Optional[Decimal]]:
        """
        BOLT v3.0 / v3.1 Stage 3 Uncapped Runner ATR Chandelier Trailing Stop:
        - Tracks `runner_peak_price` monotonically (highest for LONG, lowest for SHORT).
        - Trails at `runner_peak_price -/+ (runner_atr_multiplier * ATR_15m)`, tightening to
          `1.1 * ATR_15m` once runner excursion exceeds `+4.0R`, or immediately to
          `exhaustion_atr_multiplier * ATR_15m` (default `0.75x ATR`) when momentum exhaustion
          (`> +2.0R` + extreme 15m RSI + opposing rejection wick) is detected.
        - Never looser than the guaranteed profit floor (`entry +/- floor_lock_r * R`) and
          strictly monotonic (only moves in the favorable direction).
        Returns `(updated_runner_peak, new_stop_loss_or_none)`.
        """
        base_peak = (
            runner_peak_price
            if (runner_peak_price is not None and runner_peak_price.is_finite() and runner_peak_price > Decimal("0"))
            else current_price
        )
        if direction == SignalDirection.LONG:
            new_peak = max(base_peak, current_price)
            favorable_peak = new_peak - entry_price
            favorable_cur = current_price - entry_price
        elif direction == SignalDirection.SHORT:
            new_peak = min(base_peak, current_price)
            favorable_peak = entry_price - new_peak
            favorable_cur = entry_price - current_price
        else:
            return base_peak, None

        if (
            not entry_price.is_finite()
            or not current_price.is_finite()
            or not initial_r_distance.is_finite()
            or not atr_15m.is_finite()
            or initial_r_distance <= Decimal("0")
            or atr_15m <= Decimal("0")
        ):
            return new_peak, None

        mult_base = (
            runner_atr_multiplier
            if runner_atr_multiplier is not None
            else cls.DEFAULT_RUNNER_ATR_MULTIPLIER
        )
        mult_tight = (
            tight_atr_multiplier
            if tight_atr_multiplier is not None
            else cls.RUNNER_TIGHT_ATR_MULTIPLIER
        )
        trig_tight = (
            tight_trigger_r if tight_trigger_r is not None else cls.RUNNER_TIGHT_TRIGGER_R
        )
        mult_exh = (
            exhaustion_atr_multiplier
            if exhaustion_atr_multiplier is not None
            else cls.RUNNER_EXHAUSTION_ATR_MULTIPLIER
        )
        trig_exh = (
            exhaustion_trigger_r
            if exhaustion_trigger_r is not None
            else cls.RUNNER_EXHAUSTION_TRIGGER_R
        )
        floor_r = floor_lock_r if floor_lock_r is not None else cls.RUNNER_FLOOR_LOCK_R

        peak_r = favorable_peak / initial_r_distance
        cur_r = favorable_cur / initial_r_distance
        eff_mult = mult_tight if peak_r >= trig_tight else mult_base
        if exhaustion_detected and cur_r > trig_exh:
            eff_mult = min(eff_mult, mult_exh)
        trail_dist = eff_mult * atr_15m

        if direction == SignalDirection.LONG:
            floor_sl = entry_price + (floor_r * initial_r_distance)
            raw_sl = max(floor_sl, new_peak - trail_dist)
            rounded_sl = (
                round_hyperliquid_price(raw_sl, sz_decimals=sz_decimals)
                if sz_decimals is not None
                else raw_sl.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
            )
            if rounded_sl > current_stop_loss:
                return new_peak, rounded_sl
            return new_peak, None

        floor_sl = entry_price - (floor_r * initial_r_distance)
        raw_sl = min(floor_sl, new_peak + trail_dist)
        if raw_sl <= Decimal("0"):
            return new_peak, None
        rounded_sl = (
            round_hyperliquid_price(raw_sl, sz_decimals=sz_decimals)
            if sz_decimals is not None
            else raw_sl.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
        )
        if rounded_sl < current_stop_loss:
            return new_peak, rounded_sl
        return new_peak, None

    @staticmethod
    def detect_runner_exhaustion(
        direction: SignalDirection,
        rsi_14: float,
        directional_clv: float,
        rsi_long_extreme: float = 82.0,
        rsi_short_extreme: float = 18.0,
        max_rejection_clv: float = 0.30,
    ) -> bool:
        """
        BOLT v3.1 Stage 3 Momentum Exhaustion detector on closed 15m candles:
        Returns True when RSI hits extreme (`>= 82` for LONG, `<= 18` for SHORT)
        simultaneously with an opposing rejection wick (`directional_clv < 0.30`).
        """
        if not (math.isfinite(rsi_14) and math.isfinite(directional_clv)):
            return False
        if directional_clv >= max_rejection_clv:
            return False
        if direction == SignalDirection.LONG:
            return rsi_14 >= rsi_long_extreme
        if direction == SignalDirection.SHORT:
            return rsi_14 <= rsi_short_extreme
        return False

    @classmethod
    def compute_trailing_stop_breakeven(
        cls,
        entry_price: Decimal,
        current_price: Decimal,
        current_stop_loss: Decimal,
        atr_14: Decimal,
        direction: SignalDirection,
        fee_rate: Decimal = Decimal("0.0007"),
        sz_decimals: Optional[int] = None,
        trailing_be_multiplier: Optional[Decimal] = None,
        slippage_buffer: Optional[Decimal] = None,
        atr_stop_multiplier: Optional[Decimal] = None,
    ) -> Optional[Decimal]:
        """
        Backwards-compatible Step 1 Breakeven + Buffer helper (BOLT v2.2):
        Moves SL to `entry +/- max(0.10R, roundtrip_fees + 4 bps slippage)` once unrealized
        profit reaches `trailing_be_multiplier * Delta_SL` (default `1.25R`).
        """
        sl_mult = (
            atr_stop_multiplier
            if atr_stop_multiplier is not None
            else cls.ATR_STOP_MULTIPLIER
        )
        delta_sl = sl_mult * atr_14
        res = cls.compute_stepped_ratchet_stop(
            entry_price=entry_price,
            current_price=current_price,
            current_stop_loss=current_stop_loss,
            initial_r_distance=delta_sl,
            direction=direction,
            strategy_type=StrategyType.MOMENTUM_BREAKOUT,
            current_ratchet_stage=0,
            fee_rate=fee_rate,
            slippage_buffer=slippage_buffer,
            sz_decimals=sz_decimals,
            step1_trigger_r=(
                trailing_be_multiplier
                if trailing_be_multiplier is not None
                else cls.TRAILING_BE_MULTIPLIER
            ),
            step2_trigger_r=Decimal("9999"),  # Restrict wrapper strictly to Step 1
        )
        return res[0] if res is not None else None

    def evaluate_chase_drift_and_rebase(
        self,
        anomaly: MarketAnomalyDTO,
        order: ApprovedOrderDTO,
        execution_quote_price: Decimal,
        total_exec_delay_ms: Optional[int] = None,
    ) -> Tuple[Optional[ApprovedOrderDTO], str]:
        """
        BOLT v2.2 Post-Gate-2 Live Re-Quote + Max-Chase Guard:
        - Computes adverse drift vs original anomaly price.
        - Hyperliquid: aborts (`STALE_PRICE_ABORT`) if adverse drift > `min(0.30 * init_sl_pct, 0.006)`.
          Otherwise rebases entry/SL/TP cleanly around `execution_quote_price` for realistic fills.
        - Polymarket: aborts (`STALE_PRICE_ABORT`) if adverse drift > `0.03` (3 cents),
          exceeds `PM_MAX_ENTRY_PRICE` (0.58), or breaks `PM_MIN_RR_RATIO` (0.45).
        Returns `(rebased_order_or_none, reason_string)`.
        """
        if not execution_quote_price.is_finite() or execution_quote_price <= Decimal("0"):
            return order, "OK"

        if order.venue == VenueType.HYPERLIQUID:
            orig_px = anomaly.current_price
            if orig_px <= Decimal("0"):
                return order, "OK"
            if order.direction == SignalDirection.LONG:
                adverse_move = execution_quote_price - orig_px
            else:
                adverse_move = orig_px - execution_quote_price
            adverse_drift_pct = adverse_move / orig_px
            signed_drift_pct = round(float(adverse_drift_pct) * 100.0, 4)

            init_sl_dist = abs(order.entry_price_limit - order.stop_loss_price)
            init_tp_dist = abs(order.take_profit_price - order.entry_price_limit)
            init_sl_pct = (
                init_sl_dist / order.entry_price_limit
                if order.entry_price_limit > Decimal("0")
                else Decimal("0")
            )
            max_allowed = min(
                self._max_chase_drift_r * init_sl_pct,
                self._max_chase_drift_pct,
            )
            if adverse_drift_pct > max_allowed:
                reason = (
                    f"STALE_PRICE_ABORT: adverse drift {signed_drift_pct:+.3f}% "
                    f"> max {float(max_allowed) * 100.0:.3f}% "
                    f"(anom={orig_px}, quote={execution_quote_price})"
                )
                return None, reason

            sz_dec = order.sz_decimals if order.sz_decimals is not None else 2
            new_entry = round_hyperliquid_price(execution_quote_price, sz_decimals=sz_dec)
            if order.direction == SignalDirection.LONG:
                new_sl = round_hyperliquid_price(new_entry - init_sl_dist, sz_decimals=sz_dec)
                new_tp = round_hyperliquid_price(new_entry + init_tp_dist, sz_decimals=sz_dec)
                valid_bracket = Decimal("0") < new_sl < new_entry < new_tp
            else:
                new_sl = round_hyperliquid_price(new_entry + init_sl_dist, sz_decimals=sz_dec)
                new_tp = round_hyperliquid_price(new_entry - init_tp_dist, sz_decimals=sz_dec)
                valid_bracket = Decimal("0") < new_tp < new_entry < new_sl

            if not valid_bracket:
                return None, "STALE_PRICE_ABORT: rebased HL bracket degenerate"

            new_notional = (order.position_size_units * new_entry).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            new_risk = (order.position_size_units * abs(new_entry - new_sl)).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            rebased = order.model_copy(
                update={
                    "entry_price_limit": new_entry,
                    "stop_loss_price": new_sl,
                    "take_profit_price": new_tp,
                    "position_size_usd": new_notional,
                    "risk_amount_usd": new_risk,
                    "quote_drift_pct": signed_drift_pct,
                    "total_exec_delay_ms": total_exec_delay_ms,
                }
            )
            return rebased, "OK"

        # Polymarket re-quote & max-chase check
        if order.strategy_type == StrategyType.POLY_STRUCTURAL_ARB:
            return order.model_copy(
                update={"quote_drift_pct": 0.0, "total_exec_delay_ms": total_exec_delay_ms}
            ), "OK"

        orig_side_px = order.entry_price_limit
        tick = order.tick_size if Decimal("0") < order.tick_size < Decimal("1") else Decimal("0.01")
        new_entry = round_polymarket_price(execution_quote_price, tick_size=tick, rounding=ROUND_DOWN)
        adverse_cents = new_entry - orig_side_px
        signed_drift_pct = (
            round(float(adverse_cents / orig_side_px) * 100.0, 4)
            if orig_side_px > Decimal("0")
            else 0.0
        )

        if adverse_cents > self.DEFAULT_PM_MAX_CHASE_CENTS:
            return (
                None,
                f"STALE_PRICE_ABORT: PM quote drifted +{adverse_cents} (> +0.03) "
                f"(orig={orig_side_px}, quote={new_entry})",
            )
        if new_entry > self._pm_max_entry_price:
            return (
                None,
                f"STALE_PRICE_ABORT: PM live quote {new_entry} > max entry {self._pm_max_entry_price}",
            )

        new_sl = round_polymarket_price(
            max(tick, new_entry * Decimal("0.25")), tick_size=tick, rounding=ROUND_DOWN
        )
        if new_sl >= new_entry:
            new_sl = max(tick, new_entry - tick)
        # Keep the model's fair-value target TP unchanged (moving quote reduces edge)
        new_tp = order.take_profit_price
        if new_tp <= new_entry:
            return (
                None,
                f"STALE_PRICE_ABORT: PM live quote {new_entry} reached/exceeded TP {new_tp}",
            )
        new_rr = (new_tp - new_entry) / (new_entry - new_sl)
        if new_rr < self._pm_min_rr_ratio:
            return (
                None,
                f"STALE_PRICE_ABORT: PM live quote breaks min R:R ({float(new_rr):.2f} < {float(self._pm_min_rr_ratio):.2f})",
            )

        new_units = (order.position_size_usd / new_entry).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        if new_units < self._polymarket_min_shares:
            return (
                None,
                f"STALE_PRICE_ABORT: PM live quote yields {new_units} < {self._polymarket_min_shares} min shares",
            )
        new_notional = (new_units * new_entry).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        new_risk = ((new_entry - new_sl) * new_units).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        rebased = order.model_copy(
            update={
                "entry_price_limit": new_entry,
                "stop_loss_price": new_sl,
                "take_profit_price": new_tp,
                "position_size_usd": new_notional,
                "position_size_units": new_units,
                "risk_amount_usd": new_risk,
                "quote_drift_pct": signed_drift_pct,
                "total_exec_delay_ms": total_exec_delay_ms,
            }
        )
        return rebased, "OK"

    @classmethod
    def check_macro_radar_alignment(
        cls,
        anomaly: MarketAnomalyDTO,
        macro_radar_state: Optional[MacroRadarStateDTO],
        btc_regime: Optional[BtcMacroRegimeDTO] = None,
        min_override_score: Optional[Decimal] = None,
    ) -> Tuple[bool, str]:
        """
        BOLT v3.1 Macro Radar Alignment Guard (`RADAR_COUNTER_BIAS_MIN_SCORE = 92`):
        - `PANIC`: unconditionally blocks Hyperliquid LONG breakouts.
        - `RISK_OFF`: blocks counter-trend Hyperliquid LONG breakouts unless
          `quant_composite_score >= 92` AND `btc_regime.state == SEVERE_BULL`.
        - `RISK_ON`: blocks counter-trend Hyperliquid SHORT breakouts unless
          `quant_composite_score >= 92` AND `btc_regime.state == SEVERE_BEAR`.
        Returns `(allowed, reason)`.
        """
        if (
            anomaly.venue != VenueType.HYPERLIQUID
            or macro_radar_state is None
            or anomaly.strategy_type != StrategyType.MOMENTUM_BREAKOUT
        ):
            return True, "OK"

        threshold = (
            min_override_score
            if min_override_score is not None
            else cls.DEFAULT_RADAR_COUNTER_BIAS_MIN_SCORE
        )
        bias = macro_radar_state.macro_bias
        if bias == MacroBias.PANIC and anomaly.proposed_direction == SignalDirection.LONG:
            return False, "MACRO_PANIC_BLOCK: Blocked HL LONG breakout during AI Radar PANIC regime"

        if bias == MacroBias.RISK_OFF and anomaly.proposed_direction == SignalDirection.LONG:
            is_severe_bull = (
                btc_regime is not None and btc_regime.state == BtcRegimeState.SEVERE_BULL
            )
            if anomaly.quant_composite_score >= threshold and is_severe_bull:
                return True, "OK"
            btc_label = btc_regime.state.value if btc_regime is not None else "NONE"
            return (
                False,
                f"RADAR_COUNTER_BIAS_BLOCK: Blocked counter-trend LONG in RISK_OFF "
                f"(score={anomaly.quant_composite_score}<{threshold} or btc_regime={btc_label}!=SEVERE_BULL)",
            )

        if bias == MacroBias.RISK_ON and anomaly.proposed_direction == SignalDirection.SHORT:
            is_severe_bear = (
                btc_regime is not None and btc_regime.state == BtcRegimeState.SEVERE_BEAR
            )
            if anomaly.quant_composite_score >= threshold and is_severe_bear:
                return True, "OK"
            btc_label = btc_regime.state.value if btc_regime is not None else "NONE"
            return (
                False,
                f"RADAR_COUNTER_BIAS_BLOCK: Blocked counter-trend SHORT in RISK_ON "
                f"(score={anomaly.quant_composite_score}<{threshold} or btc_regime={btc_label}!=SEVERE_BEAR)",
            )

        return True, "OK"

    async def evaluate_and_size(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        account_equity_usd: Optional[Decimal] = None,
        available_margin_usd: Optional[Decimal] = None,
        unrealized_pnl_usd: Decimal = Decimal("0.0"),
        now_utc: Optional[datetime] = None,
        btc_regime: Optional[BtcMacroRegimeDTO] = None,
        macro_radar_state: Optional[MacroRadarStateDTO] = None,
    ) -> Optional[ApprovedOrderDTO]:
        """
        Full BOLT v3.0 Gate 3 pipeline:
        1. Max concurrent slots (default 5) & duplicate symbol guard
        2. Adaptive BTC Macro Regime + Async AI Macro Radar guard
        3. Net Directional Cap (max 3 concurrent same-direction positions) & PM Theme Lock
        4. Venue Capital Allocation Cap (100% HL when ENABLE_POLYMARKET=false; 70/30 when enabled)
        5. Persistent 8h Circuit Breaker (auto-re-entering in DEFENSE mode on recovery)
        6. Anti-Martingale House-Money Risk Scaling (DEFENSE/BASE/BEAST_1/BEAST_2) & Dynamic Open-Risk Cap
        7. Volatility-Capped Venue Sizing (`0.5% <= SL <= 4.0%`, `<= 3.5%` Engine C) & Partial-TP eligibility
        """
        self._reject("", "")
        equity = account_equity_usd
        avail_margin = available_margin_usd
        peak_equity: Optional[Decimal] = None
        if self._ledger_repo is not None:
            ledger = await self._ledger_repo.get_ledger(
                default_initial_equity_usd=self._starting_daily_equity_usd
            )
            if equity is None:
                equity = ledger.equity_usd
            if avail_margin is None:
                avail_margin = ledger.available_margin_usd
            peak_equity = ledger.peak_equity_usd

        resolved_equity = equity if equity is not None else self._starting_daily_equity_usd
        resolved_margin = avail_margin if avail_margin is not None else resolved_equity
        ref_now = now_utc or datetime.now(timezone.utc)

        def _emit_drop(drop_code: str, reason: str, extra: Optional[dict[str, Any]] = None) -> None:
            self._reject(drop_code, reason)
            if self._telemetry_bus is not None:
                m: dict[str, Any] = {"drop_code": drop_code}
                if extra:
                    m.update(extra)
                self._telemetry_bus.emit(
                    venue=anomaly.venue.value,
                    symbol=anomaly.symbol_or_market_id,
                    strategy=anomaly.strategy_type.value,
                    stage="GATE3_RISK",
                    outcome="DROP",
                    direction=anomaly.proposed_direction.value,
                    reason=f"{drop_code}: {reason}",
                    metrics=m,
                    ts_utc=now_utc,
                )

        # Defense-in-depth BTC Macro Regime + AI Macro Radar guard for Hyperliquid
        regime_risk_scale = Decimal("1.00")
        if anomaly.venue == VenueType.HYPERLIQUID and btc_regime is not None:
            is_counter_bear = (
                btc_regime.state == BtcRegimeState.SEVERE_BEAR
                and anomaly.proposed_direction == SignalDirection.LONG
            )
            is_counter_bull = (
                btc_regime.state == BtcRegimeState.SEVERE_BULL
                and anomaly.proposed_direction == SignalDirection.SHORT
            )
            if is_counter_bear or is_counter_bull:
                if anomaly.strategy_type == StrategyType.MOMENTUM_BREAKOUT:
                    _emit_drop(
                        "REGIME_COUNTER_TREND_BLOCK",
                        f"Blocked counter-trend {anomaly.proposed_direction.value} in {btc_regime.state.value}",
                        {"btc_regime": btc_regime.state.value},
                    )
                    return None
                if anomaly.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE:
                    regime_risk_scale = Decimal("0.50")

        if anomaly.venue == VenueType.HYPERLIQUID and macro_radar_state is not None:
            fast_ai_override = (
                verification.primary_catalyst_summary.startswith("[FAST_COUNTER_RADAR_AI_OK]")
                and macro_radar_state.macro_bias != MacroBias.PANIC
            )
            if not fast_ai_override:
                radar_ok, radar_reason = self.check_macro_radar_alignment(
                    anomaly=anomaly,
                    macro_radar_state=macro_radar_state,
                    btc_regime=btc_regime,
                    min_override_score=self._radar_counter_bias_min_score,
                )
                if not radar_ok:
                    drop_code = (
                        "MACRO_PANIC_BLOCK"
                        if radar_reason.startswith("MACRO_PANIC_BLOCK")
                        else "RADAR_COUNTER_BIAS_BLOCK"
                    )
                    _emit_drop(
                        drop_code,
                        radar_reason,
                        {
                            "macro_bias": macro_radar_state.macro_bias.value,
                            "quant_score": float(anomaly.quant_composite_score),
                        },
                    )
                    return None
            if macro_radar_state.macro_bias == MacroBias.PANIC:
                regime_risk_scale = min(regime_risk_scale, Decimal("0.50"))
            elif (
                (
                    macro_radar_state.macro_bias == MacroBias.RISK_OFF
                    and anomaly.proposed_direction == SignalDirection.LONG
                )
                or (
                    macro_radar_state.macro_bias == MacroBias.RISK_ON
                    and anomaly.proposed_direction == SignalDirection.SHORT
                )
            ):
                if anomaly.strategy_type == StrategyType.MOMENTUM_BREAKOUT:
                    regime_risk_scale = min(regime_risk_scale, Decimal("0.75"))
            if macro_radar_state.volatility_alert:
                regime_risk_scale = min(regime_risk_scale, Decimal("0.85"))

        open_trades: list[TradeRecordDTO] = []
        closed_trades_count = 0
        if self._trade_repo is not None:
            open_trades = await self._trade_repo.list_open_trades()
            if (
                anomaly.venue == VenueType.HYPERLIQUID
                and self._symbol_sl_cooldown_hours > 0
                and hasattr(self._trade_repo, "get_last_stop_loss_closed_at")
            ):
                try:
                    last_sl_dt = await self._trade_repo.get_last_stop_loss_closed_at(
                        symbol_or_market_id=anomaly.symbol_or_market_id,
                        venue=anomaly.venue,
                    )
                except Exception:
                    last_sl_dt = None
                if last_sl_dt is not None:
                    elapsed_h = (ref_now - last_sl_dt).total_seconds() / 3600.0
                    if 0.0 <= elapsed_h < float(self._symbol_sl_cooldown_hours):
                        _emit_drop(
                            "SL_WHIPSAW_COOLDOWN",
                            (
                                f"Blocked {anomaly.symbol_or_market_id} within "
                                f"{self._symbol_sl_cooldown_hours}h post-SL whipsaw cooldown "
                                f"({elapsed_h:.1f}h elapsed)"
                            ),
                            {
                                "sl_cooldown_hours": self._symbol_sl_cooldown_hours,
                                "elapsed_hours": round(elapsed_h, 2),
                            },
                        )
                        return None
            if hasattr(self._trade_repo, "count_closed_trades"):
                try:
                    closed_trades_count = await self._trade_repo.count_closed_trades(exclude_be=False)
                except Exception:
                    closed_trades_count = 0

            # BOLT v3.0.1 Daily Trade Frequency Ceiling (`MAX_DAILY_NEW_TRADES`)
            if (
                self._max_daily_new_trades is not None
                and hasattr(self._trade_repo, "count_trades_opened_since")
            ):
                ref_dt = now_utc or datetime.now(timezone.utc)
                utc_day_start = ref_dt.astimezone(timezone.utc).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                try:
                    opened_today = await self._trade_repo.count_trades_opened_since(
                        utc_day_start.isoformat()
                    )
                except Exception:
                    opened_today = 0
                if opened_today >= self._max_daily_new_trades:
                    logger.info(
                        "[VETO] Gate 3 blocked order for %s: daily trade cap reached (%d/%d)",
                        anomaly.symbol_or_market_id,
                        opened_today,
                        self._max_daily_new_trades,
                    )
                    _emit_drop(
                        "DAILY_TRADE_CAP",
                        f"Daily new trades cap reached ({opened_today}/{self._max_daily_new_trades})",
                        {
                            "opened_today": opened_today,
                            "max_daily_new_trades": self._max_daily_new_trades,
                        },
                    )
                    return None

            if len(open_trades) >= self._max_concurrent_open_positions:
                logger.info(
                    "[VETO] Gate 3 blocked order for %s: open positions (%d) >= max (%d)",
                    anomaly.symbol_or_market_id,
                    len(open_trades),
                    self._max_concurrent_open_positions,
                )
                _emit_drop(
                    "MAX_SLOTS",
                    f"Max concurrent open positions reached ({len(open_trades)}/{self._max_concurrent_open_positions})",
                    {"open_positions": len(open_trades)},
                )
                return None

            if any(
                t.venue == anomaly.venue
                and t.symbol_or_market_id == anomaly.symbol_or_market_id
                for t in open_trades
            ):
                logger.info(
                    "[VETO] Gate 3 blocked duplicate/conflicting position on %s (%s)",
                    anomaly.symbol_or_market_id,
                    anomaly.venue.value,
                )
                _emit_drop("DUP_SYMBOL", "Duplicate/conflicting open position on symbol")
                return None

            # Resolve Polymarket direction before Correlation Lock / Net Directional Cap check
            resolved_dir = anomaly.proposed_direction
            if (
                anomaly.venue == VenueType.POLYMARKET
                and anomaly.strategy_type != StrategyType.POLY_STRUCTURAL_ARB
                and math.isfinite(verification.estimated_win_probability)
            ):
                p_yes = float(anomaly.current_price)
                if 0.0 < p_yes < 1.0:
                    edge_y = verification.estimated_win_probability - p_yes
                    edge_n = (1.0 - verification.estimated_win_probability) - (1.0 - p_yes)
                    resolved_dir = (
                        SignalDirection.BUY_YES if edge_y >= edge_n else SignalDirection.BUY_NO
                    )

            corr_ok, corr_reason = self.check_macro_correlation_lock(
                anomaly=anomaly,
                open_trades=open_trades,
                resolved_direction=resolved_dir,
                max_same_direction_positions=self._max_same_direction_positions,
            )
            if not corr_ok:
                logger.info(
                    "[VETO] Gate 3 blocked %s (%s): %s",
                    anomaly.symbol_or_market_id,
                    anomaly.venue.value,
                    corr_reason,
                )
                drop_key = "DIR_CAP" if corr_reason.startswith("DIR_CAP") else "CORR_LOCK"
                _emit_drop(drop_key, corr_reason)
                return None

        # Check Circuit Breaker first & detect automatic post-CB recovery into DEFENSE mode
        cb_state = await self.check_circuit_breaker(
            current_equity_usd=resolved_equity,
            unrealized_pnl_usd=unrealized_pnl_usd,
            now_utc=now_utc,
        )
        if cb_state.is_active:
            logger.warning(
                "[VETO] Gate 3 blocked order for %s due to active circuit breaker: %s",
                anomaly.symbol_or_market_id,
                cb_state.reason,
            )
            _emit_drop("CB_ACTIVE", f"Circuit breaker active: {cb_state.reason}")
            return None

        post_cb_defense = False
        risk_state_now = await self._load_risk_state(
            ref_now=ref_now,
            current_equity_usd=resolved_equity,
        )
        if (
            risk_state_now.circuit_breaker_until_utc is not None
            and ref_now >= risk_state_now.circuit_breaker_until_utc
            and (ref_now - risk_state_now.circuit_breaker_until_utc) <= timedelta(hours=24)
        ):
            # Re-enter in DEFENSE mode after an 8h CB lockout until a profitable trade closes post-CB
            post_cb_defense = True
            if self._trade_repo is not None:
                try:
                    post_cb_trades = await self._trade_repo.get_recent_closed_trades(
                        limit=1,
                        after_closed_at_utc_iso=risk_state_now.circuit_breaker_until_utc.isoformat(),
                    )
                    if post_cb_trades and post_cb_trades[0].realized_pnl_usd > Decimal("0"):
                        post_cb_defense = False
                except Exception:
                    pass

        risk_regime_profile = self.resolve_risk_regime_profile(
            current_equity_usd=resolved_equity,
            starting_equity_usd=self._starting_daily_equity_usd,
            peak_equity_usd=peak_equity,
            consecutive_losses=cb_state.consecutive_losses,
            post_cb_defense=post_cb_defense,
        )

        # Enforce Venue Capital Allocation Cap (100% HL when PM disabled; 70/30 when PM enabled)
        venue_remaining_margin = self.compute_venue_remaining_allocation_usd(
            venue=anomaly.venue,
            account_equity_usd=resolved_equity,
            open_trades=open_trades,
        )
        min_venue_margin = (
            (self._hl_min_order_usd / risk_regime_profile.max_leverage)
            if anomaly.venue == VenueType.HYPERLIQUID
            else self.POLYMARKET_MIN_ORDER_USD
        )
        if venue_remaining_margin < min_venue_margin:
            logger.info(
                "[VETO] Gate 3 blocked order for %s: %s venue allocation cap reached "
                "(remaining=$%.2f < min=$%.2f, cap=%.0f%% of $%.2f)",
                anomaly.symbol_or_market_id,
                anomaly.venue.value,
                venue_remaining_margin,
                min_venue_margin,
                float(self.get_venue_allocation_pct(anomaly.venue)) * 100.0,
                resolved_equity,
            )
            _emit_drop(
                "VENUE_CAP",
                f"Venue allocation cap reached (rem=${venue_remaining_margin:.2f} < min=${min_venue_margin:.2f})",
                {"venue_remaining_margin": venue_remaining_margin},
            )
            return None

        # Enforce Dynamic Portfolio Total Open-Risk Cap driven by active House-Money RiskRegimeMode
        eff_portfolio_risk_cap_pct = (
            min(self._max_portfolio_open_risk_pct, risk_regime_profile.max_portfolio_open_risk_pct)
            if self._explicit_portfolio_risk_cap
            and risk_regime_profile.mode == RiskRegimeMode.BASE
            else risk_regime_profile.max_portfolio_open_risk_pct
        )
        max_portfolio_risk_usd = resolved_equity * eff_portfolio_risk_cap_pct
        current_open_risk_usd = self.compute_open_portfolio_risk_usd(open_trades)
        remaining_risk_budget_usd = max(
            Decimal("0.000000"), max_portfolio_risk_usd - current_open_risk_usd
        )
        min_partial_risk_usd = resolved_equity * self.MIN_PARTIAL_RISK_BUDGET_PCT
        if (
            anomaly.strategy_type != StrategyType.POLY_STRUCTURAL_ARB
            and remaining_risk_budget_usd < min_partial_risk_usd
        ):
            reason = (
                f"PORTFOLIO_RISK_CAP_REACHED [{risk_regime_profile.mode.value}] "
                f"(open=${current_open_risk_usd:.2f} / max=${max_portfolio_risk_usd:.2f}, "
                f"rem=${remaining_risk_budget_usd:.2f})"
            )
            logger.info("[VETO] Gate 3 blocked %s: %s", anomaly.symbol_or_market_id, reason)
            _emit_drop(
                "RISK_CAP",
                reason,
                {
                    "open_risk_usd": current_open_risk_usd,
                    "max_risk_usd": max_portfolio_risk_usd,
                    "risk_regime_mode": risk_regime_profile.mode.value,
                },
            )
            return None

        effective_available_margin = min(resolved_margin, venue_remaining_margin)

        rolling_mean_brier: Optional[float] = None
        if self._brier_repo is not None:
            try:
                rolling_mean_brier = await self._brier_repo.get_mean_brier_score()
            except Exception:
                rolling_mean_brier = None

        order: Optional[ApprovedOrderDTO] = None
        if anomaly.venue == VenueType.HYPERLIQUID:
            order = self.size_hyperliquid_order(
                anomaly=anomaly,
                verification=verification,
                account_equity_usd=resolved_equity,
                available_margin_usd=effective_available_margin,
                closed_trades_count=closed_trades_count,
                rolling_mean_brier=rolling_mean_brier,
                max_risk_budget_usd=remaining_risk_budget_usd,
                regime_risk_scale=regime_risk_scale,
                risk_regime_profile=risk_regime_profile,
            )
        elif anomaly.venue == VenueType.POLYMARKET:
            order = self.size_polymarket_order(
                anomaly=anomaly,
                verification=verification,
                account_equity_usd=resolved_equity,
                available_margin_usd=effective_available_margin,
                closed_trades_count=closed_trades_count,
                rolling_mean_brier=rolling_mean_brier,
                max_risk_budget_usd=remaining_risk_budget_usd,
            )

        if self._telemetry_bus is not None:
            if order is not None:
                self._telemetry_bus.emit(
                    venue=anomaly.venue.value,
                    symbol=anomaly.symbol_or_market_id,
                    strategy=anomaly.strategy_type.value,
                    stage="GATE3_RISK",
                    outcome="PASS",
                    direction=order.direction.value,
                    reason=(
                        f"Sized ${order.position_size_usd} [{risk_regime_profile.mode.value}] "
                        f"({order.conviction_tier}, risk=${order.risk_amount_usd})"
                    ),
                    metrics={
                        "size_usd": order.position_size_usd,
                        "risk_usd": order.risk_amount_usd,
                        "ev_ratio": order.expected_value_ratio,
                        "tier": order.conviction_tier,
                        "risk_regime_mode": risk_regime_profile.mode.value,
                        "partial_tp_eligible": order.partial_tp_eligible,
                        "open_risk_usd": current_open_risk_usd + order.risk_amount_usd,
                        "max_risk_usd": max_portfolio_risk_usd,
                    },
                    ts_utc=now_utc,
                )
            else:
                drop_code = self.last_rejection_code or "SIZING_GUARD"
                drop_reason = (
                    self.last_rejection_reason
                    or "Order rejected by notional/margin/floor/EV sizing guard"
                )
                self._telemetry_bus.emit(
                    venue=anomaly.venue.value,
                    symbol=anomaly.symbol_or_market_id,
                    strategy=anomaly.strategy_type.value,
                    stage="GATE3_RISK",
                    outcome="DROP",
                    direction=anomaly.proposed_direction.value,
                    reason=f"{drop_code}: {drop_reason}",
                    metrics={
                        "drop_code": drop_code,
                        "risk_regime_mode": risk_regime_profile.mode.value,
                        "equity_usd": resolved_equity,
                        "available_margin_usd": effective_available_margin,
                    },
                    ts_utc=now_utc,
                )
        return order
