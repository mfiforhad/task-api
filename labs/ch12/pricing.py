from decimal import ROUND_HALF_UP, Decimal

_CENT = Decimal("0.01")


def apply_discount(amount: Decimal, percent: int) -> Decimal:
    """Return the price after applying a whole-percent discount.

    Raises ``ValueError`` for a negative amount or a percentage outside 0-100.
    """
    if amount < 0:
        raise ValueError("amount must be non-negative")
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    discount = (amount * Decimal(percent) / Decimal(100)).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    return amount - discount
