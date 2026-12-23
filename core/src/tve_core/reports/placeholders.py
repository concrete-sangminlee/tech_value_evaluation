"""보고서 자리표시자 해석.

{{v:tech_value}}            엔진 결과 (tech_value, business_value, contribution,
                            discount_rate, economic_life, concluded_value,
                            rNPV: rnpv_value, rnpv_text, 원가접근법: cost_value, cost_text,
                            시장접근법: market_value, market_text, 유사기업: peers_text
                            로열티공제법: royalty_value, final_royalty_rate, base_royalty_rate,
                            royalty_tech_share, adjustment_factor, pioneering_rate,
                            현물출자: contribution_amount, conservative_value, coverage)
{{p:operating.cogs_ratio}}  평가 입력 값 (ValuationInput 경로)
{{m:valuation_date}}        메타 (name, valuation_date, purpose_label, validity, currency_unit,
                            기관: institution_name, institution_designation, qualifications,
                            in_kind_basis, in_kind_basis_text(문장용, 비면 미등록 안내))
{{clause:usage_restriction}} 사양의 필수 문구 (안의 자리표시자도 해석)
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from tve_engine.models import ValuationInput, ValuationResult
from tve_engine.money import format_money

from .josa import FOLLOWING, attach, particle
from .models import ReportDraft

PLACEHOLDER = re.compile(r"\{\{\s*(v|p|m|clause):([A-Za-z0-9_.\[\]]+)\s*\}\}")

PURPOSE_LABELS = {
    "ip_collateral": "지식재산(IP) 담보대출",
    "tech_transfer": "기술이전",
    "in_kind_contribution": "현물출자",
}

_PERCENT_HINTS = ("ratio", "rate", "share", "premium", "contribution")


class UnresolvedPlaceholderError(KeyError):
    pass


def fmt_money(value: float, unit: str) -> str:
    return f"{format_money(value, unit)}{unit}"


def fmt_percent(value: float) -> str:
    return f"{value * 100:.2f}%"


def fmt_number(value: float) -> str:
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.4g}"


def _life_text(r: ValuationResult) -> str:
    """적용한 경제적 수명. 반올림·내림이면 추정 기간 수(산정값은 계산 추적 표에 있다).

    추정 기간에는 사업화 준비기간이 들어 있으므로 빼고 적고, 준비기간은 괄호에 따로 밝힌다.
    """
    life = r.economic_life
    applied = len(life.periods) - life.lead_years
    remarks = []
    if life.rounding == "prorate":
        text = f"{life.years:.2f}년"
    else:
        text = f"{applied}년"
        if abs(life.years - applied) >= 1e-9:
            remarks.append(f"산정 {life.years:.2f}년")
    if life.lead_years:
        remarks.append(f"사업화 준비기간 {life.lead_years}년 별도")
    return f"{text}({', '.join(remarks)})" if remarks else text


AI_USED = (
    "본 보고서 초안의 작성에는 생성형 인공지능이 활용되었으며, 모든 수치는 검증된 계산 엔진으로 "
    "산출되었고 모든 판단과 결론은 평가자가 검토·확정하였다."
)
AI_NOT_USED = (
    "본 보고서의 서술은 평가자가 작성하였으며 생성형 인공지능은 활용되지 않았다. 모든 수치는 "
    "검증된 계산 엔진으로 산출되었고 모든 판단과 결론은 평가자가 검토·확정하였다."
)


def ai_notice(draft: ReportDraft | None) -> str:
    """AI 활용 고지: AI가 쓴 문장(초안·분석 인용)이 하나라도 있을 때만 활용했다고 적는다."""
    if draft is None:
        return AI_USED  # 초안을 모르면 보수적으로
    used = any(x.origin in ("ai", "finding") for _, x in draft.sentences())
    return AI_USED if used else AI_NOT_USED


ENGINE_METHODS = ("기술요소법", "로열티공제법", "rNPV", "원가접근법", "시장접근법")


def external_outcomes(r: ValuationResult) -> list[tuple[str, float]]:
    """결론에 함께 검토한 엔진 밖 방법의 (이름, 결과)."""
    if r.conclusion is None:
        return []
    return [(o.method, o.value) for o in r.conclusion.outcomes if o.method not in ENGINE_METHODS]


def methods_text(r: ValuationResult) -> str:
    """적용한 평가 방법 나열 (보고서 개요)."""
    names = ["수익접근법(기술요소법)"]
    if r.royalty is not None:
        names.append("로열티공제법")
    if r.rnpv is not None:
        names.append("위험조정 순현재가치법(rNPV)")
    if r.cost is not None:
        names.append("원가접근법")
    if r.market is not None:
        names.append("시장접근법(거래사례비교법)")
    names += [name for name, _ in external_outcomes(r)]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " 및 " + names[-1]


def _with_weights(outcomes: Any) -> str:
    parts = [f"{o.method} {fmt_percent(o.weight)}" for o in outcomes if o.weight]
    return ", ".join(parts)


def conclusion_text(r: ValuationResult, unit: Any) -> str:
    """최종 평가액을 어떻게 정했는지 (보고서 개요). 결론 방식과 실제 가중치를 그대로 적는다."""
    c = r.conclusion
    value = fmt_money(r.concluded_value, unit)
    if c is None:
        if methods_text(r) == "수익접근법(기술요소법)":
            return f"평가 결과 대상 기술의 가치는 {attach(value, '로')} 산정되었다."
        return (
            "최종 평가액을 정하는 방식(결론)을 따로 정하지 않아 기술요소법에 의한 "
            f"{attach(value, '를')} 대상 기술의 가치로 보았다. 다른 방법의 결과는 각 산정 "
            "절에 적었다."
        )
    if c.method == "weighted":
        return (
            f"최종 평가액은 방법별 결과를 {_with_weights(c.outcomes)}의 가중치로 평균한 "
            f"{value}이다."
        )
    if c.method == "selected":
        chosen = next(o.method for o in c.outcomes if o.weight)
        return (
            f"방법별 결과를 검토하여 {chosen}에 의한 {attach(value, '를')} 최종 평가액으로 "
            "채택하였다."
        )
    return (
        f"방법별 결과({fmt_money(c.low, unit)}~{fmt_money(c.high, unit)})를 검토하여 평가자가 "
        f"최종 평가액을 {attach(value, '로')} 정하였다."
    )


class Resolver:
    def __init__(
        self,
        inp: ValuationInput,
        result: ValuationResult,
        clauses: dict[str, str] | None = None,
        validity: str = "1년",
        extra_meta: dict[str, str] | None = None,
        draft: ReportDraft | None = None,
    ) -> None:
        self.inp, self.result = inp, result
        self.clauses = clauses or {}
        self.unit = inp.meta.currency_unit.value
        self._input = inp.model_dump(mode="json")
        self.meta = {
            "name": inp.meta.name,
            "valuation_date": inp.meta.valuation_date.isoformat(),
            "purpose_label": PURPOSE_LABELS.get(inp.meta.purpose.value, inp.meta.purpose.value),
            "validity": validity,
            "currency_unit": self.unit,
            "ai_notice": ai_notice(draft),
            **(extra_meta or {}),
        }

    def value(self, kind: str, key: str) -> str:
        if kind == "v":
            r = self.result
            values = {
                "tech_value": fmt_money(r.tech_value, self.unit),
                "business_value": fmt_money(r.business_value, self.unit),
                "contribution": fmt_percent(r.contribution.value),
                "discount_rate": fmt_percent(r.discount_rate.rate),
                "economic_life": _life_text(r),
                "concluded_value": fmt_money(r.concluded_value, self.unit),
                "methods_text": methods_text(r),
                "conclusion_text": conclusion_text(r, self.unit),
            }
            if r.royalty is not None:
                values |= {
                    "royalty_value": fmt_money(r.royalty.value, self.unit),
                    "final_royalty_rate": fmt_percent(r.royalty.final_rate),
                    "base_royalty_rate": fmt_percent(r.royalty.base_rate),
                    "royalty_tech_share": fmt_percent(r.royalty.tech_share),
                    "adjustment_factor": f"{r.royalty.adjustment_factor:.4f}",
                    "pioneering_rate": fmt_percent(r.royalty.pioneering_rate),
                    "royalty_rate_text": _royalty_rate_text(r.royalty),
                    "royalty_value_text": _royalty_value_text(r, self.unit),
                }
            if r.rnpv is not None:
                values |= {
                    "rnpv_value": fmt_money(r.rnpv.value, self.unit),
                    "rnpv_text": _rnpv_text(r, self.unit),
                }
            if r.cost is not None:
                values |= {
                    "cost_value": fmt_money(r.cost.value, self.unit),
                    "cost_text": _cost_text(r.cost, self.unit),
                }
            if r.market is not None:
                values |= {
                    "market_value": fmt_money(r.market.value, self.unit),
                    "market_text": _market_text(r.market, self.unit),
                }
            if r.peers is not None:
                values["peers_text"] = _peers_text(r.peers)
            if r.in_kind is not None:
                values |= {
                    "contribution_amount": fmt_money(r.in_kind.contribution_amount, self.unit),
                    "conservative_value": fmt_money(r.in_kind.conservative_value, self.unit),
                    "conservative_basis": r.in_kind.conservative_basis,
                    "coverage": f"{r.in_kind.coverage:.2f}배",
                }
            if key not in values:
                raise UnresolvedPlaceholderError(f"v:{key}")
            return values[key]
        if kind == "m":
            if key not in self.meta:
                raise UnresolvedPlaceholderError(f"m:{key}")
            return self.meta[key]
        if kind == "clause":
            if key not in self.clauses:
                raise UnresolvedPlaceholderError(f"clause:{key}")
            return self.resolve(self.clauses[key])
        return self._input_value(key)

    def _input_value(self, key: str) -> str:
        node: Any = self._input
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                raise UnresolvedPlaceholderError(f"p:{key}")
            node = node[part]
        percent = key.rsplit(".", 1)[-1].endswith(_PERCENT_HINTS)
        if isinstance(node, list):
            return ", ".join(fmt_percent(v) if percent else fmt_number(v) for v in node)
        if isinstance(node, int | float) and not isinstance(node, bool):
            return fmt_percent(node) if percent else fmt_number(node)
        if node is None:
            raise UnresolvedPlaceholderError(f"p:{key}")
        return str(node)

    def resolve(self, text: str, on_missing: Callable[[str], str] | None = None) -> str:
        """자리표시자를 채우고, 바로 뒤 조사를 채운 값의 받침에 맞춘다 ("백만원와" → "백만원과").

        on_missing이 없으면 풀 수 없는 자리표시자에서 오류를 낸다.
        """
        out: list[str] = []
        pos = 0
        for m in PLACEHOLDER.finditer(text):
            out.append(text[pos : m.start()])
            try:
                value = self.value(m.group(1), m.group(2))
            except UnresolvedPlaceholderError:
                if on_missing is None:
                    raise
                value = on_missing(m.group(0))
            out.append(value)
            pos = m.end()
            follow = FOLLOWING.match(text[pos:])
            if follow:
                out.append(particle(value, follow.group(1)))
                pos += len(follow.group(1))
        out.append(text[pos:])
        return "".join(out)

    def unresolved(self, text: str) -> list[str]:
        missing = []
        for m in PLACEHOLDER.finditer(text):
            try:
                self.value(m.group(1), m.group(2))
            except UnresolvedPlaceholderError:
                missing.append(m.group(0))
        if "{{" in PLACEHOLDER.sub("", text):
            missing.append("형식이 잘못된 자리표시자")
        return missing


def _royalty_rate_text(roy: Any) -> str:
    """로열티율 산정 문장 (모델에 따라 다르다)."""
    if roy.model == "model_2":
        how = (
            f"조정계수2 획득값 {roy.adjustment2_score:g}점으로 업종별 로열티율 사분위 사이를 보간한"
            if roy.adjustment2_score is not None
            else "평가자가 정한"
        )
        return (
            f"기준 로열티율 {attach(fmt_percent(roy.base_rate), '를')} {how} 합리적 로열티율 "
            f"{fmt_percent(roy.rational_rate)}에 지식재산 보호비중 "
            f"{attach(fmt_percent(roy.tech_share), '을')} "
            f"적용하여 최종 로열티율을 {attach(fmt_percent(roy.final_rate), '로')} 산정하였다 "
            "(로열티공제법 모델 Ⅱ)."
        )
    return (
        f"기준 로열티율 {fmt_percent(roy.base_rate)}에 기술의 비중 {fmt_percent(roy.tech_share)}, "
        f"조정계수 {roy.adjustment_factor:.4f}, 개척률 "
        f"{attach(fmt_percent(roy.pioneering_rate), '을')} "
        f"적용하여 최종 로열티율을 {attach(fmt_percent(roy.final_rate), '로')} 산정하였다."
    )


def _royalty_value_text(r: Any, unit: Any) -> str:
    roy = r.royalty
    head = (
        f"경제적 수명 {_life_text(r)} 동안의 추정 매출액에 최종 로열티율을 곱한 세후 로열티 수입을 "
        f"할인율 {attach(fmt_percent(r.discount_rate.rate), '로')} 할인"
    )
    if roy.model == "model_2":
        return (
            f"{head}한 현재가치 합계 {fmt_money(roy.pv_total, unit)}에 지식재산 유효성 "
            f"{attach(fmt_percent(roy.ip_validity), '을')} 반영한 결과, "
            "로열티공제법에 의한 기술가치는 "
            f"{fmt_money(roy.value, unit)}이다."
        )
    return f"{head}한 결과, 로열티공제법에 의한 기술가치는 {fmt_money(roy.value, unit)}이다."


def _rnpv_text(r: Any, unit: Any) -> str:
    rnpv = r.rnpv
    if rnpv.variant == "royalty":
        # 입력하지 않은 항목(Front 수입, 기술개발비용)은 적지 않는다
        income = f"경상로열티율 {fmt_percent(rnpv.royalty_rate)}의 로열티 수입"
        if any(y.front for y in rnpv.table):
            income += "과 Front 수입"
        costs = any(y.development_cost for y in rnpv.table)
        cash = f"{income}에서 {'기술개발비용과 ' if costs else ''}법인세를 뺀 현금흐름"
    else:
        cash = "기술요소법의 기술 현금흐름"
    return (
        f"임상·허가 단계별 성공확률로 연도별 신약 승인확률을 구하고(출시까지 누적 성공확률 "
        f"{fmt_percent(rnpv.cumulative_probability)}), {cash}을 할인율 "
        f"{attach(fmt_percent(r.discount_rate.rate), '로')} 할인한 현재가치 "
        f"{fmt_money(rnpv.unadjusted_value, unit)}에 "
        f"연도별 승인확률을 곱하였다. 위험조정 순현재가치(rNPV)에 의한 기술가치는 "
        f"{fmt_money(rnpv.value, unit)}이다."
    )


COST_METHOD = {
    "historical": "역사적원가법(대상기술 개발에 투입된 과거 비용)",
    "reproduction": "재생산원가법(같은 기술을 평가시점에 다시 개발하는 비용)",
    "replacement": "대체원가법(같은 효용의 대체기술을 평가시점에 개발하는 비용)",
}


def _cost_text(c: Any, unit: Any) -> str:
    """원가접근법 서술. 0인 항목은 적지 않고, 순차 차감이면 그 순서를 밝힌다."""
    base = f"{COST_METHOD[c.method]}으로 산정한 원가 {fmt_money(c.cost_base, unit)}"
    deductions = [
        f"{label} {fmt_money(amount, unit)}"
        for label, amount in (
            ("기능적 진부화", c.functional_obsolescence),
            ("경제적 진부화", c.economic_obsolescence),
        )
        if amount
    ]
    deducted = ""
    if deductions:
        joined = (
            attach(deductions[0], "와") + " " + deductions[1]
            if len(deductions) == 2
            else deductions[0]
        )
        deducted = f" {attach(joined, '를')} 차감한"
        if c.obsolescence_order == "sequential" and len(deductions) == 2:
            deducted += "(경제적 진부화는 기능적 진부화를 뺀 금액에 적용)"
    if c.opportunity_cost:
        opp = f"기회비용 {attach(fmt_money(c.opportunity_cost, unit), '을')}"
        text = f"{base}에 {opp} 더하고{deducted} 결과" if deducted else f"{base}에 {opp} 더한 결과"
    elif deducted:
        text = f"{base}에서{deducted} 결과"
    else:
        text = f"{attach(base, '를')} 그대로 적용한 결과"
    return f"{text}, 원가접근법에 의한 기술가치는 {fmt_money(c.value, unit)}이다. {c.limitation}"


ADJUSTMENT_TEXT = {
    "multiply": "비교 요소별 조정 비율을 곱하여",
    "add": "비교 요소별 증감률(조정 비율 − 1)을 합하여",
}


def _market_text(m: Any, unit: Any) -> str:
    label = "중앙값" if m.aggregation == "median" else "산술평균"
    excluded = len(m.comparables) - m.adopted_count
    dropped = f" ({excluded}건은 비교 가능성이 낮아 제외)" if excluded else ""
    return (
        f"유사 기술의 거래사례 {len(m.comparables)}건 중 {m.adopted_count}건을 채택하여{dropped} "
        "거래금액에 시점수정과 기술성·권리성·시장성 등 비교 요소별 차이를 반영한 조정가액을 "
        f"구하였다. 조정 배수는 {ADJUSTMENT_TEXT.get(m.adjustment, ADJUSTMENT_TEXT['multiply'])} "
        f"구하였다. 채택 사례의 조정가액은 {fmt_money(m.low, unit)}~"
        f"{fmt_money(m.high, unit)}이며, 그 {label}인 {attach(fmt_money(m.value, unit), '을')} "
        "시장접근법에 "
        f"의한 기술가치로 본다. {m.limitation}"
    )


def _peers_text(p: Any) -> str:
    label = "최근 연도에 가중치를 둔 가중평균" if p.weighting == "recent" else "단순평균"
    parts = [
        f"{a.label} {fmt_percent(a.value)}" + ("(적용)" if a.applied else "(참고)")
        for a in p.averages
    ]
    return (
        f"대상기술 제품과 유사한 제품을 사업화하는 유사기업 {len(p.companies)}개사"
        f"({', '.join(p.companies)})의 재무정보를 연도별로 평균한 뒤 {label}을 구하였다: "
        f"{', '.join(parts)}."
    )
