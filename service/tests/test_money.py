from decimal import Decimal

from app.money import (
    CurrencyTable,
    line_amount_minor,
    round_half_up,
    to_minor,
    to_scaled_quantity,
)


def test_minor_units_use_half_up_at_exact_boundary() -> None:
    assert to_minor(Decimal("1.005"), 2) == 101
    assert to_minor(Decimal("1.0049"), 2) == 100
    assert to_minor(Decimal("-1.005"), 2) == -101


def test_round_half_up_does_not_use_bankers_rounding() -> None:
    assert round_half_up(Decimal("2.5")) == 3
    assert round_half_up(Decimal("3.5")) == 4
    assert round_half_up(Decimal("-2.5")) == -3


def test_quantity_is_scaled_to_four_decimal_places_with_half_up() -> None:
    assert to_scaled_quantity(Decimal("1.23444")) == 12344
    assert to_scaled_quantity(Decimal("1.23445")) == 12345


def test_line_amount_multiplies_integers_before_half_up() -> None:
    assert line_amount_minor(20_000, 15_000) == 30_000
    assert line_amount_minor(5_000, 1) == 1
    assert line_amount_minor(4_999, 1) == 0


def test_currency_table_is_explicit_and_case_sensitive() -> None:
    table = CurrencyTable.load()

    assert table.exponent("USD") == 2
    assert table.exponent("JPY") == 0
    assert table.exponent("BHD") == 3
    assert table.exponent("usd") is None
    assert table.exponent("ZZZ") is None