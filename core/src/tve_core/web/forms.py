"""평가 입력 화면의 섹션·필드 정의와 폼 해석 (YAML 없이 입력하기, Phase C C2).

화면은 이 정의로 그리고, 제출된 폼은 이 정의로 엔진 입력(dict)에 반영한다. 검증은 엔진의
입력 모델(pydantic)이 그대로 맡는다. 비율 필드는 화면에서 %로 입력받아 0~1로 저장한다.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from markupsafe import Markup, escape
from tve_engine.scoring import (
    IP_VALIDITY_ITEMS,
    LIFE_FACTORS,
    ROYALTY_ADJUSTMENT2_ITEMS,
    ROYALTY_ADJUSTMENT_ITEMS,
    TECH_RISK_ITEMS,
    TECH_STRENGTH_BUSINESS,
    TECH_STRENGTH_TECHNICAL,
    Item,
)

Kind = Literal["text", "textarea", "number", "percent", "date", "select", "checkbox", "series"]


@dataclass(frozen=True)
class Field:
    path: str
    label: str
    kind: Kind = "number"
    unit: str = ""
    help: str = ""
    options: tuple[tuple[str, str], ...] = ()
    percent_series: bool = False  # series 전용: 값이 비율인가
    scalar_ok: bool = False  # series 전용: 모든 연도 같은 값이면 하나로 저장
    show: dict[str, tuple[str, ...]] = field(default_factory=dict)  # 다른 필드 값에 따라 표시


@dataclass(frozen=True)
class Sheet:
    """점수표. 점수는 path 목록에, 근거 메모는 프로젝트 메모에 저장한다."""

    id: str
    title: str
    items: tuple[Item, ...]
    paths: tuple[tuple[str, int, int], ...]  # (저장 경로, 시작 항목, 끝 항목)
    low: int
    high: int
    labels: tuple[str, ...]
    help: str = ""
    weights: bool = False
    step: float = 1  # 점수 간격 (지식재산 유효성은 0.5점 단위)
    show: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def values(self) -> list[float | int]:
        n = round((self.high - self.low) / self.step)
        return [_clean(self.low + i * self.step) for i in range(n + 1)]


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    fields: tuple[Field, ...] = ()
    sheets: tuple[Sheet, ...] = ()
    special: tuple[str, ...] = ()  # composition, comparables, scenarios, external
    purposes: tuple[str, ...] = ()  # 비어 있으면 모든 목적
    error_prefixes: tuple[str, ...] = ()
    intro: str = ""


YES_NO = (("true", "예"), ("false", "아니오"))
FIVE = ("매우 낮음", "낮음", "보통", "높음", "매우 높음")
FIVE_GOOD = ("매우 미흡", "미흡", "보통", "우수", "매우 우수")
ADJ = ("매우 불리 −2", "불리 −1", "보통 0", "유리 +1", "매우 유리 +2")

LIFE_SHEET = Sheet(
    "life",
    "기술수명 영향요인 (표 17, 가중치 반영)",
    LIFE_FACTORS,
    (("economic_life.factor_scores", 0, 10),),
    1,
    5,
    FIVE,
    help="획득값 = Σ(가중치 × 점수) ÷ (5 × Σ가중치) × 100. "
    "기준값 60%에서 Q2, 위로 Q3, 아래로 Q1 쪽으로 보간",
    weights=True,
)
STRENGTH_SHEET = Sheet(
    "strength",
    "개별기술강도 (표 29, 기술성 10 + 사업성 10)",
    TECH_STRENGTH_TECHNICAL + TECH_STRENGTH_BUSINESS,
    (
        ("contribution.tech_strength.technical_scores", 0, 10),
        ("contribution.tech_strength.business_scores", 10, 20),
    ),
    1,
    5,
    FIVE_GOOD,
    help="개별기술강도 = 20개 항목 점수 합 ÷ 100 (20~100%)",
)
RISK_SHEET = Sheet(
    "risk",
    "기술사업화 위험프리미엄 (표 24)",
    TECH_RISK_ITEMS,
    (("discount_rate.buildup.tech_risk_scores", 0, 10),),
    1,
    5,
    FIVE_GOOD,
    help="위험프리미엄 = −0.071 × ln(합계/10 − 1) + 0.1001 (p.102). 점수가 높을수록 위험이 낮다",
)
ADJ_SHEET = Sheet(
    "adjustment",
    "조정계수1 (표 31, 15개 항목)",
    ROYALTY_ADJUSTMENT_ITEMS,
    (("royalty.adjustment.scores", 0, 15),),
    -2,
    2,
    ADJ,
    help="조정계수1 = 1 + 총점 ÷ 30 (0~2배)",
)
MODEL_1: dict[str, tuple[str, ...]] = {"royalty.model": ("model_1", "None")}
MODEL_2: dict[str, tuple[str, ...]] = {"royalty.model": ("model_2",)}
ADJ_SHEET = Sheet(
    ADJ_SHEET.id,
    ADJ_SHEET.title,
    ADJ_SHEET.items,
    ADJ_SHEET.paths,
    ADJ_SHEET.low,
    ADJ_SHEET.high,
    ADJ_SHEET.labels,
    help=ADJ_SHEET.help,
    show=MODEL_1,
)
ADJ2_SHEET = Sheet(
    "adjustment2",
    "조정계수2 (모델 Ⅱ, 표 35, 10개 항목)",
    ROYALTY_ADJUSTMENT2_ITEMS,
    (("royalty.adjustment2.scores", 0, 10),),
    1,
    5,
    FIVE_GOOD,
    help="획득값(합계 10~50)이 30점이면 업종 중앙값, 50점이면 Q3, 10점이면 Q1로 보간해 "
    "합리적 로열티율을 구한다 (p.139). 권리성은 지식재산 유효성에서 따로 본다",
    show=MODEL_2,
)
IPV_SHEET = Sheet(
    "ip_validity",
    "지식재산 유효성 (모델 Ⅱ, 표 39, 8개 항목)",
    IP_VALIDITY_ITEMS,
    (("royalty.ip_validity.scores", 0, 8),),
    1,
    5,
    ("1", "1.5", "2", "2.5", "3", "3.5", "4", "4.5", "5"),
    help="유효성 = 점수 합계 ÷ 40. 담보 평가에서 권리로서 유효한지·거래될 수 있는지를 본다",
    step=0.5,
    show=MODEL_2,
)
SHEETS = {
    s.id: s for s in (LIFE_SHEET, STRENGTH_SHEET, RISK_SHEET, ADJ_SHEET, ADJ2_SHEET, IPV_SHEET)
}

SECTIONS: tuple[Section, ...] = (
    Section(
        "basics",
        "기본 정보",
        (
            Field("meta.name", "평가명", "text"),
            Field("meta.valuation_date", "평가기준일", "date"),
            Field(
                "meta.currency_unit",
                "금액 단위",
                "select",
                options=(("백만원", "백만원"), ("천원", "천원"), ("원", "원"), ("억원", "억원")),
            ),
            Field(
                "meta.methodology",
                "방법론",
                "select",
                options=(
                    ("kr-guide-2021", "실무가이드 2021"),
                    ("kr-guide-2014", "실무가이드 2014"),
                ),
            ),
        ),
        error_prefixes=("meta",),
    ),
    Section(
        "revenue",
        "매출 추정",
        (
            Field(
                "revenue.method",
                "추정 방식",
                "select",
                options=(
                    ("explicit", "연도별 직접 입력"),
                    ("growth", "직전 연도 × 성장률"),
                    ("market_share", "시장 규모 × 점유율"),
                ),
            ),
            Field("revenue.base_year_revenue", "직전 연도 매출 (실적)", unit="금액"),
            Field(
                "revenue.values",
                "연도별 매출",
                "series",
                unit="금액",
                show={"revenue.method": ("explicit",)},
            ),
            Field(
                "revenue.growth_rates",
                "연도별 성장률",
                "series",
                percent_series=True,
                show={"revenue.method": ("growth",)},
            ),
            Field(
                "revenue.market_size",
                "연도별 시장 규모",
                "series",
                unit="금액",
                show={"revenue.method": ("market_share",)},
            ),
            Field(
                "revenue.market_share",
                "연도별 점유율",
                "series",
                percent_series=True,
                show={"revenue.method": ("market_share",)},
            ),
            Field("revenue.source", "근거", "text"),
        ),
        error_prefixes=("revenue",),
    ),
    Section(
        "operating",
        "비용·투자",
        (
            Field(
                "operating.cogs_ratio",
                "매출원가율 (감가상각비 포함)",
                "series",
                percent_series=True,
                scalar_ok=True,
            ),
            Field(
                "operating.sga_ratio",
                "판매비와관리비율",
                "series",
                percent_series=True,
                scalar_ok=True,
            ),
            Field(
                "operating.depreciation_ratio",
                "감가상각비율",
                "series",
                percent_series=True,
                scalar_ok=True,
            ),
            Field(
                "operating.capex_method",
                "자본적지출 추정",
                "select",
                options=(
                    ("ratio", "직접 추정 (매출 대비 비율)"),
                    ("industry_average", "업종 평균 재무정보 (직접 추정이 어려울 때만, p.95)"),
                ),
            ),
            Field(
                "operating.capex_ratio",
                "자본적지출 비율",
                "series",
                percent_series=True,
                scalar_ok=True,
                show={"operating.capex_method": ("ratio", "None")},
            ),
            Field(
                "operating.asset_intensity",
                "유·무형자산 비중 (유형자산/매출 + 무형자산/매출, 업종 평균)",
                "series",
                percent_series=True,
                scalar_ok=True,
                show={"operating.capex_method": ("industry_average",)},
            ),
            Field(
                "operating.capex_rationale",
                "업종 평균을 쓰는 사유와 자료 출처 (필수)",
                "text",
                help="자본적지출 = 매출 증가 × 유·무형자산 비중 + 감가상각비. "
                "가이드는 직접 추정을 원칙으로 한다",
                show={"operating.capex_method": ("industry_average",)},
            ),
            Field(
                "operating.nwc_ratio",
                "운전자본 소요율",
                "series",
                percent_series=True,
                scalar_ok=True,
            ),
            Field(
                "operating.investment_recovery",
                "마지막 해 투자액 회수 포함 (가이드 p.96)",
                "checkbox",
            ),
            Field("operating.source", "근거", "text"),
        ),
        error_prefixes=("operating",),
        intro="첫 해에만 값을 넣으면 모든 연도에 같은 비율을 씁니다.",
    ),
    Section(
        "tax",
        "법인세",
        (
            Field(
                "tax.method",
                "방식",
                "select",
                options=(("progressive", "누진 구간"), ("flat", "단일 실효세율")),
            ),
            Field(
                "tax.table",
                "구간표",
                "select",
                options=(
                    ("kr-corporate-tax-2026", "법인세 2026년 이후"),
                    ("kr-corporate-tax-2023", "법인세 2023~2025년"),
                ),
                show={"tax.method": ("progressive",)},
            ),
            Field(
                "tax.local_tax_multiplier", "지방소득세 배수", show={"tax.method": ("progressive",)}
            ),
            Field(
                "tax.rate", "실효세율 (지방소득세 포함)", "percent", show={"tax.method": ("flat",)}
            ),
        ),
        error_prefixes=("tax",),
    ),
    Section(
        "life",
        "경제적 수명",
        (
            Field(
                "economic_life.method",
                "방식",
                "select",
                options=(
                    ("tct_adjusted", "TCT + 영향요인 (가이드 모델 Ⅱ)"),
                    ("direct", "직접 입력"),
                ),
            ),
            Field(
                "economic_life.years", "수명", unit="년", show={"economic_life.method": ("direct",)}
            ),
            Field(
                "economic_life.tct.q1",
                "TCT Q1",
                unit="년",
                show={"economic_life.method": ("tct_adjusted",)},
            ),
            Field(
                "economic_life.tct.median",
                "TCT 중앙값(Q2)",
                unit="년",
                show={"economic_life.method": ("tct_adjusted",)},
            ),
            Field(
                "economic_life.tct.q3",
                "TCT Q3",
                unit="년",
                show={"economic_life.method": ("tct_adjusted",)},
            ),
            Field(
                "economic_life.tct.ipc",
                "IPC",
                "text",
                show={"economic_life.method": ("tct_adjusted",)},
            ),
            Field(
                "economic_life.tct.source",
                "TCT 출처",
                "text",
                show={"economic_life.method": ("tct_adjusted",)},
            ),
            Field(
                "economic_life.base_pct",
                "기준값",
                unit="%",
                show={"economic_life.method": ("tct_adjusted",)},
                help="기본 60%. 기관 평가 결과 평균으로 바꿀 수 있음",
            ),
            Field(
                "economic_life.legal_remaining_years",
                "권리 법적 잔존기간",
                unit="년",
                help="경제적 수명은 이를 넘을 수 없음",
            ),
            Field(
                "economic_life.term_extension_years",
                "의약품 특허 존속기간 연장 (최대 5년)",
                unit="년",
                help="넣으면 (사업화 준비기간 + 수명)을 (법적 잔존기간 + 연장기간)으로 제한 (rNPV)",
            ),
            Field(
                "economic_life.rounding",
                "소수 수명 처리",
                "select",
                options=(
                    ("round", "반올림 (가이드)"),
                    ("floor", "내림"),
                    ("prorate", "마지막 해 비례 배분"),
                ),
            ),
            Field("economic_life.final_years", "평가자 합의 수명 (있으면 우선)", unit="년"),
        ),
        sheets=(LIFE_SHEET,),
        error_prefixes=("economic_life",),
    ),
    Section(
        "contribution",
        "기술기여도",
        (
            Field(
                "contribution.industry_factor.value",
                "산업기술요소 (직접 입력)",
                "percent",
                help="아래 두 비율을 넣으면 비워 둡니다",
            ),
            Field(
                "contribution.industry_factor.max_intangible_ratio",
                "최대실현 무형자산가치비율",
                "percent",
            ),
            Field(
                "contribution.industry_factor.avg_tech_asset_ratio", "평균기술자산비율", "percent"
            ),
            Field("contribution.industry_factor.industry_code", "업종 코드", "text"),
            Field("contribution.industry_factor.source", "근거", "text"),
            Field(
                "contribution.tech_share",
                "기술의 비중 (직접 입력)",
                "percent",
                help="기술구성표를 쓰면 계산값으로 채워짐",
            ),
            Field("contribution.tech_share_source", "기술의 비중 근거", "text"),
        ),
        sheets=(STRENGTH_SHEET,),
        special=("composition",),
        error_prefixes=("contribution",),
    ),
    Section(
        "discount",
        "할인율",
        (
            Field(
                "discount_rate.method",
                "방식",
                "select",
                options=(("wacc_buildup", "WACC 빌드업"), ("direct", "직접 입력")),
            ),
            Field(
                "discount_rate.rate",
                "할인율",
                "percent",
                show={"discount_rate.method": ("direct",)},
            ),
            Field(
                "discount_rate.buildup.risk_free_rate",
                "무위험이자율",
                "percent",
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.beta",
                "베타",
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.market_risk_premium",
                "시장위험프리미엄",
                "percent",
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.size_premium",
                "규모 프리미엄",
                "percent",
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.tech_risk_method",
                "기술사업화 위험프리미엄",
                "select",
                options=(("scores", "평가표로 계산 (가이드)"), ("direct", "직접 입력")),
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.tech_risk_premium",
                "위험프리미엄 (직접 입력)",
                "percent",
                show={"discount_rate.buildup.tech_risk_method": ("direct",)},
            ),
            Field(
                "discount_rate.buildup.base_cost_of_debt",
                "기준 차입금리",
                "percent",
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.company_size",
                "기업 규모 (추가위험 스프레드)",
                "select",
                options=(
                    ("large_unlisted", "비상장 대기업"),
                    ("medium", "중기업"),
                    ("small", "소기업"),
                    ("startup", "창업기업"),
                ),
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.debt_spread",
                "추가위험 스프레드 (직접 입력 시)",
                "percent",
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.debt_ratio",
                "타인자본 비중 D/(D+E)",
                "percent",
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field(
                "discount_rate.buildup.marginal_tax_rate",
                "한계세율",
                "percent",
                show={"discount_rate.method": ("wacc_buildup",)},
            ),
            Field("discount_rate.source", "근거", "text"),
        ),
        sheets=(RISK_SHEET,),
        error_prefixes=("discount_rate",),
    ),
    Section(
        "royalty",
        "로열티공제법",
        (
            Field(
                "royalty",
                "로열티공제법을 함께 적용 (IP 담보는 모델 Ⅱ로 교차 검증)",
                "checkbox",
                show={"meta.purpose": ("ip_collateral", "in_kind_contribution")},
            ),
            Field(
                "royalty.model",
                "모델",
                "select",
                options=(
                    ("model_1", "모델 Ⅰ (기술 기준, 조정계수1·개척률)"),
                    ("model_2", "모델 Ⅱ (IP 기준, 조정계수2·지식재산 유효성, 담보용)"),
                ),
            ),
            Field(
                "royalty.base_rate.method",
                "기준 로열티율 방법",
                "select",
                options=(
                    ("comparable", "① 유사 거래사례"),
                    ("industry_stats", "② 업종별 통계"),
                    ("rule_of_thumb", "③ 상관행법 (영업이익률 × 25%)"),
                ),
            ),
            Field(
                "royalty.base_rate.industry.industry_code",
                "업종 코드",
                "text",
                show={"royalty.base_rate.method": ("industry_stats",)},
            ),
            Field(
                "royalty.base_rate.industry.q1",
                "로열티율 Q1",
                "percent",
                show={"royalty.base_rate.method": ("industry_stats",)},
            ),
            Field(
                "royalty.base_rate.industry.median",
                "로열티율 중앙값",
                "percent",
                show={"royalty.base_rate.method": ("industry_stats",)},
            ),
            Field(
                "royalty.base_rate.industry.q3",
                "로열티율 Q3",
                "percent",
                show={"royalty.base_rate.method": ("industry_stats",)},
            ),
            Field(
                "royalty.base_rate.industry.source",
                "통계 출처",
                "text",
                show={"royalty.base_rate.method": ("industry_stats",)},
            ),
            Field(
                "royalty.base_rate.point",
                "대표값",
                "select",
                options=(("median", "중앙값 (원칙)"), ("q1", "Q1"), ("q3", "Q3")),
                show={"royalty.base_rate.method": ("industry_stats",)},
            ),
            Field(
                "royalty.base_rate.operating_margin",
                "영업이익률",
                "percent",
                show={"royalty.base_rate.method": ("rule_of_thumb",)},
            ),
            Field("royalty.base_rate.rationale", "선택 사유", "text"),
            Field(
                "royalty.base_rate.skipped_steps_reason", "앞 순서 방법을 쓰지 않은 사유", "text"
            ),
            Field(
                "royalty.tech_share",
                "기술의 비중 (모델 Ⅱ: 지식재산 보호비중, 비우면 기술기여도의 기술의 비중)",
                "percent",
            ),
            Field(
                "royalty.pioneering_rate",
                "개척률",
                "percent",
                help="원칙 100%, 특수 상황 50~100% (사유 필요)",
                show=MODEL_1,
            ),
            Field("royalty.pioneering_reason", "개척률 사유", "text", show=MODEL_1),
            Field(
                "royalty.adjustment2.rational_rate",
                "합리적 로열티율 직접 입력 (업종 통계가 없거나 기관 산정표를 쓸 때)",
                "percent",
                help="비우면 조정계수2 점수로 보간한다",
                show=MODEL_2,
            ),
            Field(
                "royalty.adjustment2.rationale", "합리적 로열티율 산정 근거", "text", show=MODEL_2
            ),
        ),
        sheets=(ADJ_SHEET, ADJ2_SHEET, IPV_SHEET),
        special=("comparables",),
        purposes=("tech_transfer", "ip_collateral", "in_kind_contribution"),
        error_prefixes=("royalty",),
    ),
    Section(
        "rnpv",
        "위험조정 순현재가치 (rNPV)",
        (
            Field(
                "rnpv", "rNPV를 함께 적용 (임상·허가를 거쳐야 하는 의약·바이오 기술)", "checkbox"
            ),
            Field(
                "rnpv.variant",
                "방식",
                "select",
                options=(
                    ("general", "일반 rNPV (기술요소법 현금흐름 × 승인확률)"),
                    ("royalty", "로열티 기반 rNPV (로열티 수입 − 개발비용, 기술이전)"),
                ),
            ),
            Field(
                "rnpv.royalty_rate",
                "경상로열티율 (비우면 로열티공제법의 최종 로열티율)",
                "percent",
                show={"rnpv.variant": ("royalty",)},
            ),
            Field("rnpv.probability_source", "성공확률 출처", "text"),
        ),
        special=("rnpv_rows",),
        purposes=("tech_transfer", "ip_collateral", "in_kind_contribution"),
        error_prefixes=("rnpv",),
        intro="할인율에는 기술사업화 위험프리미엄을 넣지 않습니다. 사업화 위험은 승인확률로 "
        "반영합니다 (가이드 p.168). 단계 기간의 합은 사업화 준비기간과 같게 하세요.",
    ),
    Section(
        "cost",
        "원가접근법",
        (
            Field("cost", "원가접근법을 함께 적용 (보조·교차 검증)", "checkbox"),
            Field(
                "cost.method",
                "방법",
                "select",
                options=(
                    ("historical", "역사적원가법 (과거 투입비용)"),
                    ("reproduction", "재생산원가법 (같은 기술을 지금 다시 개발)"),
                    ("replacement", "대체원가법 (같은 효용의 대체기술 개발)"),
                ),
            ),
            Field("cost.rationale", "원가접근법을 쓰는 이유", "text"),
            Field("cost.opportunity_cost.amount", "기회비용 금액", unit="금액"),
            Field("cost.opportunity_cost.rate", "기회비용 비율 (원가 대비)", "percent"),
            Field(
                "cost.opportunity_cost.years",
                "기회비용 기간 (비율을 연 수익률로 복리 적용)",
                unit="년",
            ),
            Field("cost.opportunity_cost.rationale", "기회비용 근거", "text"),
            Field("cost.functional_obsolescence.amount", "기능적 진부화 금액", unit="금액"),
            Field("cost.functional_obsolescence.rate", "기능적 진부화 비율 (원가 대비)", "percent"),
            Field("cost.functional_obsolescence.rationale", "기능적 진부화 근거", "text"),
            Field("cost.economic_obsolescence.amount", "경제적 진부화 금액", unit="금액"),
            Field("cost.economic_obsolescence.rate", "경제적 진부화 비율 (원가 대비)", "percent"),
            Field("cost.economic_obsolescence.elapsed_years", "경과연수", unit="년"),
            Field("cost.economic_obsolescence.useful_life_years", "내용연수", unit="년"),
            Field("cost.economic_obsolescence.rationale", "경제적 진부화 근거", "text"),
        ),
        special=("cost_rows",),
        purposes=("tech_transfer", "ip_collateral", "in_kind_contribution"),
        error_prefixes=("cost",),
        intro="기술의 가치 = 원가 + 기회비용 − 기능적 진부화 − 경제적 진부화 (가이드 p.34). "
        "조정 항목은 금액·비율·(경제적 진부화) 경과/내용연수 중 하나만 넣으세요. 미래수익을 "
        "반영하지 못하는 한계가 보고서에 자동으로 적힙니다.",
    ),
    Section(
        "in_kind",
        "현물출자",
        (
            Field("in_kind.contribution_amount", "출자 가액", unit="금액"),
            Field(
                "in_kind.route",
                "출자 방식",
                "select",
                options=(
                    ("new_shares", "신주발행 (상법 제422조)"),
                    ("establishment", "설립 (상법 제299조의2)"),
                ),
            ),
            Field("in_kind.contributor", "출자자", "text"),
            Field("in_kind.company", "출자 대상 회사", "text"),
            Field("in_kind.shares", "발행 주식 수"),
            Field("in_kind.holding_company", "기술지주회사 출자", "checkbox"),
            Field("in_kind.venture_company", "벤처기업 출자", "checkbox"),
        ),
        purposes=("in_kind_contribution",),
        error_prefixes=("in_kind",),
    ),
    Section(
        "conclusion",
        "평가 결론 (복수 방법)",
        (
            Field(
                "conclusion.method",
                "결론 방식",
                "select",
                options=(
                    ("selected", "한 방법 채택"),
                    ("weighted", "가중평균"),
                    ("manual", "평가자 결정 금액"),
                ),
            ),
            Field(
                "conclusion.selected",
                "채택 방법",
                "select",
                options=(
                    ("로열티공제법", "로열티공제법"),
                    ("기술요소법", "기술요소법"),
                    ("rNPV", "rNPV (위험조정 순현재가치)"),
                    ("원가접근법", "원가접근법"),
                ),
                show={"conclusion.method": ("selected",)},
            ),
            Field(
                "conclusion.value",
                "결정 금액",
                unit="금액",
                show={"conclusion.method": ("manual",)},
            ),
            Field("conclusion.rationale", "결론 근거 (필수)", "textarea"),
        ),
        special=("external",),
        purposes=("tech_transfer", "ip_collateral", "in_kind_contribution"),
        error_prefixes=("conclusion",),
    ),
    Section(
        "analysis",
        "민감도·시나리오",
        (Field("sensitivity", "민감도 분석 포함", "checkbox"),),
        special=("scenarios",),
        error_prefixes=("sensitivity", "scenarios"),
        intro="현물출자 평가는 민감도와 보수적 시나리오가 필수입니다.",
    ),
)
SECTION_BY_ID = {s.id: s for s in SECTIONS}
MAX_SERIES = 20
MAX_ROWS = 8


def sections_for(purpose: str) -> list[Section]:
    return [s for s in SECTIONS if not s.purposes or purpose in s.purposes]


# ---------------------------------------------------------------------------
# dict 경로 도우미
# ---------------------------------------------------------------------------


def get_path(data: Mapping[str, Any], path: str, default: Any = None) -> Any:
    node: Any = data
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return default
        node = node[part]
    return node


def set_path(data: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    node = data
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def del_path(data: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    node: Any = data
    for part in parts[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            return
    if isinstance(node, dict):
        node.pop(parts[-1], None)


OPTIONAL_BLOCKS = ("royalty", "rnpv", "cost")  # 체크해서 켜는 평가방법


def visible(f: Field | Section | Sheet, draft: Mapping[str, Any]) -> bool:
    if isinstance(f, Section):
        return True
    paths = [p for p, _, _ in f.paths] if isinstance(f, Sheet) else [f.path]
    for block in OPTIONAL_BLOCKS:
        if any(p.startswith(f"{block}.") for p in paths) and not isinstance(draft.get(block), dict):
            return False  # 로열티공제법·rNPV를 켜지 않은 평가
    return all(str(get_path(draft, p)) in vals for p, vals in f.show.items())


def _block_of(paths: list[str]) -> str | None:
    return next((b for b in OPTIONAL_BLOCKS if any(p.startswith(f"{b}.") for p in paths)), None)


def view_draft(draft: Mapping[str, Any]) -> dict[str, Any]:
    """화면용 사본: 켜지 않은 평가방법 블록은 기본 초안으로 채워 숨긴 칸도 그릴 수 있게 한다."""
    view = copy.deepcopy(dict(draft))
    for block in OPTIONAL_BLOCKS:
        if not isinstance(view.get(block), dict):
            view[block] = copy.deepcopy(TEMPLATES[block])
    return view


def rule_attrs(
    draft: Mapping[str, Any],
    *,
    block: str | None = None,
    show: Mapping[str, tuple[str, ...]] | None = None,
) -> Markup:
    """표시 조건을 data-show로 싣는다 (static/inputs.js가 저장 없이 바로 보이고 숨긴다)."""
    show = dict(show or {})
    if block is None and not show:
        return Markup("")
    view = view_draft(draft)
    rule = {
        "block": block,
        "on": block is not None and isinstance(draft.get(block), dict),
        "show": {p: list(v) for p, v in show.items()},
        "now": {p: str(get_path(view, p)) for p in show},
    }
    visible_now = (block is None or isinstance(draft.get(block), dict)) and all(
        str(get_path(draft, p)) in v for p, v in show.items()
    )
    attrs = f'data-show="{escape(json.dumps(rule, ensure_ascii=False))}"'
    return Markup(attrs if visible_now else attrs + " hidden")


def show_attrs(f: Field | Sheet, draft: Mapping[str, Any]) -> Markup:
    paths = [p for p, _, _ in f.paths] if isinstance(f, Sheet) else [f.path]
    return rule_attrs(draft, block=_block_of(paths), show=f.show)


def period_count(draft: Mapping[str, Any]) -> int:
    """연도별 입력 칸 수: 기존 값 길이, 수명 추정치 중 큰 값 (최소 5, 최대 20)."""
    lengths = [5]
    for path in (
        "revenue.values",
        "revenue.growth_rates",
        "revenue.market_size",
        "revenue.market_share",
        "operating.cogs_ratio",
    ):
        v = get_path(draft, path)
        if isinstance(v, list):
            lengths.append(len(v))
    life = get_path(draft, "economic_life.final_years") or get_path(draft, "economic_life.years")
    if life is None:
        life = get_path(draft, "economic_life.tct.q3")
    if isinstance(life, int | float):
        lengths.append(int(life) + 1)
    return min(max(lengths), MAX_SERIES)


# ---------------------------------------------------------------------------
# 표시 값
# ---------------------------------------------------------------------------


def _fmt(value: Any, percent: bool) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        v = value * 100 if percent else value
        return f"{v:.10g}"
    return str(value)


def display_value(f: Field, draft: Mapping[str, Any]) -> Any:
    value = get_path(draft, f.path)
    if f.kind == "series":
        n = period_count(draft)
        if isinstance(value, list):
            cells = [_fmt(v, f.percent_series) for v in value]
        elif value is None:
            cells = []
        else:
            cells = [_fmt(value, f.percent_series)]  # 단일 값 → 첫 칸
        return cells + [""] * (n - len(cells))
    if f.kind == "checkbox":
        if f.path == "sensitivity":
            return value is not None
        return bool(value) if value is not None else f.path == "operating.investment_recovery"
    return _fmt(value, f.kind == "percent")


def sheet_scores(sheet: Sheet, draft: Mapping[str, Any]) -> list[float | int | None]:
    scores: list[float | int | None] = [None] * len(sheet.items)
    for path, start, end in sheet.paths:
        values = get_path(draft, path) or []
        for i, v in enumerate(values[: end - start]):
            scores[start + i] = _clean(float(v))
    return scores


def sheet_weights(sheet: Sheet, draft: Mapping[str, Any]) -> list[float]:
    if sheet.id == "life":
        w = get_path(draft, "economic_life.factor_weights") or []
        if len(w) == len(sheet.items):
            return [float(x) for x in w]
    return [i.weight for i in sheet.items]


# ---------------------------------------------------------------------------
# 폼 해석
# ---------------------------------------------------------------------------


class FormError(ValueError):
    pass


MAX_NUMBER = Decimal(10) ** 15  # 오타(1e300 등)로 계산이 넘치지 않게


def _number(raw: str, label: str, *, percent: bool = False) -> float:
    """숫자 해석. percent면 %를 비율로 정확히 바꾼다 (5.2 → 0.052, 부동소수 오차 없이)."""
    text = raw.replace(",", "").replace("%", "").strip()
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise FormError(f"{label}: 숫자가 아닙니다 ({raw})") from None
    if not value.is_finite():
        raise FormError(f"{label}: 숫자가 아닙니다 ({raw})")
    if abs(value) > MAX_NUMBER:
        raise FormError(f"{label}: 값이 너무 큽니다 ({raw}). 금액 단위를 확인하세요")
    return float(value / 100 if percent else value)


def _clean(value: float) -> float | int:
    return int(value) if float(value).is_integer() and abs(value) < 1e15 else value


def apply_section(
    section: Section,
    draft: dict[str, Any],
    notes: dict[str, Any],
    form: Mapping[str, str],
    getlist: Callable[[str], list[str]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """섹션 폼 값을 입력 초안·근거 메모에 반영한 새 사본을 돌려준다. 형식 오류는 FormError."""
    shown = copy.deepcopy(draft)  # 화면을 그릴 때의 상태: 보이지 않던 칸은 건드리지 않는다
    draft = copy.deepcopy(draft)
    notes = copy.deepcopy(notes)
    if section.id in OPTIONAL_BLOCKS and not _toggle(section, shown, draft, form):
        return draft, notes
    # 선택 칸(방법·모델 등)을 먼저 반영한다: 화면에서 바로 바꾼 표시 조건을 같은 저장에서 따른다
    for _ in range(3):
        before = copy.deepcopy(draft)
        for f in section.fields:
            if f.kind == "select" and visible(f, draft):
                _apply_field(f, draft, form, getlist)
        if draft == before:
            break
    shown = copy.deepcopy(draft)
    for f in section.fields:
        if not visible(f, shown):
            continue  # 숨은 칸 값은 반영하지 않는다
        _apply_field(f, draft, form, getlist)
    for sheet in section.sheets:
        if visible(sheet, shown):
            _apply_sheet(sheet, draft, notes, form)
    for special in section.special:
        SPECIALS[special](draft, form)
    _post_process(section, draft)
    return draft, notes


# 목적이 기술이전이 아닌 평가에서 로열티공제법을 켤 때의 초안 (IP 담보: 모델 Ⅱ)
ROYALTY_MODEL2_TEMPLATE: dict[str, Any] = {
    "model": "model_2",
    "base_rate": {
        "method": "industry_stats",
        "industry": {"industry_code": None, "q1": None, "median": None, "q3": None},
        "point": "median",
    },
    "adjustment2": {"scores": []},
    "ip_validity": {"scores": []},
}


RNPV_TEMPLATE: dict[str, Any] = {"variant": "general", "stages": []}
COST_TEMPLATE: dict[str, Any] = {"method": "historical", "items": []}
TEMPLATES = {"royalty": ROYALTY_MODEL2_TEMPLATE, "rnpv": RNPV_TEMPLATE, "cost": COST_TEMPLATE}


def _toggle(
    section: Section, shown: Mapping[str, Any], draft: dict[str, Any], form: Mapping[str, str]
) -> bool:
    """'로열티공제법·rNPV 적용' 체크. 끄면 그 블록을 지우고 False(나머지 칸 무시)를 돌려준다."""
    block = section.id
    toggle = next((f for f in section.fields if f.path == block), None)
    if toggle is None or not visible(toggle, shown):
        return True
    if form.get(block) not in ("on", "true", "1"):
        draft.pop(block, None)
        return False
    if not isinstance(draft.get(block), dict):
        draft[block] = copy.deepcopy(TEMPLATES[block])
    return True


def _apply_field(
    f: Field, draft: dict[str, Any], form: Mapping[str, str], getlist: Callable[[str], list[str]]
) -> None:
    if f.path in OPTIONAL_BLOCKS:
        return  # _toggle에서 처리
    if f.kind == "checkbox":
        checked = form.get(f.path) in ("on", "true", "1")
        if f.path == "sensitivity":
            if checked and get_path(draft, "sensitivity") is None:
                draft["sensitivity"] = {}
            elif not checked:
                draft["sensitivity"] = None
            return
        set_path(draft, f.path, checked)
        return
    if f.kind == "series":
        if f.path not in form:  # 화면에 표시되지 않은 칸은 그대로 둔다
            return
        raws = getlist(f.path)
        values: list[float] = []
        for i, raw in enumerate(raws):
            if raw.strip() == "":
                continue
            if len(values) != i:
                raise FormError(f"{f.label}: {i + 1}번째 칸 앞에 빈 칸이 있습니다")
            values.append(_clean(_number(raw, f.label, percent=f.percent_series)))
        if f.scalar_ok and len(values) == 1:
            set_path(draft, f.path, values[0])
        else:
            set_path(draft, f.path, values)
        return
    if f.path not in form:
        return
    raw = str(form[f.path]).strip()
    if raw == "":
        del_path(draft, f.path)  # 비우면 키를 지워 입력 모델의 기본값이 적용되게 한다
        return
    if f.kind in ("number", "percent"):
        set_path(draft, f.path, _clean(_number(raw, f.label, percent=f.kind == "percent")))
    else:
        set_path(draft, f.path, raw)


def _apply_sheet(
    sheet: Sheet, draft: dict[str, Any], notes: dict[str, Any], form: Mapping[str, str]
) -> None:
    scores: list[float | int | None] = []
    memos: dict[str, str] = {}
    allowed = sheet.values
    for i, item in enumerate(sheet.items):
        raw = form.get(f"sheet.{sheet.id}.{i}", "")
        if raw == "":
            scores.append(None)
        else:
            v = _clean(_number(raw, item.name))
            if v not in allowed:
                raise FormError(f"{item.name}: {sheet.low}~{sheet.high}점이어야 합니다")
            scores.append(v)
        memo = form.get(f"memo.{sheet.id}.{i}", "").strip()
        if memo:
            memos[str(i)] = memo
    notes[sheet.id] = memos
    filled = [s for s in scores if s is not None]
    if filled and len(filled) != len(scores):
        missing = [sheet.items[i].name for i, s in enumerate(scores) if s is None]
        raise FormError(f"{sheet.title}: 점수가 빠진 항목이 있습니다 ({', '.join(missing[:5])})")
    for path, start, end in sheet.paths:
        set_path(draft, path, [s for s in scores[start:end] if s is not None])
    if sheet.weights:
        weights = []
        for i, item in enumerate(sheet.items):
            raw = form.get(f"weight.{sheet.id}.{i}", "")
            weights.append(_number(raw, f"{item.name} 가중치") if raw else item.weight)
        default = [i.weight for i in sheet.items]
        set_path(draft, "economic_life.factor_weights", [] if weights == default else weights)


def _composition(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    table = []
    for c in range(MAX_ROWS):
        name = form.get(f"comp.{c}.name", "").strip()
        weight = form.get(f"comp.{c}.weight", "").strip()
        if not name and not weight:
            continue
        elements = []
        for e in range(MAX_ROWS):
            ename = form.get(f"comp.{c}.el.{e}.name", "").strip()
            eweight = form.get(f"comp.{c}.el.{e}.weight", "").strip()
            if not ename and not eweight:
                continue
            elements.append(
                {
                    "name": ename or f"요소기술 {e + 1}",
                    "weight": _number(eweight or "0", ename, percent=True),
                    "target": form.get(f"comp.{c}.el.{e}.target") == "on",
                }
            )
        table.append(
            {
                "name": name or f"구성기술 {c + 1}",
                "weight": _number(weight or "0", name, percent=True),
                "elements": elements,
            }
        )
    set_path(draft, "contribution.tech_share_table", table)
    if table:  # 표가 있으면 엔진이 기술의 비중을 계산한다
        set_path(draft, "contribution.tech_share", None)


def _comparables(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    if not isinstance(draft.get("royalty"), dict):
        return
    rows = []
    for i in range(MAX_ROWS):
        name = form.get(f"cmp.{i}.name", "").strip()
        rate = form.get(f"cmp.{i}.rate", "").strip()
        if not name and not rate:
            continue
        rows.append(
            {
                "name": name or f"거래사례 {i + 1}",
                "rate": _number(rate or "0", name, percent=True),
                "adopted": form.get(f"cmp.{i}.adopted") == "on",
                "source": form.get(f"cmp.{i}.source", "").strip() or None,
            }
        )
    set_path(draft, "royalty.base_rate.comparables", rows)


CASH_KINDS = {"front": "front_payments", "cost": "development_costs"}


def _rnpv_rows(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    """개발 단계 표와 Front 수입·기술개발비용 표."""
    r = draft.get("rnpv")
    if not isinstance(r, dict):
        return
    stages = []
    for i in range(MAX_ROWS):
        name = form.get(f"stg.{i}.name", "").strip()
        years = form.get(f"stg.{i}.years", "").strip()
        rate = form.get(f"stg.{i}.rate", "").strip()
        if not (name or years or rate):
            continue
        label = name or f"{i + 1}단계"
        n = _number(years or "0", f"{label} 기간")
        if n != int(n) or n < 1:
            raise FormError(f"{label} 기간: 1 이상의 정수(년)로 입력하세요")
        stages.append(
            {
                "name": label,
                "years": int(n),
                "success_rate": _number(rate or "0", f"{label} 성공확률", percent=True),
                "source": form.get(f"stg.{i}.source", "").strip() or None,
            }
        )
    r["stages"] = stages
    cash: dict[str, list[dict[str, Any]]] = {v: [] for v in CASH_KINDS.values()}
    for i in range(MAX_ROWS):
        kind = form.get(f"rcf.{i}.kind", "").strip()
        period = form.get(f"rcf.{i}.period", "").strip()
        amount = form.get(f"rcf.{i}.amount", "").strip()
        if not (period or amount):
            continue
        if kind not in CASH_KINDS:
            raise FormError(f"현금 항목 {i + 1}: 종류(Front 수입·기술개발비용)를 고르세요")
        p = _number(period or "0", f"현금 항목 {i + 1} 기간")
        if p != int(p) or p < 1:
            raise FormError(f"현금 항목 {i + 1} 기간: 1 이상의 정수(몇 번째 해)로 입력하세요")
        cash[CASH_KINDS[kind]].append(
            {
                "period": int(p),
                "amount": _clean(_number(amount or "0", f"현금 항목 {i + 1} 금액")),
                "label": form.get(f"rcf.{i}.label", "").strip() or None,
            }
        )
    r.update(cash)


def _cost_rows(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    """원가 항목 표."""
    c = draft.get("cost")
    if not isinstance(c, dict):
        return
    items = []
    for i in range(MAX_ROWS):
        name = form.get(f"cst.{i}.name", "").strip()
        amount = form.get(f"cst.{i}.amount", "").strip()
        if not (name or amount):
            continue
        label = name or f"항목 {i + 1}"
        item: dict[str, Any] = {
            "name": label,
            "amount": _clean(_number(amount or "0", f"{label} 금액")),
        }
        share = form.get(f"cst.{i}.share", "").strip()
        if share:
            item["target_share"] = _number(share, f"{label} 대상기술 비중", percent=True)
        factor = form.get(f"cst.{i}.restatement", "").strip()
        if factor:
            item["restatement"] = _clean(_number(factor, f"{label} 환산 배수"))
        year = form.get(f"cst.{i}.year", "").strip()
        if year:
            y = _number(year, f"{label} 투입 연도")
            if y != int(y):
                raise FormError(f"{label} 투입 연도: 정수로 입력하세요")
            item["year"] = int(y)
        source = form.get(f"cst.{i}.source", "").strip()
        if source:
            item["source"] = source
        items.append(item)
    c["items"] = items


def _external(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    rows = []
    weights: dict[str, float] = {}
    for name in ("기술요소법", "로열티공제법"):
        raw = form.get(f"w.{name}", "").strip()
        if raw:
            weights[name] = _number(raw, f"{name} 가중치")
    for i in range(MAX_ROWS):
        name = form.get(f"ext.{i}.method", "").strip()
        value = form.get(f"ext.{i}.value", "").strip()
        if not name:
            continue
        rows.append({"method": name, "value": _number(value or "0", name)})
        w = form.get(f"ext.{i}.weight", "").strip()
        if w:
            weights[name] = _number(w, f"{name} 가중치")
    set_path(draft, "conclusion.external", rows)
    set_path(draft, "conclusion.weights", weights)


def scenario_quick_fields(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """시나리오 덮어쓰기 중 화면에서 바로 고칠 수 있는 값 (나머지는 '그 밖의 변경'으로 표시)."""
    out: dict[str, Any] = {"rate": None, "life": None, "industry": None, "other": []}
    dr = overrides.get("discount_rate")
    if isinstance(dr, Mapping) and set(dr) <= {"method", "rate"} and dr.get("method") == "direct":
        out["rate"] = dr.get("rate")
    elif dr is not None:
        out["other"].append("discount_rate")
    el = overrides.get("economic_life")
    if isinstance(el, Mapping) and set(el) == {"final_years"}:
        out["life"] = el["final_years"]
    elif el is not None:
        out["other"].append("economic_life")
    co = overrides.get("contribution")
    if (
        isinstance(co, Mapping)
        and set(co) == {"industry_factor"}
        and set(co["industry_factor"]) == {"value"}
    ):
        out["industry"] = co["industry_factor"]["value"]
    elif co is not None:
        out["other"].append("contribution")
    out["other"] += [
        k for k in overrides if k not in ("discount_rate", "economic_life", "contribution")
    ]
    return out


def _scenarios(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    existing = {s.get("name"): s for s in draft.get("scenarios") or [] if isinstance(s, dict)}
    rows = []
    for i in range(4):
        name = form.get(f"sc.{i}.name", "").strip()
        if not name:
            continue
        before = existing.get(form.get(f"sc.{i}.orig", name)) or {}
        overrides: dict[str, Any] = copy.deepcopy(before.get("overrides") or {})
        quick = scenario_quick_fields(overrides)
        # 화면에서 고칠 수 있는 값만 다시 쓰고, 화면 밖의 변경은 그대로 둔다
        rate = form.get(f"sc.{i}.rate", "").strip()
        if "discount_rate" not in quick["other"]:
            overrides.pop("discount_rate", None)
            if rate:
                overrides["discount_rate"] = {
                    "method": "direct",
                    "rate": _number(rate, "할인율", percent=True),
                }
        life = form.get(f"sc.{i}.life", "").strip()
        if "economic_life" not in quick["other"]:
            overrides.pop("economic_life", None)
            if life:
                overrides["economic_life"] = {"final_years": _number(life, "수명")}
        industry = form.get(f"sc.{i}.industry", "").strip()
        if "contribution" not in quick["other"]:
            overrides.pop("contribution", None)
            if industry:
                overrides["contribution"] = {
                    "industry_factor": {"value": _number(industry, "산업기술요소", percent=True)}
                }
        rows.append(
            {
                "name": name,
                "description": form.get(f"sc.{i}.description", "").strip() or None,
                "overrides": overrides,
            }
        )
    draft["scenarios"] = rows


SPECIALS: dict[str, Callable[[dict[str, Any], Mapping[str, str]], None]] = {
    "rnpv_rows": _rnpv_rows,
    "cost_rows": _cost_rows,
    "composition": _composition,
    "comparables": _comparables,
    "external": _external,
    "scenarios": _scenarios,
}


def _post_process(section: Section, draft: dict[str, Any]) -> None:
    """방식 선택에 따라 엔진이 거부하는 반대쪽 값을 정리한다."""
    if section.id == "contribution":
        ts = get_path(draft, "contribution.tech_strength") or {}
        if ts.get("technical_scores"):
            ts["value"] = None
    if section.id == "discount":
        b = get_path(draft, "discount_rate.buildup")
        if isinstance(b, dict) and b.get("tech_risk_method") == "scores":
            b["tech_risk_premium"] = None
        if get_path(draft, "discount_rate.method") == "direct":
            set_path(draft, "discount_rate.buildup", None)
        elif isinstance(b, dict) and b.get("debt_spread") is not None:
            b["company_size"] = b.get("company_size")
    if section.id == "operating":
        op = draft.get("operating")
        if isinstance(op, dict):
            if op.get("capex_method") == "industry_average":
                op["capex_ratio"] = 0.0  # 업종 평균 방식에서는 쓰지 않는다 (엔진이 거부)
            else:
                op.pop("asset_intensity", None)
                op.pop("capex_rationale", None)
    if section.id == "conclusion":
        c = draft.get("conclusion")
        if isinstance(c, dict) and not any(
            c.get(k) for k in ("method", "rationale", "selected", "value", "external", "weights")
        ):
            draft.pop("conclusion")  # 비어 있으면 결론 없음 (선택 항목)
    if section.id == "royalty" and isinstance(draft.get("royalty"), dict):
        _royalty_post(draft["royalty"])
    if section.id == "rnpv" and isinstance(draft.get("rnpv"), dict):
        r = draft["rnpv"]
        if r.get("variant", "general") == "general":
            for key in ("royalty_rate", *CASH_KINDS.values()):
                r.pop(key, None)  # 일반 rNPV에는 없는 입력 (엔진이 거부)
    if section.id == "cost" and isinstance(draft.get("cost"), dict):
        c = draft["cost"]
        for key in ("opportunity_cost", "functional_obsolescence", "economic_obsolescence"):
            adj = c.get(key)
            if isinstance(adj, dict) and not any(v is not None for v in adj.values()):
                c.pop(key)  # 비어 있으면 반영하지 않음
    if section.id == "revenue":
        method = get_path(draft, "revenue.method")
        for key, keep in (
            ("values", "explicit"),
            ("growth_rates", "growth"),
            ("market_size", "market_share"),
            ("market_share", "market_share"),
        ):
            if method != keep:
                set_path(draft, f"revenue.{key}", [])


def _royalty_post(r: dict[str, Any]) -> None:
    """모델에 맞지 않는 반대쪽 입력을 지운다 (엔진은 섞어 넣으면 거부한다)."""
    base = r.get("base_rate")
    if isinstance(base, dict):
        industry = base.get("industry")
        # 거래사례를 고르면 업종 통계 칸이 숨겨져 빈 값만 남는다: 빈 블록은 지운다
        if isinstance(industry, dict) and all(v in (None, "") for v in industry.values()):
            base.pop("industry")
    if r.get("model", "model_1") == "model_1":
        r.pop("adjustment2", None)
        r.pop("ip_validity", None)
        adj = r.get("adjustment")
        if isinstance(adj, dict) and adj.get("scores"):
            adj["value"] = None
        return
    r.pop("adjustment", None)
    r.pop("pioneering_rate", None)
    r.pop("pioneering_reason", None)
    a2 = r.setdefault("adjustment2", {})
    if a2.get("rational_rate") is not None:
        a2.pop("scores", None)  # 직접 입력이 점수보다 우선
    elif not a2.get("scores"):
        a2.pop("scores", None)
    ipv = r.get("ip_validity")
    if isinstance(ipv, dict):
        if ipv.get("scores"):
            ipv.pop("value", None)
        elif ipv.get("value") is None:
            r.pop("ip_validity")  # 유효성 미반영 (엔진이 경고)


def section_errors(section: Section, errors: list[str]) -> list[str]:
    prefixes = section.error_prefixes
    return [e for e in errors if e.split(":", 1)[0].startswith(prefixes)] if prefixes else []
