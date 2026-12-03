"""기술기여도."""

from __future__ import annotations

from .models import (
    SCORE_MAX,
    TECH_STRENGTH_ITEMS_PER_GROUP,
    ContributionInput,
    ContributionResult,
    Methodology,
)
from .trace import Recorder

# 기술성·사업성 모든 항목이 최고점일 때의 합계 (= 100%)
STRENGTH_FULL_SCORE = SCORE_MAX * TECH_STRENGTH_ITEMS_PER_GROUP * 2


def resolve_contribution(
    inp: ContributionInput, methodology: Methodology, rec: Recorder
) -> ContributionResult:
    industry = inp.industry_factor
    if industry.value is not None:
        industry_factor = rec.step(
            "contribution.industry_factor",
            "산업기술요소",
            industry.value,
            "비율",
            note=f"업종 {industry.industry_code}" if industry.industry_code else None,
            source=industry.source,
        )
    else:
        assert industry.max_intangible_ratio is not None
        assert industry.avg_tech_asset_ratio is not None
        rec.step(
            "contribution.max_intangible_ratio",
            "최대실현 무형자산가치비율",
            industry.max_intangible_ratio,
            "비율",
            source=industry.source,
        )
        rec.step(
            "contribution.avg_tech_asset_ratio",
            "평균기술자산비율",
            industry.avg_tech_asset_ratio,
            "비율",
            source=industry.source,
        )
        rec.assume("contribution.industry_factor_components")
        industry_factor = rec.step(
            "contribution.industry_factor",
            "산업기술요소",
            industry.max_intangible_ratio * industry.avg_tech_asset_ratio,
            "비율",
            formula="최대실현 무형자산가치비율 × 평균기술자산비율",
            inputs=("contribution.max_intangible_ratio", "contribution.avg_tech_asset_ratio"),
            note=f"업종 {industry.industry_code}" if industry.industry_code else None,
        )

    strength_input = inp.tech_strength
    if strength_input.value is not None:
        strength = rec.step(
            "contribution.tech_strength",
            "개별기술강도",
            strength_input.value,
            "비율",
            source=strength_input.source,
        )
    else:
        technical = sum(strength_input.technical_scores)
        business = sum(strength_input.business_scores)
        rec.step("contribution.technical_score", "기술성 점수 합계", technical, "점")
        rec.step("contribution.business_score", "사업성 점수 합계", business, "점")
        rec.assume("contribution.strength_sum")
        strength = rec.step(
            "contribution.tech_strength",
            "개별기술강도",
            (technical + business) / STRENGTH_FULL_SCORE,
            "비율",
            formula=f"(기술성 합계 + 사업성 합계) ÷ {STRENGTH_FULL_SCORE}",
            inputs=("contribution.technical_score", "contribution.business_score"),
            source=strength_input.source,
        )

    if methodology == Methodology.KR_GUIDE_2021:
        assert inp.tech_share is not None
        if inp.tech_share_table:
            rec.assume("contribution.composition")
        for i, comp in enumerate(inp.tech_share_table):
            targeted = sum(e.weight for e in comp.elements if e.target)
            rec.step(
                f"contribution.composition[{i}]",
                f"기술구성: {comp.name}",
                comp.weight * targeted,
                "비율",
                formula=f"구성기술 비중 {comp.weight:.0%} × 대상 요소기술 비중 합 {targeted:.0%}",
            )
        share: float | None = rec.step(
            "contribution.tech_share",
            "기술의 비중",
            inp.tech_share,
            "비율",
            formula="Σ 구성기술 비중 × 대상 요소기술 비중 (표 28)"
            if inp.tech_share_table
            else None,
            source=inp.tech_share_source,
        )
        rec.assume("contribution.formula_2021")
        value = rec.step(
            "contribution.value",
            "기술기여도",
            industry_factor * inp.tech_share * strength,
            "비율",
            formula="산업기술요소 × 기술의 비중 × 개별기술강도",
            inputs=(
                "contribution.industry_factor",
                "contribution.tech_share",
                "contribution.tech_strength",
            ),
        )
    else:
        share = None
        rec.assume("contribution.formula_2014")
        value = rec.step(
            "contribution.value",
            "기술기여도",
            industry_factor * strength,
            "비율",
            formula="산업기술요소 × 개별기술강도",
            inputs=("contribution.industry_factor", "contribution.tech_strength"),
        )

    return ContributionResult(
        value=value,
        industry_factor=industry_factor,
        tech_share=share,
        tech_strength=strength,
        methodology=methodology,
    )
