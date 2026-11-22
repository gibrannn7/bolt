from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from typing import Optional


def safe_decimal(value: object, default: Decimal = Decimal("0")) -> Decimal:
    """Safely parses any numeric or string value into a finite Decimal."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, Decimal):
        return value if value.is_finite() else default
    raw = str(value).strip()
    if not raw:
        return default
    try:
        dec = Decimal(raw)
        return dec if dec.is_finite() else default
    except (InvalidOperation, ValueError):
        return default


def hyperliquid_size_quantum(
    sz_decimals: Optional[int] = None,
    fallback_step: Decimal = Decimal("0.01"),
) -> Decimal:
    """
    Returns the exact Hyperliquid lot-size step as a Decimal.
    - When `sz_decimals` is provided (including 0 for integer lots like DOGE/kPEPE/HPOS),
      returns Decimal('1') for sz_decimals == 0 and Decimal('10') ** (-sz_decimals) otherwise.
    - Never corrupts Decimal('1') into Decimal('0.1').
    """
    if sz_decimals is not None:
        if sz_decimals <= 0:
            return Decimal("1")
        return Decimal("10") ** (-sz_decimals)

    if not fallback_step.is_finite() or fallback_step <= Decimal("0"):
        return Decimal("0.0001")
    if fallback_step >= Decimal("1"):
        return Decimal("1")
    return fallback_step


def infer_sz_decimals_from_step(
    sz_decimals: Optional[int] = None,
    sz_decimals_or_tick: Decimal = Decimal("0.01"),
) -> int:
    """Infers Hyperliquid integer szDecimals when only a step Decimal was supplied."""
    if sz_decimals is not None:
        return max(0, int(sz_decimals))
    if not sz_decimals_or_tick.is_finite() or sz_decimals_or_tick <= Decimal("0"):
        return 2
    if sz_decimals_or_tick >= Decimal("1"):
        return 0
    exp = sz_decimals_or_tick.normalize().as_tuple().exponent
    if isinstance(exp, int) and exp < 0:
        return -exp
    return 0


def round_hyperliquid_price(
    price: Decimal,
    sz_decimals: int,
    is_spot: bool = False,
) -> Decimal:
    """
    Enforces Hyperliquid's official price formatting rules:
    1. Integer prices are always valid regardless of significant figures.
    2. Non-integer prices may have at most 5 significant figures.
    3. Decimal places may never exceed (6 - szDecimals) for perps or (8 - szDecimals) for spot.
    """
    if not price.is_finite() or price <= Decimal("0"):
        raise ValueError(f"Hyperliquid price must be positive and finite, got {price}")

    max_decimals = max(0, (8 if is_spot else 6) - max(0, int(sz_decimals)))

    # Integer prices (or prices >= 100,000 where 5 sig figs would be coarser than integer tick 1)
    # are valid at integer precision on Hyperliquid.
    if price == price.to_integral_value() or price >= Decimal("100000"):
        return price.quantize(Decimal("1"), rounding=ROUND_HALF_UP)

    dec_step = Decimal("1") if max_decimals == 0 else Decimal("10") ** (-max_decimals)
    # 5 significant figures step: 10^(floor(log10(price)) - 4)
    sig_exp = price.adjusted() - 4
    sig_step = Decimal("10") ** sig_exp if sig_exp < 0 else Decimal("1")

    effective_step = max(dec_step, sig_step)
    rounded = price.quantize(effective_step, rounding=ROUND_HALF_UP)

    # Re-verify significant digits in case ROUND_HALF_UP crossed a power-of-10 boundary
    if rounded != rounded.to_integral_value() and rounded < Decimal("100000"):
        post_sig_exp = rounded.adjusted() - 4
        post_sig_step = Decimal("10") ** post_sig_exp if post_sig_exp < 0 else Decimal("1")
        post_step = max(dec_step, post_sig_step)
        if post_step > effective_step:
            rounded = rounded.quantize(post_step, rounding=ROUND_HALF_UP)

    # Strip trailing insignificant zeros without using scientific notation
    normalized = rounded.normalize()
    if normalized == normalized.to_integral_value():
        return normalized.quantize(Decimal("1"))
    return normalized


def round_polymarket_price(
    price: Decimal,
    tick_size: Decimal = Decimal("0.01"),
    rounding: str = ROUND_DOWN,
) -> Decimal:
    """
    Rounds a Polymarket CLOB binary outcome price strictly to `tick_size`
    within valid open bounds [tick_size, 1 - tick_size].
    """
    tick = tick_size if (tick_size.is_finite() and Decimal("0") < tick_size < Decimal("1")) else Decimal("0.01")
    min_px = tick
    max_px = Decimal("1") - tick
    clamped = min(max_px, max(min_px, price))
    steps = (clamped / tick).to_integral_value(rounding=rounding)
    result = (steps * tick).quantize(tick)
    return min(max_px, max(min_px, result))
