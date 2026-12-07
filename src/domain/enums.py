from enum import Enum


class VenueType(str, Enum):
    HYPERLIQUID = "HYPERLIQUID"
    POLYMARKET = "POLYMARKET"


class SignalDirection(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    BUY_YES = "BUY_YES"
    BUY_NO = "BUY_NO"
    NEUTRAL = "NEUTRAL"


class ExecutionMode(str, Enum):
    PAPER = "PAPER"
    SEMI_AUTO = "SEMI_AUTO"
    FULL_AUTO = "FULL_AUTO"


class OrderStatus(str, Enum):
    OPEN = "OPEN"
    CLOSED_TP = "CLOSED_TP"
    CLOSED_TP_TRAIL = "CLOSED_TP_TRAIL"
    CLOSED_TP_RUNNER = "CLOSED_TP_RUNNER"
    CLOSED_BE = "CLOSED_BE"
    CLOSED_SL = "CLOSED_SL"
    CLOSED_MANUAL = "CLOSED_MANUAL"
    CANCELLED = "CANCELLED"


CLOSED_ORDER_STATUSES = (
    OrderStatus.CLOSED_TP,
    OrderStatus.CLOSED_TP_TRAIL,
    OrderStatus.CLOSED_TP_RUNNER,
    OrderStatus.CLOSED_BE,
    OrderStatus.CLOSED_SL,
    OrderStatus.CLOSED_MANUAL,
)


class StrategyType(str, Enum):
    MOMENTUM_BREAKOUT = "MOMENTUM_BREAKOUT"
    MEAN_REVERSION_SQUEEZE = "MEAN_REVERSION_SQUEEZE"
    CROSS_SECTIONAL_ROTATION = "CROSS_SECTIONAL_ROTATION"
    POLY_EVENT_SNIPER = "POLY_EVENT_SNIPER"
    POLY_STRUCTURAL_ARB = "POLY_STRUCTURAL_ARB"


class BtcRegimeState(str, Enum):
    SEVERE_BEAR = "SEVERE_BEAR"
    NEUTRAL = "NEUTRAL"
    SEVERE_BULL = "SEVERE_BULL"


class RiskRegimeMode(str, Enum):
    DEFENSE = "DEFENSE"
    BASE = "BASE"
    BEAST_1 = "BEAST_1"
    BEAST_2 = "BEAST_2"


class MacroBias(str, Enum):
    RISK_ON = "RISK_ON"
    NEUTRAL = "NEUTRAL"
    RISK_OFF = "RISK_OFF"
    PANIC = "PANIC"


class ExecutionOrderType(str, Enum):
    MAKER = "MAKER"
    TAKER_FALLBACK = "TAKER_FALLBACK"
