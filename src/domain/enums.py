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
    CLOSED_BE = "CLOSED_BE"
    CLOSED_SL = "CLOSED_SL"
    CLOSED_MANUAL = "CLOSED_MANUAL"
    CANCELLED = "CANCELLED"


CLOSED_ORDER_STATUSES = (
    OrderStatus.CLOSED_TP,
    OrderStatus.CLOSED_TP_TRAIL,
    OrderStatus.CLOSED_BE,
    OrderStatus.CLOSED_SL,
    OrderStatus.CLOSED_MANUAL,
)


class StrategyType(str, Enum):
    MOMENTUM_BREAKOUT = "MOMENTUM_BREAKOUT"
    MEAN_REVERSION_SQUEEZE = "MEAN_REVERSION_SQUEEZE"
    POLY_EVENT_SNIPER = "POLY_EVENT_SNIPER"
    POLY_STRUCTURAL_ARB = "POLY_STRUCTURAL_ARB"


class BtcRegimeState(str, Enum):
    SEVERE_BEAR = "SEVERE_BEAR"
    NEUTRAL = "NEUTRAL"
    SEVERE_BULL = "SEVERE_BULL"
