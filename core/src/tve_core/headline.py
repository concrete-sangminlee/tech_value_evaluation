"""가치 산정 결과를 한 줄로 적는 말: 화면 알림, 단계 표, 발행 확인 화면이 같은 값을 쓴다.

여러 방법을 적용한 평가에서 기술요소법 값이 최종 평가액처럼 보이지 않게, 어떤 값인지 함께 적는다.
"""

from __future__ import annotations

from tve_engine.models import ValuationResult
from tve_engine.money import format_money

CONCLUSION_LABELS = {"weighted": "가중평균", "selected": "방법 채택", "manual": "평가자 결정"}


def other_methods(result: ValuationResult) -> bool:
    """기술요소법 말고도 엔진이 계산한 방법이 있는가."""
    return any((result.royalty, result.rnpv, result.cost, result.market))


def value_label(result: ValuationResult) -> str:
    """대표 값의 이름. 결론 방식을 정하지 않았으면 어느 방법의 값인지 적는다."""
    if result.conclusion:
        method = result.conclusion.method
        return f"최종 평가액 ({CONCLUSION_LABELS.get(method, method)})"
    if other_methods(result):
        return "기술요소법 기술가치 (결론 방식 미정)"
    return "기술가치"


def headline(result: ValuationResult) -> str:
    unit = result.meta.currency_unit
    return f"{value_label(result)} {format_money(result.concluded_value, unit)}{unit.value}"
