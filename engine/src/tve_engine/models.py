"""평가 입력·결과 모델.

입력은 평가 1건을 정의하는 YAML/JSON 문서와 1:1로 대응한다. 모든 모델은 알 수 없는 필드를
거부(extra="forbid")해서 오타가 조용히 무시되지 않게 한다.

금액은 모두 ``meta.currency_unit`` 단위(기본: 백만원)의 실수다. 비율은 0~1 소수다(15% → 0.15).
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# ---------------------------------------------------------------------------
# 공통
# ---------------------------------------------------------------------------


class StrictModel(BaseModel):
    # NaN·무한대는 입력에서 거부한다 (조용히 NaN 결과가 되는 것 방지, E2 V4)
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


Ratio = Annotated[float, Field(ge=0.0, le=1.0)]
RatioSeries = float | list[float]

# 기술성·사업성 평가표 항목 수 (2021 실무가이드, 2차 자료로 확인)
TECH_STRENGTH_ITEMS_PER_GROUP = 10
SCORE_MIN, SCORE_MAX = 1, 5


class VerificationStatus(StrEnum):
    """산식·기준 데이터의 검증 상태."""

    VERIFIED = "verified"  # 원문과 대조 완료
    SECONDARY = "secondary"  # 2차 자료로만 확인
    UNVERIFIED = "unverified"  # 확인 필요 (구현상 가정)
    EXAMPLE = "example"  # 예시값: 실제 평가에 사용 금지


class Methodology(StrEnum):
    KR_GUIDE_2021 = "kr-guide-2021"
    KR_GUIDE_2014 = "kr-guide-2014"


class Purpose(StrEnum):
    IP_COLLATERAL = "ip_collateral"
    TECH_TRANSFER = "tech_transfer"
    IN_KIND_CONTRIBUTION = "in_kind_contribution"


class CurrencyUnit(StrEnum):
    WON = "원"
    THOUSAND_WON = "천원"
    MILLION_WON = "백만원"
    HUNDRED_MILLION_WON = "억원"

    @property
    def won_multiplier(self) -> float:
        """이 단위 1이 몇 원인지."""
        return {
            CurrencyUnit.WON: 1.0,
            CurrencyUnit.THOUSAND_WON: 1e3,
            CurrencyUnit.MILLION_WON: 1e6,
            CurrencyUnit.HUNDRED_MILLION_WON: 1e8,
        }[self]


class Meta(StrictModel):
    name: str
    valuation_date: date
    currency_unit: CurrencyUnit = CurrencyUnit.MILLION_WON
    methodology: Methodology = Methodology.KR_GUIDE_2021
    purpose: Purpose = Purpose.IP_COLLATERAL
    first_projection_year: int | None = Field(
        default=None, description="첫 추정 연도. 없으면 평가기준일 연도 + 1"
    )

    @property
    def start_year(self) -> int:
        return self.first_projection_year or self.valuation_date.year + 1

    @property
    def discount_offset(self) -> float:
        """평가기준일부터 첫 추정연도 시작(1월 1일)까지의 기간(년). 연말 기준일이면 0.

        추정은 연 단위(1~12월)라서, 기준일이 연중이면 그만큼 할인 시점을 늦춘다.
        """
        days = (date(self.start_year, 1, 1) - self.valuation_date).days - 1
        return max(days, 0) / 365

    @model_validator(mode="after")
    def _projection_start(self) -> Meta:
        first = date(self.start_year, 1, 1)
        if self.valuation_date > first:
            raise ValueError(
                f"첫 추정연도 {self.start_year}년이 평가기준일 {self.valuation_date} 이전에 "
                "시작합니다. 첫 추정연도는 평가기준일 다음 해(또는 기준일이 1월 1일인 해)부터입니다"
            )
        if self.start_year < 1950 or self.start_year > 2200:
            raise ValueError(f"첫 추정연도 {self.start_year}년을 확인하세요")
        return self


# ---------------------------------------------------------------------------
# 경제적 수명
# ---------------------------------------------------------------------------


class TctBasis(StrictModel):
    """특허인용수명(TCT) 기준값. 기술분야(IPC subclass)별 분포의 사분위수."""

    q1: float = Field(gt=0)
    median: float = Field(gt=0)
    q3: float = Field(gt=0)
    ipc: str | None = None
    source: str | None = None

    @model_validator(mode="after")
    def _ordered(self) -> TctBasis:
        if not self.q1 <= self.median <= self.q3:
            raise ValueError("TCT 사분위수는 q1 ≤ median ≤ q3 이어야 합니다")
        return self


class FactorScale(StrictModel):
    min: int = SCORE_MIN
    max: int = SCORE_MAX

    @model_validator(mode="after")
    def _range(self) -> FactorScale:
        if self.min >= self.max:
            raise ValueError("영향요인 점수 척도는 min < max 이어야 합니다")
        return self


class EconomicLifeInput(StrictModel):
    method: Literal["direct", "tct_adjusted", "tct_model1"] = Field(
        description="direct: 직접 / tct_adjusted: TCT 보간(모델 Ⅱ) / "
        "tct_model1: TCT × (1 + 평점/20)"
    )
    years: float | None = Field(default=None, gt=0, le=50, description="direct 방식의 수명")
    tct: TctBasis | None = None
    factor_scores: list[int] = Field(default_factory=list, description="기술수명 영향요인 점수")
    factor_scale: FactorScale = FactorScale()
    factor_weights: list[float] = Field(
        default_factory=list, description="영향요인 가중치 (가이드 표 17, 비우면 동일 가중)"
    )
    base_pct: float = Field(
        default=60.0,
        gt=20,
        lt=100,
        description="기준값(%). 기본 60%, 기관 평가 평균으로 바꿀 수 있음",
    )
    elapsed_since_registration: float | None = Field(
        default=None,
        ge=0,
        description="특허 등록 후 경과연수 (TCT 기반 수명에서 뺀다, 가이드 3단계)",
    )
    commercialization_lead_years: int = Field(
        default=0,
        ge=0,
        le=10,
        description="사업화 준비기간(년): 현금흐름 추정기간에 더한다 (5단계)",
    )
    legal_remaining_years: float | None = Field(
        default=None,
        gt=0,
        description="권리의 법적 잔존기간. 경제적 수명은 이를 넘을 수 없다 (p.72)",
    )
    term_extension_years: float | None = Field(
        default=None,
        ge=0,
        le=5,
        description="의약품 특허권 존속기간 연장(최대 5년). 넣으면 현금흐름 추정기간"
        "(준비기간 + 수명)을 법적 잔존기간 + 연장기간으로 제한한다 (pp.160~161)",
    )
    final_years: float | None = Field(
        default=None, gt=0, le=50, description="평가자 합의로 확정한 수명. 있으면 계산값보다 우선"
    )
    rounding: Literal["prorate", "floor", "round"] = Field(
        default="round",
        description="소수 수명 처리: 반올림(가이드 p.72) / 내림 / 마지막 기간 비례 배분(가이드 외)",
    )
    source: str | None = None

    @model_validator(mode="after")
    def _method_fields(self) -> EconomicLifeInput:
        if self.method == "direct" and self.years is None:
            raise ValueError("method=direct 이면 years가 필요합니다")
        if self.method == "tct_model1":
            if self.tct is None or not self.factor_scores:
                raise ValueError("method=tct_model1 이면 tct와 factor_scores가 필요합니다")
            if len(self.factor_scores) != 10 or any(not -2 <= x <= 2 for x in self.factor_scores):
                raise ValueError("모델 Ⅰ 영향요인은 10개 항목 −2~+2점입니다")
        if self.method == "tct_adjusted":
            if self.tct is None:
                raise ValueError("method=tct_adjusted 이면 tct가 필요합니다")
            if not self.factor_scores:
                raise ValueError("method=tct_adjusted 이면 factor_scores가 필요합니다")
            lo, hi = self.factor_scale.min, self.factor_scale.max
            bad = [s for s in self.factor_scores if not lo <= s <= hi]
            if bad:
                raise ValueError(f"영향요인 점수는 {lo}~{hi} 범위여야 합니다: {bad}")
            if self.factor_weights and len(self.factor_weights) != len(self.factor_scores):
                raise ValueError("factor_weights와 factor_scores의 개수가 같아야 합니다")
            if any(w <= 0 for w in self.factor_weights):
                raise ValueError("영향요인 가중치는 양수여야 합니다")
        return self


# ---------------------------------------------------------------------------
# 매출·영업·세금
# ---------------------------------------------------------------------------


class RevenueInput(StrictModel):
    method: Literal["explicit", "growth", "market_share"]
    base_year_revenue: float = Field(ge=0, description="직전 연도 실적 매출 (운전자본 기준점)")
    values: list[float] = Field(default_factory=list, description="explicit: 연도별 매출")
    growth_rates: list[float] = Field(default_factory=list, description="growth: 연도별 성장률")
    market_size: list[float] = Field(default_factory=list, description="market_share: 시장 규모")
    market_share: list[Ratio] = Field(default_factory=list, description="market_share: 점유율")
    source: str | None = None

    @model_validator(mode="after")
    def _method_fields(self) -> RevenueInput:
        if self.method == "explicit" and not self.values:
            raise ValueError("method=explicit 이면 values가 필요합니다")
        if self.method == "growth" and not self.growth_rates:
            raise ValueError("method=growth 이면 growth_rates가 필요합니다")
        if self.method == "growth" and any(g <= -1 for g in self.growth_rates):
            raise ValueError("성장률은 -100%보다 커야 합니다")
        if self.method == "market_share":
            if not self.market_size or not self.market_share:
                raise ValueError("method=market_share 이면 market_size와 market_share가 필요합니다")
            if len(self.market_size) != len(self.market_share):
                raise ValueError("market_size와 market_share의 길이가 같아야 합니다")
        if any(v < 0 for v in self.values) or any(v < 0 for v in self.market_size):
            raise ValueError("매출과 시장 규모는 음수일 수 없습니다")
        return self


def _check_series(name: str, series: RatioSeries, upper: float) -> None:
    values = series if isinstance(series, list) else [series]
    if not values:
        raise ValueError(f"{name}: 빈 목록입니다")
    bad = [v for v in values if not 0.0 <= v <= upper]
    if bad:
        raise ValueError(f"{name}: 0~{upper} 범위를 벗어난 값 {bad}")


class PeerYear(StrictModel):
    year: int = Field(ge=1950, le=2200)
    cogs_ratio: float | None = Field(default=None, ge=0, le=1.5, description="매출원가율")
    sga_ratio: float | None = Field(default=None, ge=0, le=1.5, description="판관비율")


class PeerCompany(StrictModel):
    name: str = Field(min_length=1)
    years: list[PeerYear] = Field(min_length=1)
    source: str | None = Field(default=None, description="자료 출처 (예: DART 사업보고서)")
    note: str | None = Field(default=None, description="선정 사유·특이사항")

    @model_validator(mode="after")
    def _years(self) -> PeerCompany:
        years = [y.year for y in self.years]
        if len(years) != len(set(years)):
            raise ValueError(f"{self.name}: 연도가 중복됩니다")
        return self


class PeerInput(StrictModel):
    """유사기업 재무정보 활용 (2021 실무가이드 p.80 ③, 「기술평가기준 운영지침」 제44조).

    대상기술 제품과 같거나 비슷한 제품을 사업화하는 3~5개 유사기업의 비율을 평균한다.
    연도별로 기업 평균을 낸 뒤, recent는 최근 연도에 큰 가중치(오래된 해부터 1, 2, 3 …)를 준다.
    """

    companies: list[PeerCompany] = Field(min_length=1)
    weighting: Literal["recent", "simple"] = Field(
        default="recent", description="recent: 최근 연도 가중평균, simple: 단순평균"
    )
    apply: list[Literal["cogs_ratio", "sga_ratio"]] = Field(
        default_factory=list, description="평가 비율 대신 유사기업 평균을 쓸 항목"
    )
    rationale: str | None = Field(default=None, description="유사기업 선정 기준과 활용 사유")

    @model_validator(mode="after")
    def _names(self) -> PeerInput:
        names = [c.name for c in self.companies]
        if len(names) != len(set(names)):
            raise ValueError("유사기업 이름이 중복됩니다")
        if len(self.apply) != len(set(self.apply)):
            raise ValueError("apply 항목이 중복됩니다")
        return self


class OperatingInput(StrictModel):
    """매출 대비 비율로 표현한 비용·투자 가정. 값 하나면 전 기간 동일, 목록이면 연도별."""

    cogs_ratio: RatioSeries | None = Field(
        default=None, description="매출원가율 (감가상각비 포함). peers.apply로 대신할 수 있다"
    )
    sga_ratio: RatioSeries | None = Field(
        default=None, description="판매비와관리비율 (감가상각비 포함). peers.apply로 대신할 수 있다"
    )
    depreciation_ratio: RatioSeries = Field(default=0.0, description="감가상각비율 (가산용)")
    capex_ratio: RatioSeries = Field(default=0.0, description="자본적지출 비율")
    capex_method: Literal["ratio", "industry_average"] = Field(
        default="ratio",
        description="ratio: 매출 × 자본적지출 비율 (직접 추정한 비율). industry_average: "
        "(매출ₜ − 매출ₜ₋₁) × 유·무형자산 비중ₜ + 감가상각비ₜ (가이드 pp.94~95, 직접 추정이 "
        "어려울 때만)",
    )
    asset_intensity: RatioSeries | None = Field(
        default=None,
        description="industry_average: 업종 평균 유·무형자산 비중 (유형자산/매출 + 무형자산/매출)",
    )
    capex_rationale: str | None = Field(
        default=None, description="industry_average: 직접 추정이 어려운 사유와 업종 자료 출처"
    )
    nwc_ratio: RatioSeries = Field(default=0.0, description="순운전자본 비율 (매출 대비 잔액)")
    nwc_idle: Literal["release", "hold"] = Field(
        default="release",
        description="매출이 0인 기간(사업화 준비기간 등)의 운전자본. release: 매출 × 비율대로 "
        "0으로 줄어 환입된다. hold: 직전 잔액을 유지하고 매출이 생기는 해에 차이만 투입한다",
    )
    investment_recovery: bool = Field(
        default=True,
        description="마지막 기간에 투자액 회수(자본적지출 누계 − 감가상각 누계 "
        "+ 운전자본 증가 누계)를 더한다 (가이드 p.96)",
    )
    source: str | None = None
    peers: PeerInput | None = Field(
        default=None, description="유사기업 재무정보 (가이드 p.80 ③, 3~5개사)"
    )

    @model_validator(mode="after")
    def _ranges(self) -> OperatingInput:
        peers = self.peers
        applied = set(peers.apply) if peers is not None else set()
        for key, label in (("cogs_ratio", "매출원가율"), ("sga_ratio", "판관비율")):
            value = getattr(self, key)
            if peers is not None and key in applied:
                if value is not None:
                    raise ValueError(
                        f"{key}: 유사기업 평균을 적용하면 {label}을 직접 넣지 않습니다"
                    )
                rows = [y for c in peers.companies for y in c.years]
                if all(getattr(y, key) is None for y in rows):
                    raise ValueError(f"유사기업 자료에 {label}({key})이 없습니다")
            elif value is None:
                raise ValueError(f"{key}({label})가 필요합니다")
            else:
                _check_series(key, value, 1.5)
        _check_series("depreciation_ratio", self.depreciation_ratio, 1.0)
        _check_series("capex_ratio", self.capex_ratio, 1.0)
        _check_series("nwc_ratio", self.nwc_ratio, 1.0)
        if self.capex_method == "industry_average":
            if self.asset_intensity is None:
                raise ValueError("capex_method=industry_average 이면 asset_intensity가 필요합니다")
            _check_series("asset_intensity", self.asset_intensity, 10.0)
            if not (self.capex_rationale or "").strip():
                raise ValueError(
                    "업종 평균 방식은 직접 추정이 어려울 때만 씁니다: "
                    "capex_rationale에 사유를 적으세요"
                )
            nonzero = self.capex_ratio if isinstance(self.capex_ratio, list) else [self.capex_ratio]
            if any(v != 0 for v in nonzero):
                raise ValueError("업종 평균 방식에서는 capex_ratio를 쓰지 않습니다 (0으로 두세요)")
        elif self.asset_intensity is not None:
            raise ValueError("asset_intensity는 capex_method=industry_average 일 때만 씁니다")
        return self


class TaxBracket(StrictModel):
    lower_won: float = Field(ge=0, description="과세표준 구간 하한 (원)")
    upper_won: float | None = Field(default=None, description="구간 상한 (원). 없으면 무한대")
    rate: Ratio


class TaxInput(StrictModel):
    method: Literal["flat", "progressive"]
    rate: Ratio | None = Field(default=None, description="flat: 지방소득세 포함 실효세율")
    table: str | None = Field(default=None, description="progressive: 기준표 ID")
    brackets: list[TaxBracket] = Field(default_factory=list, description="progressive: 직접 입력")
    local_tax_multiplier: float = Field(
        default=1.1, ge=1.0, le=1.5, description="progressive: 지방소득세 배수 (세율 × 1.1)"
    )

    @model_validator(mode="after")
    def _method_fields(self) -> TaxInput:
        if self.method == "flat" and self.rate is None:
            raise ValueError("method=flat 이면 rate가 필요합니다")
        if self.method == "progressive" and not (self.table or self.brackets):
            raise ValueError("method=progressive 이면 table 또는 brackets가 필요합니다")
        if self.table and self.brackets:
            raise ValueError("table과 brackets 중 하나만 지정하세요")
        return self


# ---------------------------------------------------------------------------
# 기술기여도
# ---------------------------------------------------------------------------


class IndustryFactorInput(StrictModel):
    """산업기술요소 = 최대실현 무형자산가치비율 × 평균기술자산비율."""

    value: Ratio | None = None
    max_intangible_ratio: Ratio | None = None
    avg_tech_asset_ratio: Ratio | None = None
    industry_code: str | None = None
    source: str | None = None

    @model_validator(mode="after")
    def _one_way(self) -> IndustryFactorInput:
        components = (self.max_intangible_ratio, self.avg_tech_asset_ratio)
        has_components = all(c is not None for c in components)
        if self.value is None and not has_components:
            raise ValueError(
                "산업기술요소는 value 또는 "
                "(max_intangible_ratio, avg_tech_asset_ratio)가 필요합니다"
            )
        if self.value is not None and any(c is not None for c in components):
            raise ValueError("산업기술요소는 value와 구성요소 중 한 가지 방식만 지정하세요")
        return self


class TechStrengthInput(StrictModel):
    """개별기술강도. 평가표 점수(기술성 10 + 사업성 10, 각 1~5점) 또는 확정값."""

    value: float | None = Field(default=None, ge=0.2, le=1.0)
    technical_scores: list[int] = Field(default_factory=list)
    business_scores: list[int] = Field(default_factory=list)
    source: str | None = None

    @model_validator(mode="after")
    def _one_way(self) -> TechStrengthInput:
        has_scores = bool(self.technical_scores or self.business_scores)
        if self.value is None and not has_scores:
            raise ValueError("개별기술강도는 value 또는 평가표 점수가 필요합니다")
        if self.value is not None and has_scores:
            raise ValueError("개별기술강도는 value와 점수 중 한 가지 방식만 지정하세요")
        if has_scores:
            for name, scores in (
                ("technical_scores", self.technical_scores),
                ("business_scores", self.business_scores),
            ):
                if len(scores) != TECH_STRENGTH_ITEMS_PER_GROUP:
                    raise ValueError(
                        f"{name}는 {TECH_STRENGTH_ITEMS_PER_GROUP}개 항목이어야 합니다 "
                        f"(현재 {len(scores)}개)"
                    )
                bad = [s for s in scores if not SCORE_MIN <= s <= SCORE_MAX]
                if bad:
                    raise ValueError(
                        f"{name} 점수는 {SCORE_MIN}~{SCORE_MAX} 범위여야 합니다: {bad}"
                    )
        return self


class CompositionElement(StrictModel):
    name: str
    weight: Ratio = Field(description="요소기술 비중 (B), 구성기술 안에서 합 100%")
    target: bool = Field(default=False, description="대상기술(특허)이 이 요소기술을 구현하는가")


class CompositionComponent(StrictModel):
    name: str
    weight: Ratio = Field(description="구성기술 비중 (A), 합 100%")
    elements: list[CompositionElement] = Field(default_factory=list)


class ContributionInput(StrictModel):
    industry_factor: IndustryFactorInput
    tech_share: Ratio | None = Field(default=None, description="기술의 비중 (2021판)")
    tech_share_source: str | None = None
    tech_share_table: list[CompositionComponent] = Field(
        default_factory=list,
        description="기술구성표 (표 28). 있으면 기술의 비중을 계산한다",
    )
    tech_strength: TechStrengthInput

    @model_validator(mode="before")
    @classmethod
    def _composition(cls, data: Any) -> Any:
        if not isinstance(data, dict) or not data.get("tech_share_table"):
            return data
        from .scoring import composition_share

        table = [
            CompositionComponent.model_validate(c) if isinstance(c, dict) else c
            for c in data["tech_share_table"]
        ]
        share = composition_share(
            [(c.weight, [(e.weight, e.target) for e in c.elements]) for c in table]
        )
        given = data.get("tech_share")
        if given is not None and abs(float(given) - share) > 1e-9:
            raise ValueError(
                f"tech_share {float(given):.4%}가 기술구성표 계산값 {share:.4%}와 다릅니다"
            )
        return {
            **data,
            "tech_share": share,
            "tech_share_source": data.get("tech_share_source") or "기술구성표",
        }


# ---------------------------------------------------------------------------
# 할인율
# ---------------------------------------------------------------------------

CompanySize = Literal["large_unlisted", "medium", "small", "startup"]


class WaccBuildupInput(StrictModel):
    risk_free_rate: float = Field(ge=0, lt=0.5)
    beta: float = Field(ge=0, le=5)
    market_risk_premium: float = Field(ge=0, lt=0.5)
    size_premium: float = Field(default=0.0, ge=0, lt=0.5)
    tech_risk_premium: float = Field(default=0.0, ge=0, lt=0.5)
    tech_risk_premium_target: Literal["equity", "wacc"] = Field(
        default="equity", description="기술사업화 위험프리미엄을 더할 위치"
    )
    tech_risk_scores: list[int] = Field(
        default_factory=list, description="기술사업화 위험 평가 점수 10항목 (1~5점, 표 24)"
    )
    tech_risk_method: Literal["direct", "scores"] = Field(
        default="direct", description="scores: 평가 점수로 위험프리미엄을 계산 (p.102 함수)"
    )
    base_cost_of_debt: float = Field(ge=0, lt=0.5, description="기준 차입금리")
    debt_spread: float | None = Field(default=None, ge=0, lt=0.5, description="추가위험 스프레드")
    company_size: CompanySize | None = Field(
        default=None, description="debt_spread가 없을 때 기준표에서 스프레드를 찾을 기업 규모"
    )
    debt_ratio: Ratio = Field(description="타인자본 비중 D/(D+E)")
    marginal_tax_rate: Ratio = Field(description="이자비용 절세효과에 쓰는 한계세율")
    spread_table: str = "kr-debt-spread-2021"
    source: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _risk_from_scores(cls, data: Any) -> Any:
        if not isinstance(data, dict) or data.get("tech_risk_method") != "scores":
            return data
        from .scoring import TECH_RISK_ITEMS, tech_risk_premium

        scores = list(data.get("tech_risk_scores") or [])
        if len(scores) != len(TECH_RISK_ITEMS) or any(not 1 <= s <= 5 for s in scores):
            raise ValueError(f"기술사업화 위험 평가는 {len(TECH_RISK_ITEMS)}개 항목 1~5점입니다")
        premium = tech_risk_premium(sum(scores))
        given = data.get("tech_risk_premium")
        if given not in (None, 0, 0.0) and abs(float(given) - premium) > 1e-9:
            raise ValueError(
                f"tech_risk_premium {float(given):.4%}가 평가 점수 계산값 {premium:.4%}와 다릅니다"
            )
        return {**data, "tech_risk_premium": premium}

    @model_validator(mode="after")
    def _spread(self) -> WaccBuildupInput:
        if self.debt_spread is None and self.company_size is None:
            raise ValueError("debt_spread 또는 company_size 중 하나가 필요합니다")
        return self


class DiscountRateInput(StrictModel):
    method: Literal["direct", "wacc_buildup"]
    rate: float | None = Field(default=None, gt=0, lt=1)
    buildup: WaccBuildupInput | None = None
    source: str | None = None

    @model_validator(mode="after")
    def _method_fields(self) -> DiscountRateInput:
        if self.method == "direct" and self.rate is None:
            raise ValueError("method=direct 이면 rate가 필요합니다")
        if self.method == "wacc_buildup" and self.buildup is None:
            raise ValueError("method=wacc_buildup 이면 buildup이 필요합니다")
        return self


class DiscountingInput(StrictModel):
    convention: Literal["end_of_year", "mid_year"] = "end_of_year"


# ---------------------------------------------------------------------------
# 민감도·시나리오
# ---------------------------------------------------------------------------


class SensitivityInput(StrictModel):
    discount_rate_deltas: list[float] = Field(
        default_factory=lambda: [-0.02, -0.01, 0.0, 0.01, 0.02]
    )
    contribution_multipliers: list[float] = Field(default_factory=lambda: [0.8, 0.9, 1.0, 1.1, 1.2])
    life_deltas: list[float] = Field(default_factory=lambda: [-1.0, 0.0, 1.0])
    revenue_multipliers: list[float] = Field(default_factory=lambda: [0.9, 1.0, 1.1])
    two_way: bool = True

    @model_validator(mode="after")
    def _positive_multipliers(self) -> SensitivityInput:
        for name in ("contribution_multipliers", "revenue_multipliers"):
            if any(m <= 0 for m in getattr(self, name)):
                raise ValueError(f"{name}: 배수는 0보다 커야 합니다")
        return self


class ScenarioInput(StrictModel):
    name: str
    description: str | None = None
    overrides: dict[str, Any] = Field(description="기본 입력에 덮어쓸 값 (중첩 딕셔너리)")


# ---------------------------------------------------------------------------
# 로열티공제법 (2021 실무가이드 Ⅳ장, pp.121~143)
# ---------------------------------------------------------------------------

ROYALTY_ADJ_ITEMS = 15  # 조정계수1 항목 수 (기술성 6, 권리성 3, 시장성·사업성 6), p.128
ROYALTY_ADJ_DIVISOR = 30  # 조정계수1 = 1 + 총점/30 (표 31 예시)


class ComparableDeal(StrictModel):
    name: str
    rate: Ratio = Field(description="매출액 대비 경상로열티율")
    adopted: bool = True
    source: str | None = None
    note: str | None = None


class IndustryRoyaltyStats(StrictModel):
    industry_code: str
    q1: Ratio
    median: Ratio
    q3: Ratio
    source: str | None = None

    @model_validator(mode="after")
    def _order(self) -> IndustryRoyaltyStats:
        if not self.q1 <= self.median <= self.q3:
            raise ValueError("업종별 로열티율은 Q1 ≤ 중앙값 ≤ Q3 이어야 합니다")
        return self


class BaseRoyaltyInput(StrictModel):
    """기준 로열티율. 결정 순서: ① 유사 거래사례 ② 업종별 통계 ③ 상관행법 (p.124~126)."""

    method: Literal["comparable", "industry_stats", "rule_of_thumb"]
    comparables: list[ComparableDeal] = Field(default_factory=list)
    industry: IndustryRoyaltyStats | None = None
    point: Literal["q1", "median", "q3"] = Field(
        default="median", description="업종별 통계에서 쓸 값. 중앙값이 원칙, Q1·Q3는 사유 필요"
    )
    operating_margin: float | None = Field(
        default=None, gt=0, lt=1, description="상관행법: 영업이익률"
    )
    profit_split: Ratio = Field(default=0.25, description="상관행법: 영업이익률에 곱할 비율 (25%)")
    rationale: str | None = Field(default=None, description="방법·대표값 선택 사유")
    skipped_steps_reason: str | None = Field(
        default=None, description="앞 순서 방법(거래사례 등)을 쓰지 않은 사유"
    )

    @model_validator(mode="after")
    def _fields(self) -> BaseRoyaltyInput:
        if self.method == "comparable" and not any(c.adopted for c in self.comparables):
            raise ValueError("comparable 방법에는 채택한 거래사례가 1건 이상 필요합니다")
        if self.method == "industry_stats" and self.industry is None:
            raise ValueError("industry_stats 방법에는 industry(업종별 로열티율 통계)가 필요합니다")
        if self.method == "rule_of_thumb" and self.operating_margin is None:
            raise ValueError("rule_of_thumb 방법에는 operating_margin(영업이익률)이 필요합니다")
        return self


class AdjustmentFactorInput(StrictModel):
    """조정계수1. 15개 항목 −2~+2점, 조정계수 = 1 + 총점/30 (p.128~129, 표 31).

    평가기관이 자체 산정표를 쓰면 항목 수·제수를 바꾸거나 value로 직접 넣는다 (p.130).
    """

    value: float | None = Field(default=None, ge=0, le=2)
    scores: list[float] = Field(default_factory=list, description="항목별 점수 (−2~+2)")
    divisor: float = Field(default=ROYALTY_ADJ_DIVISOR, gt=0)
    expected_items: int | None = Field(default=ROYALTY_ADJ_ITEMS, description="None이면 검사 안 함")
    source: str | None = None

    @model_validator(mode="after")
    def _fields(self) -> AdjustmentFactorInput:
        if self.value is None and not self.scores:
            raise ValueError("조정계수는 value 또는 scores가 필요합니다")
        if self.value is not None and self.scores:
            raise ValueError("조정계수는 value와 scores 중 하나만 넣습니다")
        if any(not -2 <= x <= 2 for x in self.scores):
            raise ValueError("조정계수 항목 점수는 −2~+2 입니다")
        if self.scores and self.expected_items and len(self.scores) != self.expected_items:
            raise ValueError(f"조정계수 항목은 {self.expected_items}개여야 합니다")
        return self


class Adjustment2Input(StrictModel):
    """조정계수2 (로열티공제법 모델 Ⅱ, 표 35, pp.138~139).

    10개 항목 1~5점의 합(획득값, 10~50)으로 업종별 로열티율 Q1·중앙값·Q3 사이를 보간해
    합리적 로열티율을 구한다. 통계가 없거나 기관 산정표를 쓰면 rational_rate로 직접 넣는다.
    """

    scores: list[float] = Field(default_factory=list, description="항목별 평점 (1~5)")
    rational_rate: Ratio | None = Field(default=None, description="합리적 로열티율 직접 입력")
    expected_items: int | None = Field(default=10, description="None이면 검사 안 함")
    source: str | None = None
    rationale: str | None = Field(default=None, description="Q1·Q3를 쓰지 않는 등 산정 근거")

    @model_validator(mode="after")
    def _fields(self) -> Adjustment2Input:
        if (self.rational_rate is None) == (not self.scores):
            raise ValueError("조정계수2는 scores 또는 rational_rate 중 하나만 넣습니다")
        if any(not 1 <= x <= 5 for x in self.scores):
            raise ValueError("조정계수2 항목 평점은 1~5 입니다")
        if self.scores and self.expected_items and len(self.scores) != self.expected_items:
            raise ValueError(f"조정계수2 항목은 {self.expected_items}개여야 합니다")
        return self


class IpValidityInput(StrictModel):
    """지식재산 유효성 (표 39, p.142). 8개 항목 5점 척도 합계 ÷ 40, 또는 value 직접 입력."""

    scores: list[float] = Field(
        default_factory=list, description="항목별 점수 (0~5, 0.5 단위 가능)"
    )
    value: Ratio | None = None
    expected_items: int | None = Field(default=8, description="None이면 검사 안 함")
    source: str | None = None

    @model_validator(mode="after")
    def _fields(self) -> IpValidityInput:
        if (self.value is None) == (not self.scores):
            raise ValueError("지식재산 유효성은 scores 또는 value 중 하나만 넣습니다")
        if any(not 0 <= x <= 5 for x in self.scores):
            raise ValueError("지식재산 유효성 항목 점수는 0~5 입니다")
        if self.scores and self.expected_items and len(self.scores) != self.expected_items:
            raise ValueError(f"지식재산 유효성 항목은 {self.expected_items}개여야 합니다")
        return self


class RoyaltyInput(StrictModel):
    """로열티공제법.

    모델 Ⅰ (p.122): Σ 매출액 × 기준로열티율 × 기술의 비중 × 조정계수1 × 개척률 × (1 − 세율)
    ÷ (1+r)^t
    모델 Ⅱ (p.135, IP 담보 특화): Σ 매출액 × 합리적 로열티율 × 지식재산 보호비중 × (1 − 세율)
    ÷ (1+r)^t × 지식재산 유효성. 합리적 로열티율 = 기준로열티율을 조정계수2로 보간.
    매출·수명·세율·할인율은 같은 평가 입력의 값을 함께 쓴다.
    """

    model: Literal["model_1", "model_2"] = Field(
        default="model_1", description="모델 Ⅰ(기술 기준) / 모델 Ⅱ(IP 기준, 담보용)"
    )
    base_rate: BaseRoyaltyInput
    tech_share: Ratio | None = Field(
        default=None,
        description="기술의 비중(모델 Ⅰ) 또는 지식재산 보호비중(모델 Ⅱ). "
        "비우면 contribution.tech_share를 쓴다",
    )
    tech_share_source: str | None = None
    adjustment: AdjustmentFactorInput | None = Field(default=None, description="조정계수1 (모델 Ⅰ)")
    adjustment2: Adjustment2Input | None = Field(default=None, description="조정계수2 (모델 Ⅱ)")
    ip_validity: IpValidityInput | None = Field(
        default=None, description="지식재산 유효성 (모델 Ⅱ, 담보용. 목적에 따라 생략 가능)"
    )
    pioneering_rate: Ratio = Field(default=1.0, description="개척률 (원칙 100%, 특수 상황 50~100%)")
    pioneering_reason: str | None = None
    rate_multipliers: list[float] = Field(
        default_factory=lambda: [0.8, 0.9, 1.0, 1.1, 1.2], description="민감도: 최종 로열티율 배수"
    )

    @model_validator(mode="after")
    def _model_fields(self) -> RoyaltyInput:
        if any(m <= 0 for m in self.rate_multipliers):
            raise ValueError("rate_multipliers: 배수는 0보다 커야 합니다")
        if self.model == "model_1":
            if self.adjustment is None:
                raise ValueError("로열티공제법 모델 Ⅰ에는 adjustment(조정계수1)가 필요합니다")
            if self.adjustment2 is not None or self.ip_validity is not None:
                raise ValueError("조정계수2·지식재산 유효성은 모델 Ⅱ 입력입니다 (model: model_2)")
            return self
        if self.adjustment2 is None:
            raise ValueError("로열티공제법 모델 Ⅱ에는 adjustment2(조정계수2)가 필요합니다")
        if self.adjustment is not None:
            raise ValueError("모델 Ⅱ는 조정계수1 대신 조정계수2를 씁니다 (adjustment를 빼세요)")
        if self.pioneering_rate != 1.0:
            raise ValueError("개척률은 모델 Ⅰ 항목입니다")
        if self.adjustment2.scores and self.base_rate.industry is None:
            raise ValueError(
                "조정계수2 점수로 보간하려면 base_rate.industry(업종별 Q1·중앙값·Q3)가 필요합니다. "
                "통계가 없으면 adjustment2.rational_rate를 직접 넣으세요"
            )
        return self


class DevelopmentStage(StrictModel):
    """신약 개발단계 하나: 기간과 다음 단계로 넘어갈 성공확률 (pp.168~173)."""

    name: str = Field(description="예: 임상1상, 임상2상, 임상3상, NDA")
    years: int = Field(ge=1, le=10, description="이 단계에 걸리는 기간(년)")
    success_rate: Ratio = Field(description="이 단계를 통과할 확률 (단계별 성공확률)")
    source: str | None = None


class CashItem(StrictModel):
    period: int = Field(ge=1, description="몇 번째 기간(1 = 첫해)")
    amount: float = Field(ge=0)
    label: str | None = None


class RnpvInput(StrictModel):
    """rNPV (위험조정 순현재가치, 2021 실무가이드 Ⅴ장 pp.149~190).

    - general (일반 rNPV, p.154): Σ 현금흐름 × 기술기여도 × 신약 승인확률ₜ ÷ (1+r)ᵗ.
      현금흐름·기술기여도는 같은 평가 입력의 기술요소법 값을 쓴다.
    - royalty (로열티 기반 rNPV, p.156): Σ (Front 수입 + 경상로열티 − 기술개발비용 − 법인세)
      × 신약 승인확률ₜ ÷ (1+r)ᵗ.
    신약 승인확률: 현재 단계 동안 100%, 이후 단계마다 앞 단계 성공확률을 곱한다. 출시 후는
    모든 단계 성공확률의 곱 (pp.172~173).
    """

    variant: Literal["general", "royalty"]
    stages: list[DevelopmentStage] = Field(
        min_length=1, description="현재 단계부터 품목허가(NDA)까지, 순서대로"
    )
    royalty_rate: Ratio | None = Field(
        default=None,
        description="royalty: 경상로열티율. 비우면 같은 입력의 로열티공제법 최종 로열티율",
    )
    front_payments: list[CashItem] = Field(
        default_factory=list, description="royalty: 계약금·단계별 기술료 (Front 수입)"
    )
    development_costs: list[CashItem] = Field(
        default_factory=list, description="royalty: 기술개발비용 (평가 주체가 부담하는 몫)"
    )
    probability_source: str | None = Field(default=None, description="단계별 성공확률 출처")

    @model_validator(mode="after")
    def _variant_fields(self) -> RnpvInput:
        if self.variant == "general" and (self.front_payments or self.development_costs):
            raise ValueError("Front 수입·개발비용은 로열티 기반 rNPV(variant: royalty) 입력입니다")
        return self


class CostItem(StrictModel):
    name: str = Field(min_length=1, description="비용 항목 (인건비·재료비·외주비·장비 등)")
    amount: float = Field(ge=0, description="투입(또는 재투입·대체) 비용")
    target_share: Ratio = Field(
        default=1.0, description="R&D 과제 일부만 대상기술일 때 대상기술 비중 (표 5)"
    )
    restatement: float = Field(
        default=1.0, gt=0, le=10, description="평가시점 금액으로 환산하는 배수 (물가지수 등)"
    )
    year: int | None = Field(default=None, description="투입 연도 (역사적 원가)")
    source: str | None = None


class CostAdjustment(StrictModel):
    """기회비용·진부화 한 항목. 금액, 원가 대비 비율, (경제적 진부화) 경과/내용연수 중 하나."""

    amount: float | None = Field(default=None, ge=0)
    rate: float | None = Field(default=None, ge=0, le=1, description="원가 대비 비율")
    years: float | None = Field(
        default=None, gt=0, le=50, description="기회비용: rate를 연 수익률로 보고 복리 적용할 기간"
    )
    elapsed_years: float | None = Field(default=None, ge=0, description="경제적 진부화: 경과연수")
    useful_life_years: float | None = Field(
        default=None, gt=0, description="경제적 진부화: 내용연수"
    )
    rationale: str | None = None

    @model_validator(mode="after")
    def _one_way(self) -> CostAdjustment:
        ways = [
            self.amount is not None,
            self.rate is not None,
            self.elapsed_years is not None or self.useful_life_years is not None,
        ]
        if sum(ways) > 1:
            raise ValueError("금액·비율·경과/내용연수 중 하나만 넣으세요")
        if (self.elapsed_years is None) != (self.useful_life_years is None):
            raise ValueError("경과연수와 내용연수를 함께 넣으세요")
        if self.years is not None and self.rate is None:
            raise ValueError("기간(years)은 수익률(rate)과 함께 넣습니다")
        return self


class CostInput(StrictModel):
    """원가접근법 (2021 실무가이드 pp.33~35, 표 5, 「기술평가기준 운영지침」 제39조).

    기술의 가치 = 원가 + 기회비용 − 기능적 진부화 − 경제적 진부화
    """

    method: Literal["historical", "reproduction", "replacement"] = Field(
        description="역사적원가법 · 재생산원가법 · 대체원가법"
    )
    items: list[CostItem] = Field(min_length=1)
    opportunity_cost: CostAdjustment | None = None
    functional_obsolescence: CostAdjustment | None = Field(
        default=None, description="대체기술 등장에 따른 수요 감소"
    )
    economic_obsolescence: CostAdjustment | None = Field(
        default=None, description="내용연수 기간 동안의 진부화율로 환산"
    )
    obsolescence_order: Literal["parallel", "sequential"] = Field(
        default="parallel",
        description="parallel: 두 진부화를 모두 원가 기준으로 계산해 함께 뺀다. sequential: "
        "기능적 진부화를 먼저 빼고, 경제적 진부화(비율·경과연수)는 남은 금액에 적용한다",
    )
    rationale: str | None = Field(default=None, description="원가접근법을 쓰는 이유")

    @model_validator(mode="after")
    def _adjustments(self) -> CostInput:
        for key in ("functional_obsolescence", "opportunity_cost"):
            adj = getattr(self, key)
            if adj is not None and adj.elapsed_years is not None:
                raise ValueError(f"{key}: 경과/내용연수는 경제적 진부화에만 씁니다")
        for key in ("functional_obsolescence", "economic_obsolescence"):
            adj = getattr(self, key)
            if adj is not None and adj.years is not None:
                raise ValueError(f"{key}: 기간(years)은 기회비용에만 씁니다")
        return self


class MarketAdjustment(StrictModel):
    factor: str = Field(
        min_length=1, description="비교 요소 (예: 기술성, 권리성, 시장성, 거래조건)"
    )
    ratio: float = Field(gt=0, le=5, description="대상기술 ÷ 사례기술 (1.10 = 대상기술이 10% 우위)")
    rationale: str | None = Field(default=None, description="차이 분석 근거")


class MarketComparable(StrictModel):
    name: str = Field(min_length=1, description="사례 이름 (예: ○○대 → △△사 특허 양도)")
    price: float = Field(gt=0, description="거래금액 (평가 금액 단위)")
    year: int | None = Field(default=None, ge=1950, le=2200, description="거래연도")
    time_factor: float = Field(
        default=1.0, gt=0, le=10, description="시점수정 배수 (거래시점 → 평가시점)"
    )
    time_basis: str | None = Field(default=None, description="시점수정 근거 (예: 물가지수)")
    adjustments: list[MarketAdjustment] = Field(default_factory=list)
    adopted: bool = True
    source: str | None = Field(default=None, description="거래정보 출처")
    note: str | None = Field(default=None, description="불채택 사유 등")


class MarketInput(StrictModel):
    """시장접근법: 거래사례비교법 (2021 실무가이드 pp.26~27, 「기술평가기준 운영지침」 제37조).

    사례별 조정가액 = 거래금액 × 시점수정 배수 × 조정 배수.
    조정 배수는 비교 요소별 조정 비율의 곱(multiply) 또는 1 + Σ(비율 − 1)(add)이다.
    채택 사례 조정가액의 중앙값(median) 또는 평균(mean)을 시장접근법 가치로 본다.
    """

    comparables: list[MarketComparable] = Field(min_length=1)
    adjustment: Literal["multiply", "add"] = Field(
        default="multiply",
        description="multiply: 조정 비율의 곱. add: 1 + Σ(조정 비율 − 1), 요소별 증감률을 더한다",
    )
    aggregation: Literal["median", "mean"] = Field(
        default="median", description="median: 중앙값, mean: 산술평균"
    )
    rationale: str | None = Field(
        default=None, description="시장접근법을 쓰는 이유와 거래사례 선정 기준"
    )

    @model_validator(mode="after")
    def _cases(self) -> MarketInput:
        if not any(c.adopted for c in self.comparables):
            raise ValueError("채택한 거래사례가 1건 이상 필요합니다")
        names = [c.name for c in self.comparables]
        if len(names) != len(set(names)):
            raise ValueError("거래사례 이름이 중복됩니다")
        return self


class MethodValue(StrictModel):
    method: str = Field(description="예: 원가법, 기관 자체 방법 (엔진 밖에서 구한 결과)")
    value: float
    weight: float = Field(default=0.0, ge=0)
    rationale: str | None = None


class ConclusionInput(StrictModel):
    """복수 평가방법의 결론 (「기술평가기준 운영지침」 제48조 복수 방법 권고).

    기계적인 평균은 권하지 않으므로 방식과 사유를 반드시 남긴다.
    - weighted: 가중평균 (weights에 방법별 가중치)
    - selected: 한 방법의 결과를 채택
    - manual: 범위 안에서 평가자가 직접 정한 값
    """

    method: Literal["weighted", "selected", "manual"]
    weights: dict[str, float] = Field(
        default_factory=dict,
        description="weighted: 방법 이름 → 가중치 (기술요소법, 로열티공제법, 외부 방법)",
    )
    selected: str | None = None
    value: float | None = None
    external: list[MethodValue] = Field(default_factory=list, description="엔진 밖 방법의 결과")
    rationale: str = Field(min_length=1, description="결론 방식과 근거")

    @model_validator(mode="after")
    def _fields(self) -> ConclusionInput:
        if self.method == "selected" and not self.selected:
            raise ValueError("selected 방식에는 selected(채택 방법)가 필요합니다")
        if self.method == "manual" and self.value is None:
            raise ValueError("manual 방식에는 value가 필요합니다")
        negative = sorted(k for k, w in self.weights.items() if w < 0)
        if negative:
            raise ValueError(f"가중치는 0 이상이어야 합니다: {negative}")
        both = sorted(e.method for e in self.external if e.weight > 0 and e.method in self.weights)
        if both:
            raise ValueError(f"외부 방법 가중치를 두 곳에 넣었습니다 (weights와 external): {both}")
        ext_total = sum(e.weight for e in self.external)
        if self.method == "weighted" and sum(self.weights.values()) + ext_total <= 0:
            raise ValueError("weighted 방식에는 양의 가중치가 필요합니다")
        return self


# ---------------------------------------------------------------------------
# 현물출자 (상법 제299조의2·제422조, 기술이전법 제23조①, 벤처기업법 제6조②)
# ---------------------------------------------------------------------------


class InKindInput(StrictModel):
    """현물출자 평가 정보. 출자 가액이 평가액을 넘지 않는지 보수적으로 점검한다."""

    contribution_amount: float = Field(gt=0, description="출자 가액 (평가 통화 단위)")
    route: Literal["establishment", "new_shares"] = Field(
        default="new_shares", description="설립 시 현물출자(상법 제299조의2) / 신주발행(제422조)"
    )
    contributor: str | None = Field(default=None, description="출자자")
    company: str | None = Field(default=None, description="출자 대상 회사")
    holding_company: bool = Field(
        default=False,
        description="기술지주회사·자회사 출자 (기술이전법 제21조의3⑥, 제21조의4③ 준용)",
    )
    venture_company: bool = Field(
        default=False, description="벤처기업 출자 (벤처기업법 제6조② 감정 간주 대상)"
    )
    shares: float | None = Field(default=None, gt=0, description="발행 주식 수")
    margin_warning: float = Field(
        default=0.9, gt=0, le=1, description="출자 가액이 보수적 하한의 이 비율을 넘으면 경고"
    )


# ---------------------------------------------------------------------------
# 평가 입력 전체
# ---------------------------------------------------------------------------


class ValuationInput(StrictModel):
    meta: Meta
    economic_life: EconomicLifeInput
    revenue: RevenueInput
    operating: OperatingInput
    tax: TaxInput
    contribution: ContributionInput
    discount_rate: DiscountRateInput
    discounting: DiscountingInput = DiscountingInput()
    sensitivity: SensitivityInput | None = None
    scenarios: list[ScenarioInput] = Field(default_factory=list)
    royalty: RoyaltyInput | None = Field(default=None, description="로열티공제법 (기술이전 등)")
    conclusion: ConclusionInput | None = Field(default=None, description="복수 방법 결론")
    in_kind: InKindInput | None = Field(default=None, description="현물출자 정보")
    rnpv: RnpvInput | None = Field(default=None, description="rNPV (제약·바이오)")
    cost: CostInput | None = Field(default=None, description="원가접근법 (보조·교차 검증)")
    market: MarketInput | None = Field(default=None, description="시장접근법 (거래사례비교법)")

    @model_validator(mode="after")
    def _methodology(self) -> ValuationInput:
        share = self.contribution.tech_share
        if self.meta.methodology == Methodology.KR_GUIDE_2021 and share is None:
            raise ValueError("2021판 산식에는 contribution.tech_share(기술의 비중)가 필요합니다")
        if self.meta.methodology == Methodology.KR_GUIDE_2014 and share is not None:
            raise ValueError("2014판 산식에는 기술의 비중이 없습니다. tech_share를 빼세요")
        if (
            self.rnpv is not None
            and self.rnpv.variant == "royalty"
            and self.rnpv.royalty_rate is None
            and self.royalty is None
        ):
            raise ValueError(
                "로열티 기반 rNPV에는 rnpv.royalty_rate 또는 royalty 입력이 필요합니다"
            )
        names = [s.name for s in self.scenarios]
        if len(names) != len(set(names)):
            raise ValueError("시나리오 이름이 중복됩니다")
        return self


# ---------------------------------------------------------------------------
# 결과
# ---------------------------------------------------------------------------


class TraceStep(StrictModel):
    key: str
    label: str
    value: float
    unit: str
    formula: str | None = None
    inputs: tuple[str, ...] = ()
    note: str | None = None
    source: str | None = None


class AssumptionNote(StrictModel):
    id: str
    description: str
    status: VerificationStatus


class ReferenceUsage(StrictModel):
    id: str
    title: str
    version: str
    status: VerificationStatus
    source: str


class Period(StrictModel):
    index: int
    year: int
    start: float
    length: float
    timing: float
    offset: float = Field(default=0.0, description="평가기준일 → 추정 시작까지 기간(년)")

    @property
    def end_timing(self) -> float:
        """기간 말 할인 시점 (투자액 회수 등 기간 끝에 생기는 금액)."""
        return self.offset + self.start + self.length


class YearRow(StrictModel):
    period: Period
    revenue: float
    cogs: float
    sga: float
    ebit: float
    tax: float
    nopat: float
    depreciation: float
    capex: float
    nwc: float
    delta_nwc: float
    fcf_annual: float
    investment_recovery: float = 0.0
    fcf_period: float
    tech_fcf: float
    discount_factor: float
    business_pv: float
    tech_pv: float


class LifeResult(StrictModel):
    years: float = Field(description="기술의 경제적 수명 (사업화 준비기간 제외)")
    computed_years: float
    lead_years: int = 0
    evaluator_override: bool
    method: str
    rounding: str
    periods: list[Period]


class DiscountRateResult(StrictModel):
    rate: float
    method: str
    capm_cost_of_equity: float | None = None
    cost_of_equity: float | None = None
    pre_tax_cost_of_debt: float | None = None
    after_tax_cost_of_debt: float | None = None
    debt_spread: float | None = None
    wacc: float | None = None


class ContributionResult(StrictModel):
    value: float
    industry_factor: float
    tech_share: float | None
    tech_strength: float
    methodology: Methodology


class OneWayPoint(StrictModel):
    shift: float
    parameter_value: float | None = Field(
        description="적용한 값 (경제적 수명이 법적 상한에 걸리면 줄어든 수명)"
    )
    tech_value: float | None


class OneWaySensitivity(StrictModel):
    parameter: str
    label: str
    shift_kind: Literal["delta", "multiplier"]
    points: list[OneWayPoint]


class TwoWaySensitivity(StrictModel):
    row_parameter: str
    column_parameter: str
    row_shifts: list[float]
    column_shifts: list[float]
    values: list[list[float | None]]


class SensitivityResult(StrictModel):
    one_way: list[OneWaySensitivity]
    two_way: TwoWaySensitivity | None


class ScenarioResult(StrictModel):
    name: str
    description: str | None
    tech_value: float
    economic_life: float
    discount_rate: float
    contribution: float


class RoyaltyYear(StrictModel):
    period: Period
    revenue: float
    royalty: float
    tax: float
    after_tax: float
    discount_factor: float
    pv: float


class RoyaltyResult(StrictModel):
    value: float
    model: str = "model_1"
    base_rate: float
    base_method: str
    tech_share: float
    adjustment_factor: float
    pioneering_rate: float
    final_rate: float
    rational_rate: float | None = Field(default=None, description="모델 Ⅱ 합리적 로열티율")
    adjustment2_score: float | None = Field(default=None, description="모델 Ⅱ 조정계수2 획득값")
    ip_validity: float | None = Field(default=None, description="모델 Ⅱ 지식재산 유효성")
    pv_total: float | None = Field(default=None, description="모델 Ⅱ 유효성 반영 전 현재가치 합계")
    table: list[RoyaltyYear]
    sensitivity: list[OneWaySensitivity] = Field(default_factory=list)


class RnpvYear(StrictModel):
    period: Period
    stage: str = Field(description="이 기간의 개발단계 (또는 출시)")
    approval_probability: float
    revenue: float = 0.0
    running_royalty: float = 0.0
    front: float = 0.0
    development_cost: float = 0.0
    tax: float = 0.0
    cash_flow: float = Field(description="general: 기술 현금흐름 / royalty: 세후 현금흐름")
    discount_factor: float
    pv: float
    risk_adjusted_pv: float


class RnpvResult(StrictModel):
    variant: str
    value: float
    unadjusted_value: float = Field(description="승인확률 적용 전 현재가치 합계")
    cumulative_probability: float = Field(description="출시까지 누적 성공확률")
    royalty_rate: float | None = None
    table: list[RnpvYear]


class MethodOutcome(StrictModel):
    method: str
    value: float
    weight: float | None = None


class CostItemResult(StrictModel):
    name: str
    amount: float
    target_share: float
    restatement: float
    cost: float


class CostResult(StrictModel):
    method: str
    items: list[CostItemResult]
    cost_base: float
    opportunity_cost: float
    functional_obsolescence: float
    economic_obsolescence: float
    obsolescence_order: str = Field(default="parallel", description="진부화 차감 순서")
    value: float
    limitation: str


class MarketComparableResult(StrictModel):
    name: str
    year: int | None
    price: float
    time_factor: float
    adjustment: float = Field(description="비교 요소별 조정 비율의 곱")
    adjusted: float = Field(description="조정가액")
    adopted: bool
    source: str | None = None


class MarketResult(StrictModel):
    aggregation: str
    adjustment: str = Field(default="multiply", description="조정 배수 계산 방식 (multiply·add)")
    comparables: list[MarketComparableResult]
    adopted_count: int
    low: float = Field(description="채택 사례 조정가액 최솟값")
    high: float = Field(description="채택 사례 조정가액 최댓값")
    value: float
    limitation: str


class PeerAverage(StrictModel):
    key: str
    label: str
    value: float
    years: list[int]
    companies: int
    applied: bool


class PeerResult(StrictModel):
    weighting: str
    companies: list[str]
    averages: list[PeerAverage]


class ConclusionResult(StrictModel):
    method: str
    value: float
    low: float
    high: float
    outcomes: list[MethodOutcome]
    rationale: str


class InKindCheck(StrictModel):
    code: str
    severity: Literal["error", "warning", "info"]
    message: str


class InKindResult(StrictModel):
    contribution_amount: float
    concluded_value: float
    conservative_value: float = Field(
        description="보수적 하한: 방법별·민감도·시나리오 결과 중 최솟값"
    )
    conservative_basis: str
    coverage: float = Field(description="평가액 ÷ 출자 가액")
    conservative_coverage: float = Field(description="보수적 하한 ÷ 출자 가액")
    price_per_share: float | None = None
    checks: list[InKindCheck]

    @property
    def errors(self) -> list[InKindCheck]:
        return [c for c in self.checks if c.severity == "error"]


class ValuationResult(StrictModel):
    engine_version: str
    meta: Meta
    tech_value: float
    business_value: float
    economic_life: LifeResult
    discount_rate: DiscountRateResult
    contribution: ContributionResult
    tax_method: str
    table: list[YearRow]
    trace: list[TraceStep]
    assumptions: list[AssumptionNote]
    references: list[ReferenceUsage]
    warnings: list[str]
    sensitivity: SensitivityResult | None = None
    scenarios: list[ScenarioResult] = Field(default_factory=list)
    royalty: RoyaltyResult | None = None
    conclusion: ConclusionResult | None = None
    in_kind: InKindResult | None = None
    rnpv: RnpvResult | None = None
    cost: CostResult | None = None
    market: MarketResult | None = None
    peers: PeerResult | None = None

    @property
    def concluded_value(self) -> float:
        """최종 평가액: 복수 방법 결론이 있으면 그 값, 없으면 기술요소법 기술가치."""
        return self.conclusion.value if self.conclusion else self.tech_value
