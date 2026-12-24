"""재무제표에서 엔진 입력(operating 비율, 직전 연도 매출) 제안값을 만든다.

제안값마다 계산식과 원문 값(앵커 포함)을 붙여, 평가자가 근거를 확인하고 확정하게 한다.
"""

from __future__ import annotations

from pydantic import BaseModel, Field
from tve_engine.models import CurrencyUnit

from .extract import FinancialExtract, FinancialValue
from .periods import listed


class Suggestion(BaseModel):
    key: str
    label: str
    value: float
    formula: str
    inputs: list[FinancialValue]


class OperatingSuggestions(BaseModel):
    period: str
    target_unit: CurrencyUnit
    base_year_revenue: Suggestion | None
    ratios: dict[str, Suggestion] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)


def suggest_operating_inputs(
    fx: FinancialExtract, *, target_unit: CurrencyUnit, period: str | None = None
) -> OperatingSuggestions:
    period = fx.find_period(period) if period else fx.latest_period()
    if period is None:
        if not fx.periods:
            raise ValueError("기간을 찾지 못해 비율을 계산할 수 없습니다")
        raise ValueError(
            "가장 최근 결산 기간을 정하지 못해 비율을 계산할 수 없습니다. 재무제표를 확인해 "
            f"다음 중에서 기간을 직접 지정하세요: {listed(fx.periods, fx.named_columns())}"
        )
    revenue = fx.get("revenue", period)
    if revenue is None or revenue.value <= 0:
        reasons = "".join(f" / {w}" for w in fx.warnings)
        raise ValueError(
            f"{period} 매출액을 찾지 못했습니다 "
            f"(읽은 기간: {listed(fx.periods, fx.named_columns())}){reasons}"
        )

    out = OperatingSuggestions(period=period, target_unit=target_unit, base_year_revenue=None)

    def unit_of(v: FinancialValue) -> CurrencyUnit | None:
        return v.unit or fx.unit

    revenue_unit = unit_of(revenue)
    if revenue_unit is None:
        out.missing.append("직전 연도 매출: 재무제표 금액 단위 미확인")
    else:
        scale = revenue_unit.won_multiplier / target_unit.won_multiplier
        out.base_year_revenue = Suggestion(
            key="base_year_revenue",
            label="직전 연도 매출",
            value=revenue.value * scale,
            formula=f"{period} 매출액 × ({revenue_unit.value} → {target_unit.value})",
            inputs=[revenue],
        )

    def ratio(key: str, label: str, accounts: list[tuple[str, int]], formula: str) -> None:
        parts = [(fx.get(acc, period), sign) for acc, sign in accounts]
        if any(v is None for v, _ in parts):
            names = [acc for (acc, _), (v, _) in zip(accounts, parts, strict=True) if v is None]
            out.missing.append(f"{label}: {', '.join(names)} 없음")
            return
        inputs = [v for v, _ in parts if v is not None] + [revenue]
        units = {unit_of(v) for v in inputs}
        if None in units and (len(units) > 1 or len({v.document_id for v in inputs}) > 1):
            out.missing.append(f"{label}: 금액 단위를 모르는 값이 있어 계산하지 않음")
            return

        def won(v: FinancialValue) -> float:
            unit = unit_of(v)
            # 단위가 모두 같으면 원문 숫자 그대로 나눈다
            return v.value if unit is None or len(units) == 1 else v.value * unit.won_multiplier

        total = sum(won(v) * sign for v, sign in parts if v is not None)
        out.ratios[key] = Suggestion(
            key=key,
            label=label,
            value=total / won(revenue),
            formula=formula + (" (금액 단위를 맞춰 계산)" if len(units) > 1 else ""),
            inputs=inputs,
        )

    ratio("cogs_ratio", "매출원가율", [("cogs", 1)], "매출원가 ÷ 매출액")
    ratio("sga_ratio", "판관비율", [("sga", 1)], "판매비와관리비 ÷ 매출액")
    if fx.get("amortization", period) is not None:
        ratio(
            "depreciation_ratio",
            "감가상각비율",
            [("depreciation", 1), ("amortization", 1)],
            "(감가상각비 + 무형자산상각비) ÷ 매출액",
        )
    else:
        ratio("depreciation_ratio", "감가상각비율", [("depreciation", 1)], "감가상각비 ÷ 매출액")
    ratio(
        "nwc_ratio",
        "순운전자본 비율",
        [("receivables", 1), ("inventories", 1), ("payables", -1)],
        "(매출채권 + 재고자산 − 매입채무) ÷ 매출액",
    )
    return out
