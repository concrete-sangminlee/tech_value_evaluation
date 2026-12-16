"""평가 입력 화면의 정의: 필드·점수표·섹션 (Phase C C2).

화면은 이 정의로 그리고, 제출된 폼은 `forms`가 이 정의로 엔진 입력(dict)에 반영한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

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


def _clean(value: float) -> float | int:
    return int(value) if float(value).is_integer() and abs(value) < 1e15 else value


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
MODEL_1: dict[str, tuple[str, ...]] = {"royalty.model": ("model_1", "None")}
MODEL_2: dict[str, tuple[str, ...]] = {"royalty.model": ("model_2",)}
ADJ_SHEET = Sheet(
    "adjustment",
    "조정계수1 (표 31, 15개 항목)",
    ROYALTY_ADJUSTMENT_ITEMS,
    (("royalty.adjustment.scores", 0, 15),),
    -2,
    2,
    ADJ,
    help="조정계수1 = 1 + 총점 ÷ 30 (0~2배)",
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
                "operating.nwc_idle",
                "매출이 없는 해(준비기간)의 운전자본 (고르지 않으면 기관 기본값)",
                "select",
                options=(
                    ("release", "매출 × 비율대로 0이 되어 환입, 매출이 생기면 다시 투입"),
                    ("hold", "직전 잔액 유지, 매출이 생기는 해에 차이만 투입"),
                ),
            ),
            Field(
                "operating.investment_recovery",
                "마지막 해 투자액 회수 포함 (가이드 p.96)",
                "checkbox",
            ),
            Field("operating.source", "근거", "text"),
        ),
        error_prefixes=("operating",),
        intro="첫 해에만 값을 넣으면 모든 연도에 같은 비율을 씁니다. 유사기업 평균을 적용한 "
        "비율은 비워 두세요 (다음 '유사기업 재무정보' 섹션).",
    ),
    Section(
        "peers",
        "유사기업 재무정보",
        (
            Field(
                "operating.peers.weighting",
                "평균 방식 (고르지 않으면 기관 기본값)",
                "select",
                options=(
                    ("recent", "최근 연도 가중평균 (오래된 해부터 1, 2, 3 …)"),
                    ("simple", "단순평균"),
                ),
            ),
            Field("operating.peers.rationale", "유사기업 선정 기준과 활용 사유", "text"),
        ),
        special=("peer_rows",),
        error_prefixes=("operating.peers",),
        intro="사업계획을 믿기 어렵거나 신사업인 경우 대상기술 제품과 같거나 비슷한 제품을 "
        "사업화하는 3~5개 유사기업의 재무정보를 씁니다 (가이드 p.80 ③). 연도별 기업 평균을 "
        "구한 뒤 평균하고, 적용을 고른 비율은 비용·투자 섹션의 값 대신 씁니다.",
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
            Field(
                "cost.obsolescence_order",
                "진부화 차감 순서 (고르지 않으면 기관 기본값)",
                "select",
                options=(
                    ("parallel", "두 진부화를 모두 원가 기준으로 계산해 함께 뺀다"),
                    ("sequential", "기능적 진부화를 먼저 빼고 남은 금액에 경제적 진부화 적용"),
                ),
                help="비율·경과연수로 넣은 경제적 진부화에만 영향이 있습니다",
            ),
        ),
        special=("cost_rows",),
        purposes=("tech_transfer", "ip_collateral", "in_kind_contribution"),
        error_prefixes=("cost",),
        intro="기술의 가치 = 원가 + 기회비용 − 기능적 진부화 − 경제적 진부화 (가이드 p.34). "
        "조정 항목은 금액·비율·(경제적 진부화) 경과/내용연수 중 하나만 넣으세요. 미래수익을 "
        "반영하지 못하는 한계가 보고서에 자동으로 적힙니다.",
    ),
    Section(
        "market",
        "시장접근법 (거래사례비교법)",
        (
            Field("market", "시장접근법을 함께 적용 (유사 기술의 거래사례가 있을 때)", "checkbox"),
            Field(
                "market.adjustment",
                "조정 방식 (고르지 않으면 기관 기본값)",
                "select",
                options=(
                    ("multiply", "비교 요소별 조정 비율의 곱"),
                    ("add", "1 + Σ(조정 비율 − 1), 증감률의 합"),
                ),
            ),
            Field(
                "market.aggregation",
                "대표값 (고르지 않으면 기관 기본값)",
                "select",
                options=(
                    ("median", "채택 사례 조정가액의 중앙값"),
                    ("mean", "채택 사례 조정가액의 산술평균"),
                ),
            ),
            Field("market.rationale", "시장접근법을 쓰는 이유와 사례 선정 기준", "text"),
        ),
        special=("market_rows",),
        purposes=("tech_transfer", "ip_collateral", "in_kind_contribution"),
        error_prefixes=("market",),
        intro="조정가액 = 거래금액 × 시점수정 배수 × 조정 배수. 조정 비율은 대상기술 ÷ "
        "사례기술 (1.10이면 대상기술이 10% 우위)이고, 조정 배수는 비율의 곱 또는 증감률의 합으로 "
        "구합니다. 사례기술과 대상기술의 차이에 대한 분석 "
        "근거를 적어야 하고, 조정이 어려우면 다른 방법이 적절합니다 (가이드 p.26).",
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
                    ("시장접근법", "시장접근법 (거래사례비교법)"),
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
MAX_PEER_ROWS = 15  # 유사기업 5개사 × 3개년
MARKET_FACTORS = ("기술성", "권리성", "시장성", "사업성")
