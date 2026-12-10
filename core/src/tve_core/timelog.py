"""작업 시간 기록 (Phase H2).

파일럿 성공 기준 "건당 평가자 작업 시간"을 재기 위해 참여자가 프로젝트에 작업 시간을 적는다.
평가자는 같은 건을 기존 방식으로 했다면 걸렸을 시간(기관 경험치)을 함께 적는다.
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field, field_validator

from .reports.models import strip_control

KINDS: dict[str, str] = {
    "documents": "자료 검토",
    "inputs": "입력",
    "valuation": "산정",
    "report": "보고서 작성",
    "review": "검토",
    "approval": "승인",
    "other": "기타",
}
MAX_ENTRIES = 500
MAX_MINUTES = 24 * 60  # 한 기록 (하루치)
MAX_BASELINE_HOURS = 2000
MAX_NOTE = 300


class TimeEntry(BaseModel):
    id: str
    day: date
    minutes: int = Field(ge=1, le=MAX_MINUTES)
    kind: str
    note: str = ""
    by: str
    logged_at: datetime

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in KINDS:
            raise ValueError(f"작업 종류를 고르세요: {', '.join(KINDS.values())}")
        return v

    @field_validator("note")
    @classmethod
    def _note(cls, v: str) -> str:
        v = strip_control(v).strip()
        if len(v) > MAX_NOTE:
            raise ValueError(f"메모는 {MAX_NOTE}자까지 적을 수 있습니다")
        return v

    @property
    def kind_label(self) -> str:
        return KINDS[self.kind]


class TimeLog(BaseModel):
    entries: list[TimeEntry] = Field(default_factory=list)
    baseline_minutes: int | None = Field(
        default=None, ge=1, description="기존 방식이었다면 걸렸을 시간 (평가자 추정)"
    )
    baseline_by: str | None = None
    baseline_at: datetime | None = None

    @property
    def total_minutes(self) -> int:
        return sum(e.minutes for e in self.entries)

    def by_person(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in self.entries:
            out[e.by] = out.get(e.by, 0) + e.minutes
        return dict(sorted(out.items()))

    def by_kind(self) -> dict[str, int]:
        out = {k: 0 for k in KINDS}
        for e in self.entries:
            out[e.kind] += e.minutes
        return {k: v for k, v in out.items() if v}

    @property
    def saving(self) -> float | None:
        """기존 방식 대비 절감률 (1 − 기록 합계 ÷ 기존 방식). 둘 중 하나가 없으면 None."""
        if not self.baseline_minutes or not self.entries:
            return None
        return 1 - self.total_minutes / self.baseline_minutes


def parse_minutes(hours: str, minutes: str) -> int:
    """화면 입력(시간, 분)을 분으로. 빈 칸은 0."""
    try:
        h = float(hours or 0)
        m = int(minutes or 0)
    except ValueError as e:
        raise ValueError("시간과 분은 숫자로 적으세요") from e
    if h < 0 or m < 0:
        raise ValueError("시간과 분은 0 이상이어야 합니다")
    total = round(h * 60) + m
    if not 1 <= total <= MAX_MINUTES:
        raise ValueError("작업 시간은 1분에서 24시간 사이로 적으세요")
    return total


def format_minutes(minutes: int | None) -> str:
    if minutes is None:
        return "-"
    h, m = divmod(int(minutes), 60)
    if not h:
        return f"{m}분"
    return f"{h}시간 {m}분" if m else f"{h}시간"
