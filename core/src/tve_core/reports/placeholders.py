"""보고서 자리표시자 해석.

{{v:tech_value}}            엔진 결과 (tech_value, business_value, contribution,
                            discount_rate, economic_life, concluded_value,
                            로열티공제법: royalty_value, final_royalty_rate, base_royalty_rate,
                            royalty_tech_share, adjustment_factor, pioneering_rate,
                            현물출자: contribution_amount, conservative_value, coverage)
{{p:operating.cogs_ratio}}  평가 입력 값 (ValuationInput 경로)
{{m:valuation_date}}        메타 (name, valuation_date, purpose_label, validity, currency_unit,
                            기관: institution_name, institution_designation, qualifications,
                            in_kind_basis)
{{clause:usage_restriction}} 사양의 필수 문구 (안의 자리표시자도 해석)
"""

from __future__ import annotations

import re
from typing import Any

from tve_engine.models import ValuationInput, ValuationResult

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
    return f"{value:,.1f}{unit}"


def fmt_percent(value: float) -> str:
    return f"{value * 100:.2f}%"


def fmt_number(value: float) -> str:
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.4g}"


def _life_text(r: ValuationResult) -> str:
    """적용한 경제적 수명. 반올림·내림이면 추정 기간 수(산정값은 계산 추적 표에 있다)."""
    life = r.economic_life
    if life.rounding == "prorate":
        return f"{life.years:.2f}년"
    applied = len(life.periods)
    if abs(life.years - applied) < 1e-9:
        return f"{applied}년"
    return f"{applied}년(산정 {life.years:.2f}년)"


class Resolver:
    def __init__(
        self,
        inp: ValuationInput,
        result: ValuationResult,
        clauses: dict[str, str] | None = None,
        validity: str = "1년",
        extra_meta: dict[str, str] | None = None,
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
            }
            if r.royalty is not None:
                values |= {
                    "royalty_value": fmt_money(r.royalty.value, self.unit),
                    "final_royalty_rate": fmt_percent(r.royalty.final_rate),
                    "base_royalty_rate": fmt_percent(r.royalty.base_rate),
                    "royalty_tech_share": fmt_percent(r.royalty.tech_share),
                    "adjustment_factor": f"{r.royalty.adjustment_factor:.4f}",
                    "pioneering_rate": fmt_percent(r.royalty.pioneering_rate),
                }
            if r.in_kind is not None:
                values |= {
                    "contribution_amount": fmt_money(r.in_kind.contribution_amount, self.unit),
                    "conservative_value": fmt_money(r.in_kind.conservative_value, self.unit),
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

    def resolve(self, text: str) -> str:
        return PLACEHOLDER.sub(lambda m: self.value(m.group(1), m.group(2)), text)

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
