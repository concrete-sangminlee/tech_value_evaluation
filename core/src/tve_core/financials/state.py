"""재무제표를 읽는 중의 상태와 읽은 결과 한 건."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from tve_engine.models import CurrencyUnit

from ..documents.models import Block
from .captions import Marks, without_plan
from .columns import Header
from .periods import Period

Columns = Sequence[tuple[int, Period]]
_NONE = Marks()
LIST, INFO, HEAD = "list", "info", "head"


@dataclass(frozen=True)
class Level:
    """번호가 적힌 단락 하나. 제목에 적힌 표시는 그 단락이 끝날 때까지 남는다."""

    shape: str  # 번호의 모양. 번호 없이 '당사'라고 적은 제목이면 빈 글
    order: int = 0
    marks: Marks = _NONE
    flow: str = ""
    own: bool = False  # '당사 재무현황': 바깥 단락의 '경쟁사', '추정'이 이 안에는 걸리지 않는다
    actual: bool = False  # '과거 실적': 바깥 단락의 '추정'이 이 안에는 걸리지 않는다
    text: str = ""  # 번호를 뗀 제목
    # 제목 바로 아래에 온 것: LIST(여럿을 견준 표), INFO(한 회사의 정보), HEAD(제목)
    table: str = ""


OVER_DOUBT = "앞에 적힌 제목 "  # 앞의 제목이 이 표에도 걸릴 수 있다는 경고의 첫머리


@dataclass
class Source:
    """값이 적힌 표 하나와 그 위아래의 글. 평가자가 원문과 견주어 볼 수 있게 값과 함께 돌려준다."""

    where: str = ""
    caption: tuple[str, ...] = ()  # 표 위의 줄
    heading: str = ""  # 기간 제목 줄
    unit: str = ""  # 적용한 단위 표시
    notes: list[str] = field(default_factory=list)
    doubts: list[str] = field(default_factory=list)  # 이 표의 값을 쓰면 알릴 경고
    starred: dict[str, set[int]] = field(default_factory=dict)  # 각주 표시 → 그 표시가 붙은 해
    explained: set[str] = field(default_factory=set)  # 설명을 찾은 각주 표시
    years: set[int] = field(default_factory=set)
    effects: dict[int, str] = field(default_factory=dict)  # 해 → 각주가 알려 준 표시(추정, 누적)
    basis: str = ""  # 각주가 알려 준 연결·별도
    chapter: str = ""  # 표가 놓인 장의 제목에 '추정'이나 '계획'이 적혀 있으면 그 제목
    actual: bool = False  # 그 장 안에서 표 위에 '과거 실적', '최근 결산'이라고 적혀 있다
    rates: str = ""  # 비율일 수 있는 표의 이름
    rival: str = ""  # 앞의 '경쟁사' 제목이 이 표에도 걸릴 수 있으면 그 제목


@dataclass
class Section:
    """읽는 자리: 지금 적용되는 기간 제목과 금액 단위. 시트·표마다, 글줄은 문서 전체에 하나."""

    unit: CurrencyUnit | None = None
    unit_blocked: bool = False  # 다루지 않는 단위(십억원, 달러 등)가 적혀 있다
    header: Header = field(default_factory=Header)
    fresh: bool = False  # 제목을 읽은 뒤 아직 금액 행이 없다 (두 줄 제목인지 가린다)
    accounted: bool = False  # 지금 제목 아래에서 회사 자신의 결산한 계정 행을 읽었다
    # 지금 제목 아래에서 숫자가 적힌 행을 처음 읽었을 때의 dates와 span. 새 표에는 걸리지 않는다
    passed: tuple[tuple[Period, ...], Period | None] | None = None
    states: tuple[str, ...] = ()  # 연도 줄 바로 위에 적힌 '실적 실적 추정'
    adjacent: bool = False  # 제목을 읽은 뒤 숫자가 적힌 행이 하나도 없다
    # 달이 적혔지만 표의 기간인지 모르는 줄의 경고와 그 해. 새 제목이 오면 지운다
    month_line: tuple[str, int | None] = ("", None)
    unsure: str = ""  # 값을 읽은 뒤에 나온, 뜻을 모르는 줄. 바로 아래의 표에 경고를 붙인다
    page: int | None = None  # 마지막으로 계정 행을 읽은 쪽
    inherited: bool = False  # 앞 표에서 이어받은 제목
    prefix: str | None = None  # 제목 없는 열 이름 앞에 붙여 다른 표의 열과 섞이지 않게 한다
    count: int = 0  # 제목 없는 글줄 표의 열 수
    lost: tuple[tuple[int, Period], ...] = ()  # 모르는 줄을 만나 버린 앞 제목의 기간
    dates: tuple[Period, ...] = ()  # 제목 위에 따로 적힌 기수와 날짜
    titled: bool = False  # 재무제표 이름을 읽은 뒤 아직 기간 제목이 없다
    title: Marks = _NONE  # 재무제표 이름에 적힌 표시
    lead: tuple[Marks, Marks] | None = None  # 기간 제목의 첫머리가 더한 표시: 더하기 전과 뒤
    caption: Marks = _NONE  # 그 앞의 소제목에 적힌 표시
    caption_text: str = ""  # 그 소제목
    caption_depth: int = 0  # 소제목이 놓인 단락의 깊이
    caption_used: bool = False  # 그 아래에서 숫자가 적힌 행을 읽었다
    caption_read: bool = False  # 그 가운데 열마다 분기나 추정을 적지 않은 표가 있었다
    caption_grouped: bool = False  # 소제목 바로 아래에 재무제표 이름이 왔다. 둘 이상의 제목이다
    caption_table: str = ""  # 소제목 바로 아래에 온 표의 종류. Level.table과 같다
    rival: str = ""  # 끝났는지 분명하지 않은 앞의 '경쟁사' 제목
    outside: str = ""  # 지금 읽는 표가 놓인 '추정', '계획'의 장
    hidden: str = ""  # '당사 손익', '[별첨]' 때문에 표시를 뺀 바로 앞의 '추정', '계획' 제목
    chapter: str = ""  # 소제목이 이어받은 '추정', '계획' 표시가 적힌 앞의 제목
    change_above: bool = False  # 연도 줄 위에 '증감'이 홀로 적혀 있었다. 두 열일 수 있다
    levels: tuple[Level, ...] = ()  # 지금 놓인 단락. 바깥 단락부터 적는다
    renamed: str = ""  # '재무상태'처럼 이름으로만 된 줄. 기간 제목이 오면 새 표의 이름이다
    sheet_marks: Marks = _NONE  # 시트나 파일 이름에 적힌 표시
    foreign: str = ""  # 제목 행 첫 칸에 적힌 '경쟁사'
    forgotten: str = ""  # 기간을 읽지 못한 제목 줄. 그 아래에서 계정 행을 만나면 알린다
    group: str = ""  # 계정 이름 앞의 칸에 적힌 묶음 이름: '제품A', '손익'
    pending: str = ""  # 새 표의 이름이나 연도 없는 열 제목. 제목 없이 숫자가 오면 기간을 버린다
    pending_columns: int = 0  # pending이 열 제목이면 열의 수
    unit_used: bool = False  # 지금 단위를 앞의 다른 표가 이미 썼다
    unit_stale: bool = False  # 그 뒤에 새 표의 이름이 나왔다
    not_money: str = ""  # '%'처럼 금액이 아닌 단위
    rates: str = ""  # '성장성 분석'처럼 비율일 수 있는 표의 이름
    flow: str = ""  # '자산부채의 변동'처럼 잔액이 아니라 변동액을 적은 표의 이름
    balances: bool = False  # 바로 앞의 이름이 '재무상태표'다. 바깥 단락이 현금흐름표여도 잔액이다
    name_dates: tuple[Period, ...] = ()  # 시트 이름에 적힌 해. 표에 해가 없을 때만 쓴다
    file_dates: tuple[Period, ...] = ()  # 파일 이름에 적힌 해. 문서에 해가 없을 때만 쓴다
    group_account: str = ""  # 앞 칸에 적힌 묶음 이름이 계정이면 그 이름: '매출액 | 내수', '| 합계'
    unit_text: str = ""  # 지금 단위를 적은 글
    span: Period | None = None  # 표 위에 적힌 '2025년 1월 1일부터 9월 30일까지'
    used: bool = False  # 지금의 표 이름 아래에서 계정 행을 이미 읽었다
    above: tuple[str, ...] = ()  # 앞 표가 끝난 뒤에 나온 줄
    doubts: tuple[str, ...] = ()  # 그 줄들이 아래 값에 남기는 의심
    source: int = -1  # 지금 읽는 표의 Source 번호
    where: str = ""  # 경고에 쓰는 시트·재무제표 이름
    sheet: bool = False  # 열 번호가 문서 끝까지 같은 뜻인 표 (엑셀 시트, CSV)
    csv: bool = False
    split_amounts: bool = False  # 금액의 쉼표에서 칸이 나뉜 CSV

    def leave_table(self) -> None:
        """새 표가 시작되었다. 인원이나 시장의 표였으면 거기에 적힌 날짜를 새 표에 쓰지 않는다."""
        self.fresh = self.adjacent = False
        if self.passed and not self.used:
            dates, span = self.passed
            self.dates = self.dates[len(dates) :]
            self.span = None if self.span == span else self.span
        self.passed = None

    @property
    def marks(self) -> Marks:
        return self.title.over(self.caption).over(self.outer_marks).over(self.sheet_marks)

    @property
    def outer_marks(self) -> Marks:
        """지금 놓인 단락의 제목들에 적힌 표시. 안쪽 단락의 것을 앞세운다."""
        marks = _NONE
        for level in reversed(self.standing):
            marks = marks.over(level.marks)
        return marks

    @property
    def standing(self) -> tuple[Level, ...]:
        """지금 놓인 단락들. 안쪽 제목이 '당사'나 '과거 실적'이면 바깥의 표시를 그만큼 뺀다."""
        out: list[Level] = []
        own = actual = False
        for level in reversed(self.levels):
            marks = without_plan(level.marks) if own or actual else level.marks
            out.append(replace(level, marks=replace(marks, foreign="") if own else marks))
            own, actual = own or level.own, actual or level.actual
        return tuple(reversed(out))

    @property
    def changes(self) -> str:
        """잔액이 아니라 변동액을 적은 표나 단락의 이름."""
        if self.balances:
            return self.flow
        return self.flow or next((x.flow for x in reversed(self.levels) if x.flow), "")


@dataclass(frozen=True)
class Row:
    """기간이 정해진 값 하나."""

    account: str
    period: Period
    value: float
    label: str
    block: Block
    unit: CurrencyUnit | None
    unit_blocked: bool
    where: str
    doubt: str = ""  # 기간이나 금액을 다르게 볼 여지
    paired: Header | None = None  # 한 기간의 숫자 둘 중 오른쪽을 읽은 표의 제목
    source: int = -1  # 값이 적힌 표의 Source 번호


@dataclass(frozen=True)
class Dropped:
    """기간을 정하지 못해 버린 행."""

    account: str
    period: Period | None
    text: str
    reason: str
    numbers: frozenset[float] = frozenset()  # 행에 적힌 숫자
    quiet: bool = False  # 계정 전체의 값이 아닌 행. 그 계정을 다른 곳에서 읽었으면 알리지 않는다
