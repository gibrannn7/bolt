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
    BtcRegimeSnapshotDTO,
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

_PM_THEME_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("BTC", re.compile(r"\b(?:btc|bitcoin)\b", re.IGNORECASE)),
    ("ETH", re.compile(r"\b(?:eth|ethereum|ether)\b", re.IGNORECASE)),
    ("SOL", re.compile(r"\b(?:sol|solana)\b", re.IGNORECASE)),
    ("XRP", re.compile(r"\b(?:xrp|ripple)\b", re.IGNORECASE)),
    ("DOGE", re.compile(r"\b(?:doge|dogecoin)\b", re.IGNORECASE)),
    ("SUI", re.compile(r"\b(?:sui)\b", re.IGNORECASE)),
    ("HYPE", re.compile(r"\b(?:hype|hyperliquid)\b", re.IGNORECASE)),
    ("ADA", re.compile(r"\b(?:ada|cardano)\b", re.IGNORECASE)),
    ("AVAX", re.compile(r"\b(?:avax|avalanche)\b", re.IGNORECASE)),
    ("BNB", re.compile(r"\b(?:bnb|binance)\b", re.IGNORECASE)),
    ("LINK", re.compile(r"\b(?:chainlink)\b", re.IGNORECASE)),
    (
        "MACRO_FED",
        re.compile(
            r"\b(?:fed|fomc|powell|federal\s+reserve|interest\s+rate|rate\s+cut|rate\s+hike|bps\s+cut|bps\s+hike)\b",
            re.IGNORECASE,
        ),
    ),
    ("MACRO_CPI", re.compile(r"\b(?:cpi|inflation|pce|ppi)\b", re.IGNORECASE)),
    ("MACRO_JOBS", re.compile(r"\b(?:nonfarm|payroll|unemployment|jobless|nfp)\b", re.IGNORECASE)),
    ("MACRO_GDP", re.compile(r"\b(?:gdp|recession)\b", re.IGNORECASE)),
    ("MACRO_TARIFF", re.compile(r"\b(?:tariff|trade\s+war)\b", re.IGNORECASE)),
    ("MACRO_SEC", re.compile(r"\b(?:sec|spot\s+etf|etf\s+approv)\b", re.IGNORECASE)),
    ("MACRO_OIL", re.compile(r"\b(?:crude\s+oil|wti|brent|opec)\b", re.IGNORECASE)),
    ("MACRO_GOLD", re.compile(r"\b(?:gold\s+price|xau)\b", re.IGNORECASE)),
)


def extract_polymarket_macro_theme(
    question: str,
    symbol_or_market_id: str = "",
) -> str:
    """
    Extracts a normalized macro theme from a Polymarket question (e.g., BTC, ETH, SOL,
    MACRO_FED, MACRO_CPI) with deterministic slug/market_id fallback so BOLT enforces
    at most 1 active Polymarket position per correlated theme.
    """
    text = (question or "").strip()
    if text:
        for theme, pattern in _PM_THEME_PATTERNS:
            if pattern.search(text):
                return theme
    fallback_raw = (symbol_or_market_id or text).strip().upper()
    slug = re.sub(r"[^A-Z0-9]+", "_", fallback_raw).strip("_")
    return f"MKT_{slug}" if slug else "MKT_UNKNOWN"


class Gate3RiskEngine:
    """
    Gate 3 Pure Python Mathematical Risk Engine & Persistent Automated Circuit Breaker.
    Strictly implements Section 6.4 of @docs/blueprint.md plus exchange minimum
    order notional & precision guardrails:
    - Hyperliquid: Dynamic conviction-scaled equity risk (1.0%-2.5%) at 2.4x ATR-14 stop
      distance, 1:2 R:R TP (4.8x ATR-14; 1.6R / VWAP for Mean Reversion), 2.0x max leverage
      cap, $10.00 minimum notional floor (scales up only if risk at SL <= 3.0% of equity and
      margin suffices), exact szDecimals lot-size and 5-sig-fig / (6 - szDecimals) price
      rounding, and +1.80x (+1.25x Mean Reversion) stop-distance trailing stop to breakeven.
    - Polymarket: Symmetric BUY_YES / BUY_NO Quarter-Kelly sizing (min 0.06 edge, strict 5%
      max bankroll cap, minimum 5 shares and $1.00 notional floor, dynamic `minimum_tick_size`
      rounding) plus $0-AI `POLY_STRUCTURAL_ARB` dual-leg sizing.
    - Circuit Breaker: Persistent SQLite `risk_state` with deadlock-free 3 consecutive closed losses
      OR <= -5.0% rolling 24h realized + unrealized drawdown against daily UTC equity anchor.
    """

    RISK_PER_TRADE_PCT: Decimal = Decimal("0.02")
    TIER1_RISK_PCT: Decimal = Decimal("0.010")
    TIER2_RISK_PCT: Decimal = Decimal("0.015")
    TIER3_LOCKED_RISK_PCT: Decimal = Decimal("0.015")
    TIER3_UNLOCKED_RISK_PCT: Decimal = Decimal("0.01875")
    TIER3_MIN_TRADES_UNLOCK: int = 20
    TIER3_BRIER_UNLOCK_THRESHOLD: float = 0.22
    MAX_PORTFOLIO_OPEN_RISK_PCT: Decimal = Decimal("0.060")
    MIN_PORTFOLIO_RISK_SCALING_FLOOR_PCT: Decimal = Decimal("0.0075")
    MAX_FLOOR_SCALED_RISK_PCT: Decimal = Decimal("0.025")
    MAX_MARGIN_ALLOCATION_PER_TRADE_PCT: Decimal = Decimal("0.25")
    MAX_CONCURRENT_OPEN_POSITIONS: int = 5
    ATR_STOP_MULTIPLIER: Decimal = Decimal("2.4")
    HL_MIN_SL_DISTANCE_PCT: Decimal = Decimal("0.005")
    HL_MAX_SL_DISTANCE_PCT: Decimal = Decimal("0.035")
    SYMBOL_SL_COOLDOWN_HOURS: int = 4
    COUNTER_TREND_RISK_SCALE: Decimal = Decimal("0.50")
    TP_SL_RATIO: Decimal = Decimal("2.0")
    TP_SL_RATIO_MEAN_REV: Decimal = Decimal("1.6")
    RUNNER_MAX_TP_R: Decimal = Decimal("4.0")
    TP_R_MULTIPLIER: Decimal = Decimal("2.0")
    TRAILING_BE_MULTIPLIER: Decimal = Decimal("1.80")
    TRAILING_BE_MULTIPLIER_MEAN_REV: Decimal = Decimal("1.25")
    TRAILING_BE_SLIPPAGE_BUFFER: Decimal = Decimal("0.0004")
    BREAKEVEN_SCRATCH_TOLERANCE_PCT: Decimal = Decimal("0.002")
    MAX_LEVERAGE_MULTIPLIER: Decimal = Decimal("2.0")

    MIN_POLYMARKET_EDGE: float = 0.06
    MAX_PM_ARB_COMBINED_ASK: Decimal = Decimal("0.985")
    KELLY_FRACTION: Decimal = Decimal("0.25")
    MAX_POLYMARKET_BANKROLL_PCT: Decimal = Decimal("0.05")
    MAX_POLYMARKET_STAKE_PCT: Decimal = Decimal("0.03")
    MAX_POLYMARKET_RISK_PCT: Decimal = Decimal("0.02")
    PM_MAX_ENTRY_PRICE: Decimal = Decimal("0.58")
    PM_MIN_RR_RATIO: Decimal = Decimal("0.45")
    POLYMARKET_MIN_ORDER_USD: Decimal = Decimal("1.00")

    MAX_CONSECUTIVE_LOSSES: int = 3
    MAX_DAILY_DRAWDOWN_PCT: float = -0.05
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
        max_margin_allocation_per_trade_pct: Decimal = Decimal("0.25"),
        max_concurrent_open_positions: int = 5,
        hyperliquid_allocation_pct: Decimal = Decimal("0.70"),
        polymarket_allocation_pct: Decimal = Decimal("0.30"),
        enable_polymarket: bool = True,
        hl_sl_atr_multiplier: Optional[Decimal] = None,
        hl_min_sl_distance_pct: Optional[Decimal] = None,
        hl_max_sl_distance_pct: Optional[Decimal] = None,
        symbol_sl_cooldown_hours: Optional[int] = None,
        counter_trend_risk_scale: Optional[Decimal] = None,
        tier1_risk_pct: Optional[Decimal] = None,
        tier2_risk_pct: Optional[Decimal] = None,
        tier3_locked_risk_pct: Optional[Decimal] = None,
        tier3_unlocked_risk_pct: Optional[Decimal] = None,
        tier3_min_trades_unlock: Optional[int] = None,
        tier3_brier_unlock_threshold: Optional[float] = None,
        max_portfolio_open_risk_pct: Optional[Decimal] = None,
        circuit_breaker_hours: Optional[int] = None,
        tp_sl_ratio: Optional[Decimal] = None,
        tp_sl_ratio_mean_rev: Optional[Decimal] = None,
        runner_max_tp_r: Optional[Decimal] = None,
        trailing_be_multiplier: Optional[Decimal] = None,
        trailing_be_multiplier_mean_rev: Optional[Decimal] = None,
        pm_max_entry_price: Optional[Decimal] = None,
        pm_min_rr_ratio: Optional[Decimal] = None,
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
        self._enable_polymarket = bool(enable_polymarket)
        self._hl_sl_atr_multiplier = (
            hl_sl_atr_multiplier
            if hl_sl_atr_multiplier is not None
            else self.ATR_STOP_MULTIPLIER
        )
        self._hl_min_sl_distance_pct = (
            hl_min_sl_distance_pct
            if hl_min_sl_distance_pct is not None
            else self.HL_MIN_SL_DISTANCE_PCT
        )
        self._hl_max_sl_distance_pct = (
            hl_max_sl_distance_pct
            if hl_max_sl_distance_pct is not None
            else self.HL_MAX_SL_DISTANCE_PCT
        )
        self._symbol_sl_cooldown_hours = (
            int(symbol_sl_cooldown_hours)
            if symbol_sl_cooldown_hours is not None
            else self.SYMBOL_SL_COOLDOWN_HOURS
        )
        self._counter_trend_risk_scale = (
            counter_trend_risk_scale
            if counter_trend_risk_scale is not None
            else self.COUNTER_TREND_RISK_SCALE
        )
        self._tier1_risk_pct = (
            tier1_risk_pct if tier1_risk_pct is not None else self.TIER1_RISK_PCT
        )
        self._tier2_risk_pct = (
            tier2_risk_pct if tier2_risk_pct is not None else self.TIER2_RISK_PCT
        )
        self._tier3_locked_risk_pct = (
            tier3_locked_risk_pct
            if tier3_locked_risk_pct is not None
            else self.TIER3_LOCKED_RISK_PCT
        )
        self._tier3_unlocked_risk_pct = (
            tier3_unlocked_risk_pct
            if tier3_unlocked_risk_pct is not None
            else self.TIER3_UNLOCKED_RISK_PCT
        )
        self._tier3_min_trades_unlock = (
            int(tier3_min_trades_unlock)
            if tier3_min_trades_unlock is not None
            else self.TIER3_MIN_TRADES_UNLOCK
        )
        self._tier3_brier_unlock_threshold = (
            float(tier3_brier_unlock_threshold)
            if tier3_brier_unlock_threshold is not None
            else self.TIER3_BRIER_UNLOCK_THRESHOLD
        )
        self._max_portfolio_open_risk_pct = (
            max_portfolio_open_risk_pct
            if max_portfolio_open_risk_pct is not None
            else self.MAX_PORTFOLIO_OPEN_RISK_PCT
        )
        self._lockout_duration_hours = (
            int(circuit_breaker_hours)
            if circuit_breaker_hours is not None
            else self.LOCKOUT_DURATION_HOURS
        )
        self._btc_regime: Optional[BtcRegimeSnapshotDTO] = None
        self._tp_sl_ratio = (
            tp_sl_ratio if tp_sl_ratio is not None else self.TP_SL_RATIO
        )
        self._tp_sl_ratio_mean_rev = (
            tp_sl_ratio_mean_rev
            if tp_sl_ratio_mean_rev is not None
            else self.TP_SL_RATIO_MEAN_REV
        )
        self._runner_max_tp_r = (
            runner_max_tp_r
            if runner_max_tp_r is not None
            else self.RUNNER_MAX_TP_R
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
        self._pm_max_entry_price = (
            pm_max_entry_price
            if pm_max_entry_price is not None
            else self.PM_MAX_ENTRY_PRICE
        )
        self._pm_min_rr_ratio = (
            pm_min_rr_ratio
            if pm_min_rr_ratio is not None
            else self.PM_MIN_RR_RATIO
        )
        self._on_emergency_halt = on_emergency_halt

        # Fallback in-memory state when no risk_state_repo is injected (e.g. pure unit tests)
        self._memory_state: RiskStateDTO = RiskStateDTO(
            circuit_breaker_until_utc=None,
            circuit_breaker_reason="",
            last_loss_streak_closed_at_utc=None,
            daily_equity_anchor_usd=starting_daily_equity_usd,
            daily_equity_anchor_date_utc="",
            updated_at_utc=datetime.now(timezone.utc),
        )

    @staticmethod
    def extract_polymarket_macro_theme(
        question: str,
        symbol_or_market_id: str = "",
    ) -> str:
        return extract_polymarket_macro_theme(question, symbol_or_market_id)

    @classmethod
    def check_polymarket_entry_and_rr_sanity(
        cls,
        entry_price: Decimal,
        tick_size: Decimal = Decimal("0.01"),
        max_entry_price: Optional[Decimal] = None,
        min_rr_ratio: Optional[Decimal] = None,
        tp_price: Optional[Decimal] = None,
        sl_price: Optional[Decimal] = None,
    ) -> tuple[bool, str]:
        """
        BOLT v2.1.2 light entry & R:R sanity floor ($0 AI cost in Pre-Gate-2 and
        post-Gate-2 direction check in Gate 3):
        Rejects extreme asymmetric binary traps where entry_price > PM_MAX_ENTRY_PRICE (0.65)
        or implied (tp_price - entry_price) / (entry_price - sl_price) < PM_MIN_RR_RATIO (0.40).
        """
        max_entry = (
            max_entry_price
            if max_entry_price is not None
            else cls.PM_MAX_ENTRY_PRICE
        )
        min_rr = (
            min_rr_ratio
            if min_rr_ratio is not None
            else cls.PM_MIN_RR_RATIO
        )
        if (
            not entry_price.is_finite()
            or entry_price <= Decimal("0")
            or entry_price >= Decimal("1")
        ):
            return False, f"Invalid Polymarket entry price ({entry_price})"
        if entry_price > max_entry:
            return (
                False,
                f"PM entry price {entry_price} exceeds PM_MAX_ENTRY_PRICE ({max_entry})",
            )

        tick = (
            tick_size
            if (tick_size.is_finite() and Decimal("0") < tick_size < Decimal("1"))
            else Decimal("0.01")
        )
        resolved_sl = (
            sl_price
            if sl_price is not None
            else round_polymarket_price(
                max(tick, entry_price * Decimal("0.25")),
                tick_size=tick,
                rounding=ROUND_DOWN,
            )
        )
        if resolved_sl >= entry_price:
            resolved_sl = max(tick, entry_price - tick)
        resolved_tp = (
            tp_price
            if tp_price is not None
            else round_polymarket_price(
                min(Decimal("0.98"), Decimal("1") - tick),
                tick_size=tick,
                rounding=ROUND_DOWN,
            )
        )
        sl_dist = entry_price - resolved_sl
        tp_dist = resolved_tp - entry_price
        if sl_dist <= Decimal("0") or tp_dist <= Decimal("0"):
            return False, "PM degenerate TP/SL bracket"

        implied_rr = tp_dist / sl_dist
        if implied_rr < min_rr:
            return (
                False,
                f"PM implied R:R {float(implied_rr):.3f} below PM_MIN_RR_RATIO ({min_rr})",
            )
        return True, "OK"

    def set_emergency_halt_handler(
        self,
        handler: Optional[Callable[[datetime, str], Coroutine[Any, Any, int]]],
    ) -> None:
        self._on_emergency_halt = handler

    def set_btc_regime(self, regime: Optional[BtcRegimeSnapshotDTO]) -> None:
        self._btc_regime = regime

    def get_btc_regime(self) -> Optional[BtcRegimeSnapshotDTO]:
        return self._btc_regime

    @classmethod
    def check_hyperliquid_sl_distance_bounds(
        cls,
        entry_price: Decimal,
        sl_distance: Decimal,
        min_sl_distance_pct: Optional[Decimal] = None,
        max_sl_distance_pct: Optional[Decimal] = None,
    ) -> tuple[bool, str, str]:
        """
        BOLT v2.1.3 Volatility Cliff & Tight-SL Bounds Guard:
        Rejects Hyperliquid entries whose initial stop distance falls outside
        [HL_MIN_SL_DISTANCE_PCT (0.5%), HL_MAX_SL_DISTANCE_PCT (3.5%)].
        """
        if (
            not entry_price.is_finite()
            or entry_price <= Decimal("0")
            or not sl_distance.is_finite()
            or sl_distance <= Decimal("0")
        ):
            return False, "INVALID_SL_DISTANCE", "Invalid entry_price or sl_distance"
        min_pct = (
            min_sl_distance_pct
            if min_sl_distance_pct is not None
            else cls.HL_MIN_SL_DISTANCE_PCT
        )
        max_pct = (
            max_sl_distance_pct
            if max_sl_distance_pct is not None
            else cls.HL_MAX_SL_DISTANCE_PCT
        )
        sl_pct = sl_distance / entry_price
        if sl_pct > max_pct:
            return (
                False,
                "WIDE_SL_VOLATILITY_REJECT",
                (
                    f"WIDE_SL_VOLATILITY_REJECT: SL distance {float(sl_pct) * 100.0:.2f}% "
                    f"> max {float(max_pct) * 100.0:.2f}%"
                ),
            )
        if sl_pct < min_pct:
            return (
                False,
                "TIGHT_SL_NOISE_REJECT",
                (
                    f"TIGHT_SL_NOISE_REJECT: SL distance {float(sl_pct) * 100.0:.2f}% "
                    f"< min {float(min_pct) * 100.0:.2f}%"
                ),
            )
        return True, "OK", "OK"

    def resolve_tier_risk_pct(
        self,
        conviction_tier: str,
        fallback_risk_multiplier: Decimal = Decimal("1.00"),
        brier_sample_count: int = 0,
        rolling_mean_brier_score: Optional[float] = None,
    ) -> tuple[Decimal, bool]:
        """
        BOLT v2.1.3 Self-Calibrating Tier Risk Resolution:
        - TIER_1_HALF -> TIER1_RISK_PCT (1.00%)
        - TIER_2_FULL -> TIER2_RISK_PCT (1.50%)
        - TIER_3_HIGH -> locked at TIER3_LOCKED_RISK_PCT (1.50%) until
          brier_sample_count >= TIER3_MIN_TRADES_UNLOCK (20) AND
          rolling_mean_brier_score < TIER3_BRIER_UNLOCK_THRESHOLD (0.22),
          at which point it unlocks TIER3_UNLOCKED_RISK_PCT (1.875%).
        """
        tier_norm = (conviction_tier or "").strip().upper()
        if tier_norm == "NONE" or (
            not fallback_risk_multiplier.is_finite()
            or fallback_risk_multiplier <= Decimal("0")
        ):
            return Decimal("0"), False

        tier3_unlocked = (
            int(brier_sample_count) >= self._tier3_min_trades_unlock
            and rolling_mean_brier_score is not None
            and math.isfinite(rolling_mean_brier_score)
            and float(rolling_mean_brier_score) < self._tier3_brier_unlock_threshold
        )
        if tier_norm == "TIER_1_HALF":
            return self._tier1_risk_pct, tier3_unlocked
        if tier_norm == "TIER_2_FULL":
            return self._tier2_risk_pct, tier3_unlocked
        if tier_norm == "TIER_3_HIGH":
            return (
                self._tier3_unlocked_risk_pct
                if tier3_unlocked
                else self._tier3_locked_risk_pct
            ), tier3_unlocked

        return min(self._tier2_risk_pct, self._tier2_risk_pct * fallback_risk_multiplier), tier3_unlocked

    @staticmethod
    def compute_trade_open_risk_usd(trade: TradeRecordDTO) -> Decimal:
        """
        Computes worst-case open downside risk in USD for an OPEN position:
        - Any position with ratchet_stage >= 1 whose stop_loss_price is already at or
          beyond entry_price in the profit direction has $0.00 open downside risk.
        - POLY_STRUCTURAL_ARB paired arb has $0.00 directional downside risk.
        """
        if trade.strategy_type == StrategyType.POLY_STRUCTURAL_ARB:
            return Decimal("0.000000")
        if trade.entry_price <= Decimal("0"):
            return Decimal("0.000000")

        is_long_like = trade.direction in (
            SignalDirection.LONG,
            SignalDirection.BUY_YES,
            SignalDirection.BUY_NO,
        )
        if int(trade.ratchet_stage or 0) >= 1:
            is_protected = (
                (trade.stop_loss_price >= trade.entry_price)
                if is_long_like
                else (trade.stop_loss_price <= trade.entry_price)
            )
            if is_protected:
                return Decimal("0.000000")

        downside = (
            (trade.entry_price - trade.stop_loss_price)
            if is_long_like
            else (trade.stop_loss_price - trade.entry_price)
        )
        if downside <= Decimal("0"):
            return Decimal("0.000000")

        if trade.venue == VenueType.POLYMARKET:
            stake = trade.position_size_usd
            if stake <= Decimal("0"):
                units_pm = (
                    trade.filled_units
                    if trade.filled_units is not None and trade.filled_units > Decimal("0")
                    else trade.position_size_units
                )
                stake = units_pm * trade.entry_price
            return (stake * (downside / trade.entry_price)).quantize(
                Decimal("0.000001"), rounding=ROUND_DOWN
            )

        units = (
            trade.filled_units
            if trade.filled_units is not None and trade.filled_units > Decimal("0")
            else trade.position_size_units
        )
        if units <= Decimal("0"):
            return Decimal("0.000000")
        return (downside * units).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)

    @classmethod
    def compute_portfolio_open_risk_usd(
        cls,
        open_trades: Sequence[TradeRecordDTO],
    ) -> Decimal:
        total = Decimal("0.000000")
        for trade in open_trades:
            total += cls.compute_trade_open_risk_usd(trade)
        return total

    def get_venue_allocation_pct(self, venue: VenueType) -> Decimal:
        if not self._enable_polymarket:
            return Decimal("1.0") if venue == VenueType.HYPERLIQUID else Decimal("0.0")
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

        # Rule 2 check first: Daily Drawdown <= -5.0% persists lockout, cancels/flattens exposure, and unlocks margin
        if drawdown_pct <= self.MAX_DAILY_DRAWDOWN_PCT:
            reason = (
                f"CIRCUIT_BREAKER_ACTIVE: Daily drawdown {drawdown_pct * 100.0:.2f}% <= -5.0%"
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
        brier_sample_count: int = 0,
        rolling_mean_brier_score: Optional[float] = None,
        btc_regime: Optional[BtcRegimeSnapshotDTO] = None,
        max_risk_usd_override: Optional[Decimal] = None,
    ) -> Optional[ApprovedOrderDTO]:
        """
        Calculates exact Hyperliquid position size and stops per Section 6.4 + BOLT v2.1.3:
        - Volatility cliff & tight-SL bounds guard ([0.5%, 3.5%])
        - Self-Calibrating Tier risk fractions (1.00% / 1.50% / locked 1.50% -> unlocked 1.875%)
        - Adaptive BTC 4H Macro Regime soft-scaling (0.50x counter-trend Engine A; never hard-blocks)
        - Portfolio Open-Risk Cap scaling (`max_risk_usd_override`)
        - Exact `szDecimals` lot precision and Hyperliquid 5-sig-fig price rules
        """
        if not Gate2AIVerifier.passes_gate2(verification):
            return None
        if not account_equity_usd.is_finite() or account_equity_usd <= Decimal("0"):
            return None
        if anomaly.atr_14 is None or not anomaly.atr_14.is_finite() or anomaly.atr_14 <= Decimal("0"):
            return None
        if not anomaly.current_price.is_finite() or anomaly.current_price <= Decimal("0"):
            return None

        p_win = verification.estimated_win_probability
        if not math.isfinite(p_win):
            return None

        risk_mult = verification.risk_multiplier
        if not risk_mult.is_finite() or risk_mult <= Decimal("0"):
            return None

        tier_risk_pct, _tier3_unlocked = self.resolve_tier_risk_pct(
            conviction_tier=verification.conviction_tier,
            fallback_risk_multiplier=risk_mult,
            brier_sample_count=brier_sample_count,
            rolling_mean_brier_score=rolling_mean_brier_score,
        )
        if tier_risk_pct <= Decimal("0"):
            return None

        is_mean_rev = anomaly.strategy_type == StrategyType.MEAN_REVERSION_SQUEEZE
        # Engine A protective upper TP ceiling uses RUNNER_MAX_TP_R (default 4.0R) while
        # Gate 2 & Gate 3 EV math stays strictly anchored to TP_SL_RATIO (2.0R).
        eff_tp_ratio = (
            self._tp_sl_ratio_mean_rev if is_mean_rev else self._runner_max_tp_r
        )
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
            return None

        sl_ok, _sl_code, sl_reason = self.check_hyperliquid_sl_distance_bounds(
            entry_price=entry_px_raw,
            sl_distance=delta_sl_raw,
            min_sl_distance_pct=self._hl_min_sl_distance_pct,
            max_sl_distance_pct=self._hl_max_sl_distance_pct,
        )
        if not sl_ok:
            logger.warning(
                "[VETO] Gate 3 rejected Hyperliquid %s: %s",
                anomaly.symbol_or_market_id,
                sl_reason,
            )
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
                return None
        elif anomaly.proposed_direction == SignalDirection.SHORT:
            stop_px_raw = entry_px_raw + delta_sl_raw
            tp_px_raw = entry_px_raw - (eff_tp_ratio * delta_sl_raw)
            if (
                not is_mean_rev
                and tp_px_raw <= Decimal("0")
            ):
                # High-volatility short fallback: keep protective ceiling positive when 4.0R < 0
                tp_px_raw = entry_px_raw - (self._tp_sl_ratio * delta_sl_raw)
            if (
                is_mean_rev
                and anomaly.daily_vwap_price is not None
                and anomaly.daily_vwap_price.is_finite()
                and Decimal("0") < anomaly.daily_vwap_price < entry_px_raw
            ):
                tp_px_raw = max(tp_px_raw, anomaly.daily_vwap_price)
            if tp_px_raw <= Decimal("0"):
                return None
        else:
            return None

        entry_px = round_hyperliquid_price(entry_px_raw, sz_decimals=resolved_sz_decimals)
        stop_px = round_hyperliquid_price(stop_px_raw, sz_decimals=resolved_sz_decimals)
        tp_px = round_hyperliquid_price(tp_px_raw, sz_decimals=resolved_sz_decimals)

        if anomaly.proposed_direction == SignalDirection.LONG:
            if not (Decimal("0") < stop_px < entry_px < tp_px):
                return None
        else:
            if not (Decimal("0") < tp_px < entry_px < stop_px):
                return None

        delta_sl = abs(entry_px - stop_px)
        delta_tp = abs(tp_px - entry_px)
        if delta_sl <= Decimal("0") or delta_tp <= Decimal("0"):
            return None

        # CRITICAL: Engine A EV math MUST stay strictly anchored to TP_SL_RATIO=2.0
        # (never let RUNNER_MAX_TP_R=4.0 inflate EV validation).
        realized_rr = float(delta_tp / delta_sl) if is_mean_rev else float(self._tp_sl_ratio)
        ev_ratio = (p_win * realized_rr) - ((1.0 - p_win) * 1.0)
        if ev_ratio <= 0.0:
            return None

        # BOLT v2.1.3 Adaptive BTC 4H Macro Regime Soft-Scaling (never hard-blocks!)
        active_regime = btc_regime if btc_regime is not None else self._btc_regime
        regime_scale = Decimal("1.00")
        if active_regime is not None and not is_mean_rev:
            if (
                active_regime.state == BtcRegimeState.SEVERE_BEAR
                and anomaly.proposed_direction == SignalDirection.LONG
            ) or (
                active_regime.state == BtcRegimeState.SEVERE_BULL
                and anomaly.proposed_direction == SignalDirection.SHORT
            ):
                regime_scale = self._counter_trend_risk_scale

        target_risk_usd = tier_risk_pct * regime_scale * account_equity_usd
        if max_risk_usd_override is not None:
            target_risk_usd = min(target_risk_usd, max_risk_usd_override)
        if target_risk_usd <= Decimal("0"):
            return None

        risk_usd = target_risk_usd
        units_q = risk_usd / delta_sl
        notional_usd = units_q * entry_px

        max_margin_per_trade = (
            self._max_margin_allocation_per_trade_pct * account_equity_usd
        )
        effective_margin_cap = min(max_margin_per_trade, avail_margin)
        max_notional_usd = min(
            self.MAX_LEVERAGE_MULTIPLIER * account_equity_usd,
            self.MAX_LEVERAGE_MULTIPLIER * effective_margin_cap,
        )
        if notional_usd > max_notional_usd:
            notional_usd = max_notional_usd
            units_q = max_notional_usd / entry_px
            risk_usd = units_q * delta_sl

        units_rounded = units_q.quantize(quantum, rounding=ROUND_DOWN)
        notional_rounded = (units_rounded * entry_px).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        risk_rounded = (units_rounded * delta_sl).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )

        # Enforce $10.00 Hyperliquid minimum order notional floor (only if risk <= 2.5% equity & remaining budget)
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
            max_allowed_risk = (
                self.MAX_FLOOR_SCALED_RISK_PCT * account_equity_usd
            ).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if max_risk_usd_override is not None:
                max_allowed_risk = min(
                    max_allowed_risk,
                    max_risk_usd_override.quantize(Decimal("0.01"), rounding=ROUND_DOWN),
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
                logger.warning(
                    "[WARN] Insufficient equity for exchange minimum notional on %s "
                    "(equity=$%s, min_notional=$%s, scaled_risk=$%s > max_risk=$%s)",
                    anomaly.symbol_or_market_id,
                    account_equity_usd,
                    self._hl_min_order_usd,
                    scaled_risk,
                    max_allowed_risk,
                )
                return None

        if units_rounded <= Decimal("0"):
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
            risk_multiplier=risk_mult,
        )

    def size_polymarket_order(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        account_equity_usd: Decimal,
        available_margin_usd: Optional[Decimal] = None,
        max_risk_usd_override: Optional[Decimal] = None,
    ) -> Optional[ApprovedOrderDTO]:
        """
        Calculates Polymarket position sizing across both BOLT v2.0 modes:
        - Mode 1 (`POLY_STRUCTURAL_ARB`): Zero-AI paired CLOB ask arb (`best_ask_yes + best_ask_no < 0.985`),
          sizing safely within <= 5% equity per leg and available margin.
        - Mode 2 (`POLY_EVENT_SNIPER`): Dual-sided (`BUY_YES` vs `BUY_NO`) Quarter-Kelly sizing
          with realistic `POLYMARKET_MIN_EDGE` (default 0.06), strict 5.0% max bankroll cap,
          minimum 5 shares and $1.00 notional floor, dynamic `minimum_tick_size` rounding,
          and fail-closed `no_token_id` validation for `BUY_NO`.
        """
        if not Gate2AIVerifier.passes_gate2(verification):
            return None
        if not account_equity_usd.is_finite() or account_equity_usd <= Decimal("0"):
            return None
        if not math.isfinite(verification.estimated_win_probability):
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

        macro_theme = self.extract_polymarket_macro_theme(
            anomaly.asset_name_or_question,
            anomaly.symbol_or_market_id,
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
                return None
            combined_ask = ask_yes + ask_no
            if combined_ask >= self.MAX_PM_ARB_COMBINED_ASK:
                return None
            if not anomaly.target_token_id or not anomaly.no_token_id:
                return None

            per_leg_cap_usd = self.MAX_POLYMARKET_BANKROLL_PCT * account_equity_usd
            pair_margin_cap_usd = min(per_leg_cap_usd * Decimal("2"), avail_margin)
            if anomaly.arb_top_book_depth_usd is not None and anomaly.arb_top_book_depth_usd > Decimal("0"):
                per_leg_cap_usd = min(per_leg_cap_usd, anomaly.arb_top_book_depth_usd)
                pair_margin_cap_usd = min(pair_margin_cap_usd, per_leg_cap_usd * Decimal("2"))

            if per_leg_cap_usd < self.POLYMARKET_MIN_ORDER_USD or pair_margin_cap_usd < self.POLYMARKET_MIN_ORDER_USD:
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
                macro_theme=macro_theme,
            )

        p_model = Decimal(f"{verification.estimated_win_probability:.6f}")
        p_yes = anomaly.current_price
        if not p_yes.is_finite() or not (Decimal("0") < p_yes < Decimal("1")):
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
                logger.warning(
                    "[WARN] Rejecting Polymarket BUY_NO on %s: missing no_token_id (refusing YES fallback)",
                    anomaly.symbol_or_market_id,
                )
                return None
            target_token = anomaly.no_token_id
        else:
            return None

        entry_px = round_polymarket_price(cost_c_raw, tick_size=tick, rounding=ROUND_DOWN)
        denom = Decimal("1.0") - entry_px
        if denom <= Decimal("0") or entry_px <= Decimal("0"):
            return None

        # Preserve wide -75% binary SL (0.25 * entry_price) and fair-value convergence TP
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

        # Strict entry & implied R:R sanity floor on final resolved direction (BUY_YES or BUY_NO)
        ok_sanity, sanity_reason = self.check_polymarket_entry_and_rr_sanity(
            entry_price=entry_px,
            tick_size=tick,
            max_entry_price=self._pm_max_entry_price,
            min_rr_ratio=self._pm_min_rr_ratio,
            tp_price=tp_px,
            sl_price=stop_px,
        )
        if not ok_sanity:
            logger.warning(
                "[WARN] Rejecting Polymarket %s on %s: %s",
                direction.value,
                anomaly.symbol_or_market_id,
                sanity_reason,
            )
            return None

        kelly_f = self.KELLY_FRACTION * (edge / denom)
        if kelly_f <= Decimal("0"):
            return None

        # BOLT v2.1.2/v2.1.3 Risk-Based Polymarket Sizing:
        # stake_usd = min(quarter_kelly_usd, risk_usd / sl_distance_pct, equity * 0.03)
        # bounding max SL loss <= 2.0% equity (and remaining portfolio open-risk budget) & max stake <= 3.0% equity.
        sl_distance_pct = (entry_px - stop_px) / entry_px
        if sl_distance_pct <= Decimal("0"):
            return None
        max_risk_usd = self.MAX_POLYMARKET_RISK_PCT * account_equity_usd
        if max_risk_usd_override is not None:
            max_risk_usd = min(max_risk_usd, max_risk_usd_override)
        if max_risk_usd <= Decimal("0"):
            return None
        risk_bounded_stake_usd = max_risk_usd / sl_distance_pct
        equity_stake_cap_usd = self.MAX_POLYMARKET_STAKE_PCT * account_equity_usd
        hard_cap_usd = min(
            risk_bounded_stake_usd,
            equity_stake_cap_usd,
            avail_margin,
        ).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if hard_cap_usd < self.POLYMARKET_MIN_ORDER_USD:
            logger.warning(
                "[WARN] Insufficient risk-bounded stake cap/margin on Polymarket %s (hard_cap=$%s)",
                anomaly.symbol_or_market_id,
                hard_cap_usd,
            )
            return None

        quarter_kelly_usd = kelly_f * account_equity_usd
        position_usd = min(quarter_kelly_usd, hard_cap_usd).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        if position_usd <= Decimal("0"):
            return None

        units = (position_usd / entry_px).quantize(Decimal("0.01"), rounding=ROUND_DOWN)

        # Minimum shares & $1.00 notional floor strictly bounded by risk & 3% stake cap
        min_units_for_notional = (self.POLYMARKET_MIN_ORDER_USD / entry_px).quantize(
            Decimal("0.01"), rounding=ROUND_CEILING
        )
        min_units_required = max(self._polymarket_min_shares, min_units_for_notional)
        min_floor_usd = (min_units_required * entry_px).quantize(
            Decimal("0.01"), rounding=ROUND_CEILING
        )

        if units < min_units_required or position_usd < self.POLYMARKET_MIN_ORDER_USD:
            if min_floor_usd <= hard_cap_usd:
                units = min_units_required
                position_usd = (units * entry_px).quantize(
                    Decimal("0.01"), rounding=ROUND_DOWN
                )
            else:
                logger.warning(
                    "[WARN] Polymarket floor ($%s for %s shares) exceeds risk-bounded stake cap ($%s) on %s",
                    min_floor_usd,
                    min_units_required,
                    hard_cap_usd,
                    anomaly.symbol_or_market_id,
                )
                return None

        if (
            units < self._polymarket_min_shares
            or position_usd < self.POLYMARKET_MIN_ORDER_USD
            or position_usd > hard_cap_usd
        ):
            return None

        risk_usd = ((entry_px - stop_px) * units).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        ev_ratio = float(edge / entry_px)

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
            risk_multiplier=verification.risk_multiplier,
            macro_theme=macro_theme,
        )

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
        Section 6.4 Trailing Stop rule (v2.0):
        Once unrealized profit reaches +be_mult * Delta_SL (where Delta_SL = sl_mult * ATR_14),
        automatically move Stop-Loss to Breakeven (EntryPrice +/- (roundtrip fees + 4 bps slippage buffer)),
        rounded strictly to Hyperliquid tick/sig-fig rules when `sz_decimals` is provided.
        """
        be_mult = (
            trailing_be_multiplier
            if trailing_be_multiplier is not None
            else cls.TRAILING_BE_MULTIPLIER
        )
        slip_buf = (
            slippage_buffer
            if slippage_buffer is not None
            else cls.TRAILING_BE_SLIPPAGE_BUFFER
        )
        sl_mult = (
            atr_stop_multiplier
            if atr_stop_multiplier is not None
            else cls.ATR_STOP_MULTIPLIER
        )
        delta_sl = sl_mult * atr_14
        trigger_dist = be_mult * delta_sl
        total_buffer = entry_price * (fee_rate + slip_buf)

        if direction == SignalDirection.LONG:
            if current_price - entry_price >= trigger_dist:
                raw_be = entry_price + total_buffer
                be_stop = (
                    round_hyperliquid_price(raw_be, sz_decimals=sz_decimals)
                    if sz_decimals is not None
                    else raw_be.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
                )
                if be_stop > current_stop_loss:
                    return be_stop
        elif direction == SignalDirection.SHORT:
            if entry_price - current_price >= trigger_dist:
                raw_be = entry_price - total_buffer
                if raw_be <= Decimal("0"):
                    return None
                be_stop = (
                    round_hyperliquid_price(raw_be, sz_decimals=sz_decimals)
                    if sz_decimals is not None
                    else raw_be.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
                )
                if be_stop < current_stop_loss:
                    return be_stop
        return None

    async def evaluate_and_size(
        self,
        anomaly: MarketAnomalyDTO,
        verification: AIVerificationResultDTO,
        account_equity_usd: Optional[Decimal] = None,
        available_margin_usd: Optional[Decimal] = None,
        unrealized_pnl_usd: Decimal = Decimal("0.0"),
        now_utc: Optional[datetime] = None,
        btc_regime: Optional[BtcRegimeSnapshotDTO] = None,
    ) -> Optional[ApprovedOrderDTO]:
        """
        Full Gate 3 pipeline: reads dynamic account_ledger, enforces Polymarket feature flag,
        blocks duplicate/conflicting symbols and 4h post-SL whipsaw cooldowns, checks
        Portfolio Total Open-Risk Cap (6.0%) and persistent Circuit Breaker, resolves
        Self-Calibrating Brier tiers + BTC 4H Regime soft-scaling, then sizes the order.
        """
        ref_now = now_utc or datetime.now(timezone.utc)
        if anomaly.venue == VenueType.POLYMARKET and not self._enable_polymarket:
            logger.info(
                "[VETO] Gate 3 blocked Polymarket %s: ENABLE_POLYMARKET=false",
                anomaly.symbol_or_market_id,
            )
            return None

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

        open_trades: list[TradeRecordDTO] = []
        if self._trade_repo is not None:
            # BOLT v2.1.3 Per-Symbol Post-SL Whipsaw Cooldown (genuine CLOSED_SL only)
            if (
                self._symbol_sl_cooldown_hours > 0
                and hasattr(self._trade_repo, "get_last_stop_loss_closed_at")
            ):
                last_sl_dt = await self._trade_repo.get_last_stop_loss_closed_at(
                    anomaly.symbol_or_market_id
                )
                if last_sl_dt is not None:
                    elapsed = ref_now - last_sl_dt
                    if elapsed < timedelta(hours=self._symbol_sl_cooldown_hours):
                        logger.info(
                            "[VETO] Gate 3 SL_WHIPSAW_COOLDOWN on %s: last CLOSED_SL %.1fh ago (< %dh)",
                            anomaly.symbol_or_market_id,
                            elapsed.total_seconds() / 3600.0,
                            self._symbol_sl_cooldown_hours,
                        )
                        if self._telemetry_bus is not None:
                            self._telemetry_bus.emit(
                                venue=anomaly.venue.value,
                                symbol=anomaly.symbol_or_market_id,
                                strategy=anomaly.strategy_type.value,
                                stage="GATE3_RISK",
                                outcome="DROP",
                                direction=anomaly.proposed_direction.value,
                                reason=(
                                    f"SL_WHIPSAW_COOLDOWN: last CLOSED_SL "
                                    f"{elapsed.total_seconds() / 3600.0:.1f}h ago (< {self._symbol_sl_cooldown_hours}h)"
                                ),
                                metrics={"drop_code": "SL_WHIPSAW_COOLDOWN"},
                                ts_utc=ref_now,
                            )
                        return None

            open_trades = await self._trade_repo.list_open_trades()
            if len(open_trades) >= self._max_concurrent_open_positions:
                logger.info(
                    "[VETO] Gate 3 blocked order for %s: open positions (%d) >= max (%d)",
                    anomaly.symbol_or_market_id,
                    len(open_trades),
                    self._max_concurrent_open_positions,
                )
                if self._telemetry_bus is not None:
                    self._telemetry_bus.emit(
                        venue=anomaly.venue.value,
                        symbol=anomaly.symbol_or_market_id,
                        strategy=anomaly.strategy_type.value,
                        stage="GATE3_RISK",
                        outcome="DROP",
                        direction=anomaly.proposed_direction.value,
                        reason=f"Max concurrent open positions reached ({len(open_trades)}/{self._max_concurrent_open_positions})",
                        metrics={"open_positions": len(open_trades)},
                        ts_utc=now_utc,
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
                if self._telemetry_bus is not None:
                    self._telemetry_bus.emit(
                        venue=anomaly.venue.value,
                        symbol=anomaly.symbol_or_market_id,
                        strategy=anomaly.strategy_type.value,
                        stage="GATE3_RISK",
                        outcome="DROP",
                        direction=anomaly.proposed_direction.value,
                        reason="Duplicate/conflicting open position on symbol",
                        ts_utc=now_utc,
                    )
                return None

            # BOLT v2.1.2 Same-Theme Polymarket Lock: max 1 active Polymarket position per normalized macro_theme
            # (never restricts Hyperliquid positions).
            if anomaly.venue == VenueType.POLYMARKET:
                cand_theme = self.extract_polymarket_macro_theme(
                    anomaly.asset_name_or_question,
                    anomaly.symbol_or_market_id,
                )
                for open_t in open_trades:
                    if open_t.venue != VenueType.POLYMARKET:
                        continue
                    existing_theme = open_t.macro_theme or self.extract_polymarket_macro_theme(
                        "", open_t.symbol_or_market_id
                    )
                    if existing_theme == cand_theme:
                        logger.info(
                            "[VETO] Gate 3 blocked Polymarket %s: active same-theme exposure (%s on %s)",
                            anomaly.symbol_or_market_id,
                            cand_theme,
                            open_t.symbol_or_market_id,
                        )
                        if self._telemetry_bus is not None:
                            self._telemetry_bus.emit(
                                venue=anomaly.venue.value,
                                symbol=anomaly.symbol_or_market_id,
                                strategy=anomaly.strategy_type.value,
                                stage="GATE3_RISK",
                                outcome="DROP",
                                direction=anomaly.proposed_direction.value,
                                reason=f"Same-theme Polymarket lock active ({cand_theme})",
                                metrics={"macro_theme": cand_theme},
                                ts_utc=now_utc,
                            )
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
            if self._telemetry_bus is not None:
                self._telemetry_bus.emit(
                    venue=anomaly.venue.value,
                    symbol=anomaly.symbol_or_market_id,
                    strategy=anomaly.strategy_type.value,
                    stage="GATE3_RISK",
                    outcome="DROP",
                    direction=anomaly.proposed_direction.value,
                    reason=f"Venue allocation cap reached (rem=${venue_remaining_margin:.2f} < min=${min_venue_margin:.2f})",
                    metrics={"venue_remaining_margin": venue_remaining_margin},
                    ts_utc=now_utc,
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
            if self._telemetry_bus is not None:
                self._telemetry_bus.emit(
                    venue=anomaly.venue.value,
                    symbol=anomaly.symbol_or_market_id,
                    strategy=anomaly.strategy_type.value,
                    stage="GATE3_RISK",
                    outcome="DROP",
                    direction=anomaly.proposed_direction.value,
                    reason=f"Circuit breaker active: {cb_state.reason}",
                    ts_utc=now_utc,
                )
            return None

        # BOLT v2.1.3 Portfolio Total Open-Risk Cap (6.0% equity; BE-ratcheted positions count as $0)
        max_portfolio_risk_usd = resolved_equity * self._max_portfolio_open_risk_pct
        current_open_risk_usd = self.compute_portfolio_open_risk_usd(open_trades)
        remaining_risk_budget = max(
            Decimal("0.000000"), max_portfolio_risk_usd - current_open_risk_usd
        )
        min_risk_floor_usd = resolved_equity * self.MIN_PORTFOLIO_RISK_SCALING_FLOOR_PCT
        if (
            anomaly.strategy_type != StrategyType.POLY_STRUCTURAL_ARB
            and remaining_risk_budget < min_risk_floor_usd
        ):
            logger.info(
                "[VETO] PORTFOLIO_RISK_CAP_REACHED on %s: open_risk=$%.2f / max=$%.2f (rem=$%.2f < floor=$%.2f)",
                anomaly.symbol_or_market_id,
                current_open_risk_usd,
                max_portfolio_risk_usd,
                remaining_risk_budget,
                min_risk_floor_usd,
            )
            if self._telemetry_bus is not None:
                self._telemetry_bus.emit(
                    venue=anomaly.venue.value,
                    symbol=anomaly.symbol_or_market_id,
                    strategy=anomaly.strategy_type.value,
                    stage="GATE3_RISK",
                    outcome="DROP",
                    direction=anomaly.proposed_direction.value,
                    reason=(
                        f"PORTFOLIO_RISK_CAP_REACHED: open_risk=${current_open_risk_usd:.2f} / "
                        f"${max_portfolio_risk_usd:.2f}"
                    ),
                    metrics={
                        "drop_code": "RISK_CAP",
                        "open_risk_usd": round(float(current_open_risk_usd), 4),
                        "max_risk_usd": round(float(max_portfolio_risk_usd), 4),
                        "remaining_risk_budget": round(float(remaining_risk_budget), 4),
                    },
                    ts_utc=ref_now,
                )
            return None

        brier_sample_count = 0
        rolling_mean_brier: Optional[float] = None
        if self._brier_repo is not None:
            if hasattr(self._brier_repo, "get_brier_calibration_stats"):
                brier_sample_count, rolling_mean_brier = (
                    await self._brier_repo.get_brier_calibration_stats()
                )
            else:
                rolling_mean_brier = await self._brier_repo.get_mean_brier_score()

        order: Optional[ApprovedOrderDTO] = None
        if anomaly.venue == VenueType.HYPERLIQUID:
            order = self.size_hyperliquid_order(
                anomaly=anomaly,
                verification=verification,
                account_equity_usd=resolved_equity,
                available_margin_usd=effective_available_margin,
                brier_sample_count=brier_sample_count,
                rolling_mean_brier_score=rolling_mean_brier,
                btc_regime=btc_regime if btc_regime is not None else self._btc_regime,
                max_risk_usd_override=remaining_risk_budget,
            )
        elif anomaly.venue == VenueType.POLYMARKET:
            order = self.size_polymarket_order(
                anomaly=anomaly,
                verification=verification,
                account_equity_usd=resolved_equity,
                available_margin_usd=effective_available_margin,
                max_risk_usd_override=remaining_risk_budget,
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
                    },
                    ts_utc=now_utc,
                )
            else:
                self._telemetry_bus.emit(
                    venue=anomaly.venue.value,
                    symbol=anomaly.symbol_or_market_id,
                    strategy=anomaly.strategy_type.value,
                    stage="GATE3_RISK",
                    outcome="DROP",
                    direction=anomaly.proposed_direction.value,
                    reason="Order rejected by notional/margin/floor/EV sizing guard",
                    metrics={
                        "equity_usd": resolved_equity,
                        "available_margin_usd": effective_available_margin,
                    },
                    ts_utc=now_utc,
                )
        return order
