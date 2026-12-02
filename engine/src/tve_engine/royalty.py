"""로열티공제법 모델 Ⅰ (2021 실무가이드 Ⅳ장, pp.121~134).

기술가치 = Σ 매출액ₜ × 최종 로열티율 × (1 − 세율) ÷ (1 + r)^t
최종 로열티율 = 기준로열티율 × 기술의 비중 × 조정계수1 × 개척률

매출·경제적 수명·세율·할인율은 기술요소법과 같은 확정값(Resolved)을 쓴다. 그래야 두 방법의
차이가 로열티율과 이익 기반의 차이로만 설명된다.
"""

from __future__ import annotations

from statistics import median

from .cashflow import TaxSchedule
from .models import (
    BaseRoyaltyInput,
    OneWayPoint,
    OneWaySensitivity,
    Period,
    RoyaltyInput,
    RoyaltyResult,
    RoyaltyYear,
)
from .trace import Recorder


def resolve_base_rate(inp: BaseRoyaltyInput, rec: Recorder) -> float:
    if inp.method != "comparable":
        rec.assume("royalty.base_rate_order")
        if not inp.skipped_steps_reason:
            rec.warn("유사 거래사례를 쓰지 않은 사유(skipped_steps_reason)를 기록하세요")
    if inp.method == "comparable":
        adopted = [c for c in inp.comparables if c.adopted]
        for i, c in enumerate(adopted):
            rec.step(
                f"royalty.comparable[{i}]", f"거래사례: {c.name}", c.rate, "비율", source=c.source
            )
        rate = median(c.rate for c in adopted)
        if len(adopted) < 3:
            rec.warn(f"채택한 거래사례가 {len(adopted)}건입니다. 유사성 근거를 보고서에 설명하세요")
        return rec.step(
            "royalty.base_rate",
            "기준 로열티율 (거래사례 중앙값)",
            rate,
            "비율",
            formula="채택 거래사례 로열티율의 중앙값",
            note=inp.rationale,
        )
    if inp.method == "industry_stats":
        stats = inp.industry
        assert stats is not None
        rec.step(
            "royalty.industry.q1",
            f"업종({stats.industry_code}) 로열티율 Q1",
            stats.q1,
            "비율",
            source=stats.source,
        )
        rec.step(
            "royalty.industry.median",
            f"업종({stats.industry_code}) 로열티율 중앙값",
            stats.median,
            "비율",
            source=stats.source,
        )
        rec.step(
            "royalty.industry.q3",
            f"업종({stats.industry_code}) 로열티율 Q3",
            stats.q3,
            "비율",
            source=stats.source,
        )
        if inp.point != "median" and not inp.rationale:
            rec.warn("업종별 통계의 Q1·Q3를 대표값으로 쓸 때는 사유(rationale)가 필요합니다")
        rate = {"q1": stats.q1, "median": stats.median, "q3": stats.q3}[inp.point]
        label = {"q1": "Q1", "median": "중앙값", "q3": "Q3"}[inp.point]
        return rec.step(
            "royalty.base_rate",
            f"기준 로열티율 (업종별 통계 {label})",
            rate,
            "비율",
            inputs=(f"royalty.industry.{inp.point}",),
            note=inp.rationale,
        )
    assert inp.operating_margin is not None
    rec.assume("royalty.rule_of_thumb")
    rec.step("royalty.operating_margin", "영업이익률 (상관행법)", inp.operating_margin, "비율")
    return rec.step(
        "royalty.base_rate",
        "기준 로열티율 (상관행법)",
        inp.operating_margin * inp.profit_split,
        "비율",
        formula=f"영업이익률 × {inp.profit_split:.0%}",
        inputs=("royalty.operating_margin",),
        note=inp.rationale,
    )


def resolve_final_rate(
    inp: RoyaltyInput, contribution_tech_share: float | None, rec: Recorder
) -> tuple[float, float, float, float, float]:
    """(기준로열티율, 기술의 비중, 조정계수1, 개척률, 최종 로열티율)."""
    rec.assume("royalty.model_1")
    base = resolve_base_rate(inp.base_rate, rec)

    share = inp.tech_share if inp.tech_share is not None else contribution_tech_share
    if share is None:
        raise ValueError("로열티공제법에는 기술의 비중이 필요합니다 (royalty.tech_share)")
    if (
        inp.tech_share is not None
        and contribution_tech_share is not None
        and abs(inp.tech_share - contribution_tech_share) > 1e-12
    ):
        rec.warn(
            "로열티공제법과 기술요소법의 기술의 비중이 다릅니다. "
            "같은 기술구성표를 쓰는지 확인하세요"
        )
    share = rec.step(
        "royalty.tech_share", "기술의 비중", share, "비율", source=inp.tech_share_source
    )

    adj = inp.adjustment
    if adj.value is not None:
        factor = rec.step("royalty.adjustment", "조정계수1", adj.value, "배", source=adj.source)
    else:
        total = sum(adj.scores)
        rec.step("royalty.adjustment.total", "조정계수1 평가 총점", total, "점")
        rec.assume("royalty.adjustment_scores")
        factor = rec.step(
            "royalty.adjustment",
            "조정계수1",
            1 + total / adj.divisor,
            "배",
            formula=f"1 + 총점 ÷ {adj.divisor:g}",
            inputs=("royalty.adjustment.total",),
            source=adj.source,
        )

    pioneering = inp.pioneering_rate
    if pioneering < 1 and not inp.pioneering_reason:
        rec.warn("개척률을 100% 미만으로 정했다면 사유를 보고서에 설명해야 합니다 (p.130)")
    if pioneering < 0.5:
        rec.warn("개척률이 가이드의 조정 범위(50~100%)보다 낮습니다")
    pioneering = rec.step(
        "royalty.pioneering", "개척률", pioneering, "비율", note=inp.pioneering_reason
    )

    final = rec.step(
        "royalty.final_rate",
        "최종 로열티율",
        base * share * factor * pioneering,
        "비율",
        formula="기준로열티율 × 기술의 비중 × 조정계수1 × 개척률",
        inputs=(
            "royalty.base_rate",
            "royalty.tech_share",
            "royalty.adjustment",
            "royalty.pioneering",
        ),
    )
    return base, share, factor, pioneering, final


def royalty_rows(
    periods: tuple[Period, ...],
    revenue: tuple[float, ...],
    rate: float,
    tax: TaxSchedule,
    discount_rate: float,
) -> list[RoyaltyYear]:
    rows = []
    for period, rev in zip(periods, revenue, strict=True):
        royalty = rev * rate * period.length
        tax_amount = tax.tax(royalty)
        after_tax = royalty - tax_amount
        factor = (1 + discount_rate) ** -period.timing
        rows.append(
            RoyaltyYear(
                period=period,
                revenue=rev,
                royalty=royalty,
                tax=tax_amount,
                after_tax=after_tax,
                discount_factor=factor,
                pv=after_tax * factor,
            )
        )
    return rows


def evaluate_royalty(
    inp: RoyaltyInput,
    *,
    periods: tuple[Period, ...],
    revenue: tuple[float, ...],
    tax: TaxSchedule,
    discount_rate: float,
    discount_rate_deltas: list[float],
    contribution_tech_share: float | None,
    rec: Recorder,
) -> RoyaltyResult:
    base, share, factor, pioneering, final = resolve_final_rate(inp, contribution_tech_share, rec)
    if tax.method == "progressive":
        rec.assume("royalty.tax_on_royalty")
    rows = royalty_rows(periods, revenue, final, tax, discount_rate)
    for row in rows:
        y = row.period.year
        rec.step(
            f"royalty.income[{y}]",
            f"{y}년 로열티 수입",
            row.royalty,
            "금액",
            formula="매출액 × 최종 로열티율 × 기간 길이",
        )
        rec.step(
            f"royalty.pv[{y}]",
            f"{y}년 세후 로열티 수입 현재가치",
            row.pv,
            "금액",
            formula="(로열티 수입 − 법인세) × 할인계수",
        )
    value = rec.step(
        "value.royalty",
        "기술가치 (로열티공제법)",
        sum(r.pv for r in rows),
        "금액",
        formula="Σ 세후 로열티 수입 × 할인계수",
    )

    def at(rate: float, r: float) -> float | None:
        if not 0 < r < 1:
            return None
        return sum(x.pv for x in royalty_rows(periods, revenue, rate, tax, r))

    sensitivity = [
        OneWaySensitivity(
            parameter="royalty_rate",
            label="최종 로열티율",
            shift_kind="multiplier",
            points=[
                OneWayPoint(
                    shift=m, parameter_value=final * m, tech_value=at(final * m, discount_rate)
                )
                for m in inp.rate_multipliers
            ],
        ),
        OneWaySensitivity(
            parameter="discount_rate",
            label="할인율",
            shift_kind="delta",
            points=[
                OneWayPoint(
                    shift=d,
                    parameter_value=discount_rate + d,
                    tech_value=at(final, discount_rate + d),
                )
                for d in discount_rate_deltas
            ],
        ),
    ]
    return RoyaltyResult(
        value=value,
        base_rate=base,
        base_method=inp.base_rate.method,
        tech_share=share,
        adjustment_factor=factor,
        pioneering_rate=pioneering,
        final_rate=final,
        table=rows,
        sensitivity=sensitivity,
    )
