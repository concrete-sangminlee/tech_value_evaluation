"""원가접근법 (2021 실무가이드 pp.33~35, 표 5).

    기술의 가치 = 원가 + 기회비용 − 기능적 진부화 − 경제적 진부화

원가 = Σ 항목 금액 × 대상기술 비중 × 평가시점 환산 배수. 가이드는 기회비용·진부화의 산식을
정하지 않으므로, 금액 직접 입력을 원칙으로 하고 비율 입력은 원가 대비 비율로 계산한다.
"""

from __future__ import annotations

from .models import CostAdjustment, CostInput, CostItemResult, CostResult
from .trace import Recorder

METHOD_LABEL = {
    "historical": "역사적원가법",
    "reproduction": "재생산원가법",
    "replacement": "대체원가법",
}
LIMITATION = (
    "원가접근법은 과거에 지출된 원가에 근거를 두고 있어 미래수익의 창출 가능성을 반영하지 "
    "못한다는 한계가 있다 (2021 실무가이드 p.35)."
)


def _adjustment(
    key: str,
    label: str,
    adj: CostAdjustment | None,
    base: float,
    rec: Recorder,
    *,
    base_label: str = "원가",
    base_key: str = "cost.base",
) -> float:
    if adj is None:
        return rec.step(f"cost.{key}", label, 0.0, "금액", note="반영하지 않음")
    if adj.amount is not None:
        return rec.step(f"cost.{key}", label, adj.amount, "금액", source=adj.rationale)
    if adj.rate is not None and adj.years is not None:
        rec.assume("cost.opportunity_compound")
        return rec.step(
            f"cost.{key}",
            label,
            base * ((1 + adj.rate) ** adj.years - 1),
            "금액",
            formula=f"{base_label} × ((1 + {adj.rate:.2%})^{adj.years:g} − 1)",
            inputs=(base_key,),
            source=adj.rationale,
        )
    if adj.rate is not None:
        rec.assume("cost.rate_of_base")
        return rec.step(
            f"cost.{key}",
            label,
            base * adj.rate,
            "금액",
            formula=f"{base_label} × {adj.rate:.2%}",
            inputs=(base_key,),
            source=adj.rationale,
        )
    if adj.elapsed_years is not None and adj.useful_life_years is not None:
        rec.assume("cost.economic_straight_line")
        ratio = min(adj.elapsed_years / adj.useful_life_years, 1.0)
        return rec.step(
            f"cost.{key}",
            label,
            base * ratio,
            "금액",
            formula=(
                f"{base_label} × 경과 {adj.elapsed_years:g}년 "
                f"÷ 내용연수 {adj.useful_life_years:g}년"
            ),
            inputs=(base_key,),
            source=adj.rationale,
        )
    return rec.step(f"cost.{key}", label, 0.0, "금액", note="반영하지 않음")


def evaluate_cost(inp: CostInput, rec: Recorder) -> CostResult:
    label = METHOD_LABEL[inp.method]
    rec.assume("cost.formula")
    items: list[CostItemResult] = []
    for i, item in enumerate(inp.items):
        cost = item.amount * item.target_share * item.restatement
        items.append(
            CostItemResult(
                name=item.name,
                amount=item.amount,
                target_share=item.target_share,
                restatement=item.restatement,
                cost=cost,
            )
        )
        rec.step(
            f"cost.item[{i}]",
            f"{item.name}",
            cost,
            "금액",
            formula="금액 × 대상기술 비중 × 환산 배수",
            source=item.source,
        )
    if inp.method == "historical" and all(i.restatement == 1 for i in inp.items):
        years = {i.year for i in inp.items if i.year is not None}
        if years:
            rec.warn("역사적 원가를 평가시점 금액으로 환산하지 않았습니다 (환산 배수 1)")
    base = rec.step(
        "cost.base", f"원가 ({label})", sum(i.cost for i in items), "금액", formula="Σ 항목 원가"
    )
    opportunity = _adjustment("opportunity", "기회비용", inp.opportunity_cost, base, rec)
    functional = _adjustment("functional", "기능적 진부화", inp.functional_obsolescence, base, rec)
    if inp.obsolescence_order == "sequential":
        rec.assume("cost.sequential_obsolescence")
        remaining = rec.step(
            "cost.after_functional",
            "기능적 진부화 차감 후 원가",
            max(base - functional, 0.0),
            "금액",
            formula="max(0, 원가 − 기능적 진부화)",
            inputs=("cost.base", "cost.functional"),
        )
        economic = _adjustment(
            "economic",
            "경제적 진부화",
            inp.economic_obsolescence,
            remaining,
            rec,
            base_label="(원가 − 기능적 진부화)",
            base_key="cost.after_functional",
        )
    else:
        economic = _adjustment("economic", "경제적 진부화", inp.economic_obsolescence, base, rec)
    raw = base + opportunity - functional - economic
    if raw < 0:
        rec.warn("진부화 차감액이 원가와 기회비용의 합보다 커서 원가접근법 가치를 0으로 둡니다")
    value = rec.step(
        "value.cost",
        f"기술가치 (원가접근법, {label})",
        max(raw, 0.0),
        "금액",
        formula="원가 + 기회비용 − 기능적 진부화 − 경제적 진부화",
        inputs=("cost.base", "cost.opportunity", "cost.functional", "cost.economic"),
    )
    rec.warn(LIMITATION)
    return CostResult(
        method=inp.method,
        items=items,
        cost_base=base,
        opportunity_cost=opportunity,
        functional_obsolescence=functional,
        economic_obsolescence=economic,
        obsolescence_order=inp.obsolescence_order,
        value=value,
        limitation=LIMITATION,
    )
