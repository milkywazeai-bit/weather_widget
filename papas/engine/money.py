from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR

CENT = Decimal("0.01")


def D(x) -> Decimal:
    """Convert to Decimal without float noise."""
    return x if isinstance(x, Decimal) else Decimal(str(x))


def cents(x) -> Decimal:
    """Round half-up to cents (as the author's spreadsheet does)."""
    return D(x).quantize(CENT, rounding=ROUND_HALF_UP)


def floor_shares(amount, price) -> int:
    price = D(price)
    if price <= 0:
        return 0
    return int((D(amount) / price).to_integral_value(rounding=ROUND_FLOOR))
