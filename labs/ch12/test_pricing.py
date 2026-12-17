from decimal import Decimal

import pytest
from hypothesis import given, strategies as st

from labs.ch12.pricing import apply_discount


@given(
    amount=st.decimals(min_value=Decimal("0"), max_value=Decimal("100000"), places=2),
    percent=st.integers(min_value=0, max_value=100),
)
def test_result_stays_between_zero_and_amount(amount: Decimal, percent: int) -> None:
    result = apply_discount(amount, percent)
    assert Decimal("0") <= result <= amount


@given(amount=st.decimals(min_value=Decimal("0"), max_value=Decimal("100000"), places=2))
def test_zero_percent_is_identity(amount: Decimal) -> None:
    assert apply_discount(amount, 0) == amount


@given(amount=st.decimals(min_value=Decimal("0"), max_value=Decimal("100000"), places=2))
def test_full_discount_is_zero(amount: Decimal) -> None:
    assert apply_discount(amount, 100) == Decimal("0")


@pytest.mark.parametrize("percent", [-1, 101, 1000])
def test_out_of_range_percent_raises(percent: int) -> None:
    with pytest.raises(ValueError):
        apply_discount(Decimal("10.00"), percent)


def test_negative_amount_raises() -> None:
    with pytest.raises(ValueError):
        apply_discount(Decimal("-1.00"), 10)
