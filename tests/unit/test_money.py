"""Amounts in Minor Units, written for people (display only)."""

from railbench.common.money import format_amount


def test_amounts_are_written_by_integer_arithmetic() -> None:
    assert format_amount(123_456, "USD") == "1,234.56 USD"
    assert format_amount(-5, "USD") == "-0.05 USD"
    assert format_amount(0, "USD") == "0.00 USD"
    assert format_amount(1_500_000, "USDC") == "1.500000 USDC"
