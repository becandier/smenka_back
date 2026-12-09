import pytest

from src.app.utils.money import format_money

NB = " "  # неразрывный пробел: разделитель тысяч и перед валютой


@pytest.mark.parametrize(
    ("amount_minor", "currency", "expected"),
    [
        (50000, "RUB", f"500{NB}₽"),
        (150000, "RUB", f"1{NB}500{NB}₽"),
        (123456789, "RUB", f"1{NB}234{NB}567,89{NB}₽"),
        (50, "RUB", f"0,50{NB}₽"),
        (5, "RUB", f"0,05{NB}₽"),
        (0, "RUB", f"0{NB}₽"),
        (2050, "USD", f"20,50{NB}USD"),
        (100000000, "EUR", f"1{NB}000{NB}000{NB}EUR"),
        (-150050, "RUB", f"-1{NB}500,50{NB}₽"),
    ],
)
def test_format_money(amount_minor: int, currency: str, expected: str) -> None:
    assert format_money(amount_minor, currency) == expected


def test_format_money_has_no_breakable_spaces() -> None:
    assert " " not in format_money(123456789, "RUB")
