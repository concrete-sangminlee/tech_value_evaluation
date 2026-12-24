"""금액 표시 자릿수.

자릿수는 단위마다 다르다. 억원은 소수 첫째 자리까지만 쓰면 1천만원 단위로 뭉개지므로 셋째 자리
(10만원)까지 쓰고, 나머지 단위는 첫째 자리까지 쓴다. 보고서·화면·경고 문구가 모두 이 함수를 쓴다.
"""

from __future__ import annotations

from .models import CurrencyUnit


def money_decimals(unit: CurrencyUnit | str) -> int:
    return 3 if unit == CurrencyUnit.HUNDRED_MILLION_WON else 1


def format_money(value: float, unit: CurrencyUnit | str) -> str:
    """단위에 맞는 자릿수로 쓴 금액 (단위 이름은 붙이지 않는다)."""
    return f"{value:,.{money_decimals(unit)}f}"


def money_tolerance(unit: CurrencyUnit | str) -> float:
    """표시 반올림으로 생기는 가장 큰 차이 (마지막 표시 자리의 절반)."""
    return 0.5 / 10.0 ** money_decimals(unit)
