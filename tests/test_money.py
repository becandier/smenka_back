import pytest

from src.app.utils.money import format_money


@pytest.mark.parametrize(
    ("amount_minor", "currency", "expected"),
    [
        (50000, "RUB", "500 ₽"),
        (150000, "RUB", "1 500 ₽"),
        (123456789, "RUB", "1 234 567,89 ₽"),
        (50, "RUB", "0,50 ₽"),
        (5, "RUB", "0,05 ₽"),
        (0, "RUB", "0 ₽"),
        (2050, "USD", "20,50 USD"),
        (100000000, "EUR", "1 000 000 EUR"),
        (-150050, "RUB", "-1 500,50 ₽"),
    ],
)
def test_format_money(amount_minor: int, currency: str, expected: str) -> None:
    assert format_money(amount_minor, currency) == expected
