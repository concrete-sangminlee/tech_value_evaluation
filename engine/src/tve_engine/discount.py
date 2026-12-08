"""할인율."""

from __future__ import annotations

from .models import DiscountRateInput, DiscountRateResult
from .reference import ReferenceStore
from .trace import Recorder


def resolve_discount_rate(
    inp: DiscountRateInput, store: ReferenceStore, rec: Recorder
) -> DiscountRateResult:
    if inp.method == "direct":
        assert inp.rate is not None
        rate = rec.step("discount.rate", "할인율 (직접 입력)", inp.rate, "비율", source=inp.source)
        return DiscountRateResult(rate=rate, method="direct")

    b = inp.buildup
    assert b is not None
    rec.assume("discount.wacc_buildup")
    src = b.source
    rec.step("discount.risk_free_rate", "무위험이자율", b.risk_free_rate, "비율", source=src)
    rec.step("discount.beta", "베타", b.beta, "배", source=src)
    rec.step(
        "discount.market_risk_premium",
        "시장위험프리미엄",
        b.market_risk_premium,
        "비율",
        source=src,
    )
    capm = rec.step(
        "discount.capm",
        "CAPM 자기자본비용",
        b.risk_free_rate + b.beta * b.market_risk_premium,
        "비율",
        formula="무위험이자율 + 베타 × 시장위험프리미엄",
        inputs=("discount.risk_free_rate", "discount.beta", "discount.market_risk_premium"),
    )
    rec.step("discount.size_premium", "규모 프리미엄", b.size_premium, "비율", source=src)
    rec.step(
        "discount.tech_risk_premium",
        "기술사업화 위험프리미엄",
        b.tech_risk_premium,
        "비율",
        formula=(
            "−0.071 × ln(평점 합계/10 − 1) + 0.1001 (실무가이드 p.102)"
            if b.tech_risk_method == "scores"
            else None
        ),
        note=(
            f"평가 점수 {b.tech_risk_scores} (합계 {sum(b.tech_risk_scores)})"
            if b.tech_risk_scores and b.tech_risk_method == "scores"
            else None
        ),
        source=src,
    )
    if b.tech_risk_method == "scores":
        rec.assume("discount.tech_risk_scores")
    elif b.tech_risk_scores:
        rec.warn(
            f"기술사업화 위험프리미엄을 직접 입력({b.tech_risk_premium:.2%})해 평가 점수 "
            f"{sum(b.tech_risk_scores)}점은 쓰지 않습니다. 점수로 계산하려면 산정 방식을 "
            "'평가 점수'로 바꾸세요"
        )
    premium_on_equity = b.tech_risk_premium if b.tech_risk_premium_target == "equity" else 0.0
    cost_of_equity = rec.step(
        "discount.cost_of_equity",
        "자기자본비용",
        capm + b.size_premium + premium_on_equity,
        "비율",
        formula=(
            "CAPM + 규모 프리미엄 + 기술사업화 위험프리미엄"
            if premium_on_equity
            else "CAPM + 규모 프리미엄"
        ),
        inputs=("discount.capm", "discount.size_premium", "discount.tech_risk_premium"),
    )

    if b.debt_spread is not None:
        spread = rec.step(
            "discount.debt_spread", "추가위험 스프레드", b.debt_spread, "비율", source=src
        )
    else:
        assert b.company_size is not None
        table = store.get(b.spread_table)
        rec.reference(table.usage())
        spread = rec.step(
            "discount.debt_spread",
            "추가위험 스프레드",
            float(table.data["spreads"][b.company_size]),
            "비율",
            note=f"기준표 {table.id}, 규모 {b.company_size}",
            source=table.source,
        )
    rec.step("discount.base_cost_of_debt", "기준 차입금리", b.base_cost_of_debt, "비율", source=src)
    pre_tax_debt = rec.step(
        "discount.pre_tax_cost_of_debt",
        "세전 타인자본비용",
        b.base_cost_of_debt + spread,
        "비율",
        formula="기준 차입금리 + 추가위험 스프레드",
        inputs=("discount.base_cost_of_debt", "discount.debt_spread"),
    )
    rec.step("discount.marginal_tax_rate", "한계세율", b.marginal_tax_rate, "비율", source=src)
    after_tax_debt = rec.step(
        "discount.after_tax_cost_of_debt",
        "세후 타인자본비용",
        pre_tax_debt * (1 - b.marginal_tax_rate),
        "비율",
        formula="세전 타인자본비용 × (1 − 한계세율)",
        inputs=("discount.pre_tax_cost_of_debt", "discount.marginal_tax_rate"),
    )
    rec.step("discount.debt_ratio", "타인자본 비중", b.debt_ratio, "비율", source=src)
    wacc = rec.step(
        "discount.wacc",
        "가중평균자본비용 (WACC)",
        (1 - b.debt_ratio) * cost_of_equity + b.debt_ratio * after_tax_debt,
        "비율",
        formula="(1 − 타인자본 비중) × 자기자본비용 + 타인자본 비중 × 세후 타인자본비용",
        inputs=(
            "discount.cost_of_equity",
            "discount.after_tax_cost_of_debt",
            "discount.debt_ratio",
        ),
    )

    if b.tech_risk_premium_target == "wacc":
        rec.assume("discount.tech_premium_on_wacc")
        rate = rec.step(
            "discount.rate",
            "할인율",
            wacc + b.tech_risk_premium,
            "비율",
            formula="WACC + 기술사업화 위험프리미엄",
            inputs=("discount.wacc", "discount.tech_risk_premium"),
        )
    else:
        rate = rec.step(
            "discount.rate", "할인율", wacc, "비율", formula="WACC", inputs=("discount.wacc",)
        )

    if not 0 < rate < 1:
        raise ValueError(f"할인율이 0~100% 범위를 벗어났습니다: {rate:.4%}")

    return DiscountRateResult(
        rate=rate,
        method="wacc_buildup",
        capm_cost_of_equity=capm,
        cost_of_equity=cost_of_equity,
        pre_tax_cost_of_debt=pre_tax_debt,
        after_tax_cost_of_debt=after_tax_debt,
        debt_spread=spread,
        wacc=wacc,
    )
