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
    MarketAnomalyDTO,
    RiskStateDTO,
    TradeRecordDTO,
)
from src.domain.enums import (
    BtcRegimeState,
    OrderStatus,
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
    MAX_MARGIN_ALLOCATION_PER_TRADE_PCT: Decimal = Decimal("0.35")
    MAX_CONCURRENT_OPEN_POSITIONS: int = 3
    DEFAULT_HL_MAX_SL_DISTANCE_PCT: Decimal = Decimal("0.040")
    DEFAULT_MAX_PORTFOLIO_OPEN_RISK_PCT: Decimal = Decimal("0.045")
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
    MAX_LEVERAGE_MULTIPLIER: Decimal = Decimal("2.0")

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
    MAX_DAILY_DRAWDOWN_PCT: float = -0.05
    LOCKOUT_DURATION_HOURS: int = 24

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
        max_concurrent_open_positions: int = 3,
        hyperliquid_allocation_pct: Decimal = Decimal("0.70"),
        polymarket_allocation_pct: Decimal = Decimal("0.30"),
        hl_sl_atr_multiplier: Optional[Decimal] = None,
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
        self._hyperliquid_allocation_pct = hyperliquid_allocation_pct
        self._polymarket_allocation_pct = polymarket_allocation_pct
        self._hl_sl_atr_multiplier = (
            hl_sl_atr_multiplier
            if hl_sl_atr_multiplier is not None
            else self.ATR_STOP_MULTIPLIER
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

    @staticmethod
    def check_macro_correlation_lock(
        anomaly: MarketAnomalyDTO,
        open_trades: Sequence[TradeRecordDTO],
        resolved_direction: Optional[SignalDirection] = None,
    ) -> Tuple[bool, str]:
        """
        BOLT v2.2 Cross-Venue Macro Theme Correlation Lock:
        - Rule A (Polymarket Theme Lock): Max 1 active Polymarket position per shared macro theme
          (e.g., BTC, ETH, SOL, MACRO_FED) — prevents holding twin "BTC dip $40k" + "BTC dip $39k".
        - Rule B (Cross-Venue Directional Exposure Cap): Max 2 concurrent positions sharing the exact
          same directional macro/crypto thesis across Hyperliquid + Polymarket.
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

        # Rule B: Max 2 total concurrent positions sharing same directional macro/crypto thesis
        if cand_macro_dir in ("BULL", "BEAR"):
            cand_is_crypto = is_crypto_beta_theme(anomaly.venue, cand_theme)
            same_thesis_count = 0
            for t in open_trades:
                if t.strategy_type == StrategyType.POLY_STRUCTURAL_ARB:
                    continue
                t_theme = t.macro_theme or extract_macro_theme(
                    t.venue, t.symbol_or_market_id
                )
                # For stored Polymarket trades whose macro_theme is known but question isn't on TradeRecordDTO,
                # infer direction conservatively from direction (or stored theme)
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

            if same_thesis_count >= 2:
                bucket = "CRYPTO" if cand_is_crypto else cand_theme
                return (
                    False,
                    f"CORR_LOCK: Max 2 concurrent {bucket} {cand_macro_dir} positions reached ({same_thesis_count}/2)",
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
        until_utc = ref_now + timedelta(hours=self.LOCKOUT_DURATION_HOURS)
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

        # Rule 2 check first: Daily Drawdown <= -5.0% persists lockout, cancels/flattens exposure, and unlocks margin
        if drawdown_pct <= self.MAX_DAILY_DRAWDOWN_PCT:
            reason = (
                f"CIRCUIT_BREAKER_ACTIVE: Daily drawdown {drawdown_pct * 100.0:.2f}% <= -5.0%"
            )
            new_state = state.model_copy(
                update={
                    "circuit_breaker_until_utc": ref_now
                    + timedelta(hours=self.LOCKOUT_DURATION_HOURS),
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

        # Rule 1 check: 3 consecutive closed losses locks for 24h and records watermark timestamp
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
                    + timedelta(hours=self.LOCKOUT_DURATION_HOURS),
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
    ) -> Optional[ApprovedOrderDTO]:
        """
        BOLT v2.2 Volatility-Adjusted Risk-Capped Hyperliquid Sizer:
        - Enforces `HL_MAX_SL_DISTANCE_PCT` (default 4.0% -> `WIDE_SL_VOLATILITY_REJECT`).
        - Enforces hard tier risk budget: TIER_1_HALF=1.00%, TIER_2_FULL=1.50%,
          TIER_3_HIGH=1.50% locked / 1.875% unlocked (closed_trades >= 20 & Brier < 0.22).
        - Sizes strictly via `position_size_usd = min(risk_usd / sl_distance_pct, max_notional_cap)`
          so worst-case SL loss NEVER exceeds the tier budget (or remaining portfolio risk cap).
        - Enforces exact `szDecimals` lot precision and Hyperliquid 5-sig-fig price rounding.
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

        tier_risk_pct, eff_risk_mult = self.resolve_tier_risk_pct(
            conviction_tier=verification.conviction_tier,
            risk_multiplier=verification.risk_multiplier,
            closed_trades_count=closed_trades_count,
            rolling_mean_brier=rolling_mean_brier,
        )
        if tier_risk_pct <= Decimal("0") or regime_risk_scale <= Decimal("0"):
            self._reject("ZERO_RISK_TIER", "Conviction tier risk budget is zero")
            return None

        is_mean_rev = anomaly.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
        eff_tp_ratio = self._tp_sl_ratio_mean_rev if is_mean_rev else self._tp_sl_ratio
        eff_be_mult = (
            self._trailing_be_multiplier_mean_rev
            if is_mean_rev
            else self._trailing_be_multiplier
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

        # Volatility Cliff Guard: reject untradeable wide ATR stops (> HL_MAX_SL_DISTANCE_PCT)
        sl_distance_pct = delta_sl / entry_px
        if sl_distance_pct > self._hl_max_sl_distance_pct:
            reason = (
                f"WIDE_SL_VOLATILITY_REJECT: SL distance {float(sl_distance_pct) * 100.0:.2f}% "
                f"> max {float(self._hl_max_sl_distance_pct) * 100.0:.2f}%"
            )
            self._reject("WIDE_SL", reason)
            logger.info("[VETO] Gate 3 %s on %s", reason, anomaly.symbol_or_market_id)
            return None

        realized_rr = float(delta_tp / delta_sl)
        ev_ratio = (p_win * realized_rr) - ((1.0 - p_win) * 1.0)
        if ev_ratio <= 0.0:
            self._reject("NEGATIVE_EV", f"Negative expected value ratio ({ev_ratio:.4f})")
            return None

        # Universal Hard Risk-Cap per Trade (capped by portfolio remaining risk room if provided)
        target_risk_usd = account_equity_usd * tier_risk_pct * regime_risk_scale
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
            self.MAX_LEVERAGE_MULTIPLIER * account_equity_usd,
            self.MAX_LEVERAGE_MULTIPLIER * effective_margin_cap,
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
            margin_needed = scaled_notional / self.MAX_LEVERAGE_MULTIPLIER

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
        lock1_r = cls.RATCHET_STEP1_LOCK_R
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

    async def evaluate_and_size(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        account_equity_usd: Optional[Decimal] = None,
        available_margin_usd: Optional[Decimal] = None,
        unrealized_pnl_usd: Decimal = Decimal("0.0"),
        now_utc: Optional[datetime] = None,
        btc_regime: Optional[BtcMacroRegimeDTO] = None,
    ) -> Optional[ApprovedOrderDTO]:
        """
        Full BOLT v2.2 Gate 3 pipeline:
        1. Max concurrent slots & duplicate symbol guard
        2. Adaptive BTC Macro Regime guard (blocks counter-trend MOMENTUM_BREAKOUT;
           scales counter-trend MEAN_REVERSION_SQUEEZE to 0.5x risk)
        3. Cross-Venue Macro Theme Correlation Lock (`CORR_LOCK`)
        4. 70/30 Venue Capital Allocation Cap
        5. Portfolio Total Open-Risk Cap (`4.5%` equity; down-scales if `>= 0.75%` room left,
           drops with `PORTFOLIO_RISK_CAP_REACHED` otherwise)
        6. Persistent 24h Circuit Breaker
        7. Self-Calibrating TIER_3_HIGH Unlock (`closed_trades >= 20` & `mean_brier < 0.22`)
        8. Volatility-Capped Venue Sizing (`HL_MAX_SL_DISTANCE_PCT`, `PM_MAX_ENTRY_PRICE`, `PM_MIN_RR_RATIO`)
        """
        self._reject("", "")
        equity = account_equity_usd
        avail_margin = available_margin_usd
        if self._ledger_repo is not None and (equity is None or avail_margin is None):
            ledger = await self._ledger_repo.get_ledger(
                default_initial_equity_usd=self._starting_daily_equity_usd
            )
            if equity is None:
                equity = ledger.equity_usd
            if avail_margin is None:
                avail_margin = ledger.available_margin_usd

        resolved_equity = equity if equity is not None else self._starting_daily_equity_usd
        resolved_margin = avail_margin if avail_margin is not None else resolved_equity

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

        # Defense-in-depth BTC Macro Regime guard for Hyperliquid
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

        open_trades: list[TradeRecordDTO] = []
        closed_trades_count = 0
        if self._trade_repo is not None:
            open_trades = await self._trade_repo.list_open_trades()
            if hasattr(self._trade_repo, "count_closed_trades"):
                try:
                    closed_trades_count = await self._trade_repo.count_closed_trades(exclude_be=False)
                except Exception:
                    closed_trades_count = 0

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

            # Resolve Polymarket direction before Correlation Lock check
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
            )
            if not corr_ok:
                logger.info(
                    "[VETO] Gate 3 blocked %s (%s): %s",
                    anomaly.symbol_or_market_id,
                    anomaly.venue.value,
                    corr_reason,
                )
                _emit_drop("CORR_LOCK", corr_reason)
                return None

        # Enforce 70% Hyperliquid / 30% Polymarket venue capital allocation cap
        venue_remaining_margin = self.compute_venue_remaining_allocation_usd(
            venue=anomaly.venue,
            account_equity_usd=resolved_equity,
            open_trades=open_trades,
        )
        min_venue_margin = (
            (self._hl_min_order_usd / self.MAX_LEVERAGE_MULTIPLIER)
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

        # Enforce Portfolio Total Open-Risk Cap (MAX_PORTFOLIO_OPEN_RISK_PCT = 4.5% of equity)
        max_portfolio_risk_usd = resolved_equity * self._max_portfolio_open_risk_pct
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
                f"PORTFOLIO_RISK_CAP_REACHED (open=${current_open_risk_usd:.2f} / "
                f"max=${max_portfolio_risk_usd:.2f}, rem=${remaining_risk_budget_usd:.2f})"
            )
            logger.info("[VETO] Gate 3 blocked %s: %s", anomaly.symbol_or_market_id, reason)
            _emit_drop(
                "RISK_CAP",
                reason,
                {
                    "open_risk_usd": current_open_risk_usd,
                    "max_risk_usd": max_portfolio_risk_usd,
                },
            )
            return None

        effective_available_margin = min(resolved_margin, venue_remaining_margin)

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
                        f"Sized ${order.position_size_usd} ({order.conviction_tier}, "
                        f"risk=${order.risk_amount_usd})"
                    ),
                    metrics={
                        "size_usd": order.position_size_usd,
                        "risk_usd": order.risk_amount_usd,
                        "ev_ratio": order.expected_value_ratio,
                        "tier": order.conviction_tier,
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
                        "equity_usd": resolved_equity,
                        "available_margin_usd": effective_available_margin,
                    },
                    ts_utc=now_utc,
                )
        return order
