"""과거 발행 보고서와 산정 결과 대조 (Phase I1, 파일럿 제안서 §4 "산정 결과 일치").

파일럿은 이미 발행한 과거 건을 다시 평가해 보는 것으로 시작한다. 평가자가 과거 보고서의 핵심
수치를 적으면 최신 산정 결과와 항목별로 비교하고, 차이가 난 항목에 따라 대조할 입력을 안내한다.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from tve_engine.models import ValuationResult

from .reports.models import strip_control

Kind = Literal["money", "rate", "years"]


class Item(BaseModel):
    key: str
    label: str
    kind: Kind
    hint: str


ITEMS: list[Item] = [
    Item(key="tech_value", label="기술가치 (기술요소법)", kind="money", hint=""),
    Item(
        key="concluded_value",
        label="최종 평가액",
        kind="money",
        hint="복수 방법 결론의 방법별 가중치·범위",
    ),
    Item(
        key="business_value",
        label="사업가치",
        kind="money",
        hint="매출 추정·원가율·판관비율·운전자본·자본적 지출·법인세 기준표",
    ),
    Item(
        key="discount_rate",
        label="할인율",
        kind="rate",
        hint="무위험수익률·시장위험 프리미엄·베타·부채 스프레드·자본구조",
    ),
    Item(
        key="economic_life",
        label="경제적 수명",
        kind="years",
        hint="수명 산정 방법·영향요인 점수·사업화 준비기간",
    ),
    Item(
        key="contribution",
        label="기술기여도",
        kind="rate",
        hint="산업기술요소·개별기술강도 점수",
    ),
    Item(
        key="royalty_rate",
        label="로열티율",
        kind="rate",
        hint="기본 로열티율 출처·기술비중·조정계수·선도기술 할증",
    ),
]
ITEM_BY_KEY = {i.key: i for i in ITEMS}
CASH_FLOW_HINT = "할인율·수명·기여도가 같다면 매출 추정·원가율·운전자본·법인세 기준표를 대조하세요"

# 허용 오차: 금액은 0.1% 또는 보고서 표시 반올림(0.05 단위), 비율은 0.05%p, 수명은 0.05년
MONEY_REL = 0.001
MONEY_ABS = 0.05
RATE_ABS = 0.0005
YEARS_ABS = 0.05
MAX_NOTE = 500


def _actual(key: str, r: ValuationResult) -> float | None:
    getters: dict[str, Callable[[ValuationResult], float | None]] = {
        "tech_value": lambda x: x.tech_value,
        "concluded_value": lambda x: x.concluded_value,
        "business_value": lambda x: x.business_value,
        "discount_rate": lambda x: x.discount_rate.rate,
        "economic_life": lambda x: x.economic_life.years,
        "contribution": lambda x: x.contribution.value,
        "royalty_rate": lambda x: x.royalty.final_rate if x.royalty else None,
    }
    return getters[key](r)


class Benchmark(BaseModel):
    """과거 보고서 수치. 비율은 소수(0.125 = 12.5%)로 저장한다."""

    report_no: str = ""
    issued_on: date | None = None
    note: str = ""
    values: dict[str, float] = Field(default_factory=dict)
    by: str | None = None
    at: datetime | None = None

    @field_validator("report_no", "note")
    @classmethod
    def _text(cls, v: str) -> str:
        v = strip_control(v).strip()
        if len(v) > MAX_NOTE:
            raise ValueError(f"보고서 번호·메모는 {MAX_NOTE}자까지 적을 수 있습니다")
        return v

    @field_validator("values")
    @classmethod
    def _values(cls, v: dict[str, float]) -> dict[str, float]:
        unknown = sorted(set(v) - set(ITEM_BY_KEY))
        if unknown:
            raise ValueError(f"모르는 대조 항목: {', '.join(unknown)}")
        for key, value in v.items():
            item = ITEM_BY_KEY[key]
            if value != value or value in (float("inf"), float("-inf")):  # NaN·무한대
                raise ValueError(f"{item.label}: 숫자를 적으세요")
            if item.kind == "rate" and not 0 <= value <= 1:
                raise ValueError(f"{item.label}은 0~100% 사이로 적으세요")
            if item.kind == "years" and not 0 < value <= 100:
                raise ValueError(f"{item.label}은 0보다 크고 100년 이하로 적으세요")
        return v


class Row(BaseModel):
    key: str
    label: str
    kind: Kind
    expected: float
    actual: float | None
    diff: float | None = None
    diff_pct: float | None = Field(default=None, description="상대 차이 (금액·수명), 비율은 %p")
    match: bool = False
    hint: str = ""


class Comparison(BaseModel):
    rows: list[Row] = Field(default_factory=list)

    @property
    def compared(self) -> list[Row]:
        return [r for r in self.rows if r.actual is not None]

    @property
    def status(self) -> Literal["match", "differ", "none"]:
        rows = self.compared
        if not rows:
            return "none"
        return "match" if all(r.match for r in rows) else "differ"

    @property
    def max_diff_pct(self) -> float | None:
        """금액 항목 중 가장 큰 상대 차이 (없으면 None)."""
        money = [
            abs(r.diff_pct) for r in self.compared if r.kind == "money" and r.diff_pct is not None
        ]
        return max(money) if money else None

    @property
    def hints(self) -> list[str]:
        """차이 난 항목별 대조할 입력. 금액만 다르면 현금흐름 입력을 안내한다."""
        bad = [r for r in self.compared if not r.match]
        out = [f"{r.label}: {r.hint}" for r in bad if r.kind != "money" and r.hint]
        if bad and not out:
            out.append(CASH_FLOW_HINT)
        out += [f"{r.label}: {r.hint}" for r in bad if r.kind == "money" and r.hint]
        return out


def _within(item: Item, expected: float, actual: float) -> bool:
    diff = abs(actual - expected)
    if item.kind == "money":
        return diff <= max(MONEY_REL * abs(expected), MONEY_ABS) + 1e-9
    if item.kind == "rate":
        return diff <= RATE_ABS + 1e-12
    return diff <= YEARS_ABS + 1e-9


def compare(benchmark: Benchmark | None, result: ValuationResult | None) -> Comparison:
    if benchmark is None:
        return Comparison()
    rows = []
    for item in ITEMS:
        if item.key not in benchmark.values:
            continue
        expected = benchmark.values[item.key]
        actual = _actual(item.key, result) if result is not None else None
        row = Row(
            key=item.key,
            label=item.label,
            kind=item.kind,
            expected=expected,
            actual=actual,
            hint=item.hint,
        )
        if actual is not None:
            row.diff = actual - expected
            if item.kind == "rate":
                row.diff_pct = (actual - expected) * 100  # %p
            elif expected:
                row.diff_pct = (actual - expected) / abs(expected) * 100
            row.match = _within(item, expected, actual)
        rows.append(row)
    return Comparison(rows=rows)


def parse_form(fields: dict[str, str]) -> dict[str, float]:
    """화면 입력(비율은 %)을 저장 값으로. 빈 칸은 빼고, 숫자가 아니면 항목 이름으로 알린다."""
    out: dict[str, float] = {}
    for item in ITEMS:
        raw = (fields.get(item.key) or "").strip().replace(",", "")
        if not raw:
            continue
        try:
            value = float(raw.removesuffix("%"))
        except ValueError:
            raise ValueError(f"{item.label}: 숫자를 적으세요 ({raw})") from None
        out[item.key] = value / 100 if item.kind == "rate" else value
    return out


def form_value(item: Item, value: float | None) -> str:
    """저장 값을 화면 입력 칸 값으로 (비율은 %)."""
    if value is None:
        return ""
    shown = value * 100 if item.kind == "rate" else value
    return f"{shown:.6g}"
