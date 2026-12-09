"""Форматирование денежных сумм для текстов, которые видит человек (уведомления)."""

_CURRENCY_SIGNS = {"RUB": "₽"}


def format_money(amount_minor: int, currency: str) -> str:
    """Сумма в копейках → «1 500 ₽» / «1 500,50 ₽» / «20 USD».

    Копейки показываются только если они есть (через запятую), тысячи отделяются
    пробелом; `RUB` — знаком «₽», остальные валюты — кодом.
    """
    sign = "-" if amount_minor < 0 else ""
    major, minor = divmod(abs(amount_minor), 100)
    number = f"{major:,}".replace(",", " ")
    if minor:
        number = f"{number},{minor:02d}"
    return f"{sign}{number} {_CURRENCY_SIGNS.get(currency, currency)}"
