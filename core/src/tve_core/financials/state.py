"""재무제표를 읽는 중의 상태와 읽은 결과 한 건."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from tve_engine.models import CurrencyUnit

from ..documents.models import Block
from .captions import Marks
from .columns import Header
from .periods import Period

Columns = Sequence[tuple[int, Period]]
_NONE = Marks()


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
    rates: str = ""  # 비율일 수 있는 표의 이름


@dataclass
class Section:
    """읽는 자리: 지금 적용되는 기간 제목과 금액 단위. 시트·표마다, 글줄은 문서 전체에 하나."""

    unit: CurrencyUnit | None = None
    unit_blocked: bool = False  # 다루지 않는 단위(십억원, 달러 등)가 적혀 있다
    header: Header = field(default_factory=Header)
    fresh: bool = False  # 제목을 읽은 뒤 아직 금액 행이 없다 (두 줄 제목인지 가린다)
    adjacent: bool = False  # 제목을 읽은 뒤 숫자가 적힌 행이 하나도 없다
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
    name_dates: tuple[Period, ...] = ()  # 시트 이름에 적힌 해. 표에 해가 없을 때만 쓴다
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

    @property
    def marks(self) -> Marks:
        return self.title.over(self.caption).over(self.sheet_marks)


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
