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
class Section:
    """읽는 자리: 지금 적용되는 기간 제목과 금액 단위. 시트·표마다, 글줄은 문서 전체에 하나."""

    unit: CurrencyUnit | None = None
    unit_blocked: bool = False  # 다루지 않는 단위(십억원, 달러 등)가 적혀 있다
    header: Header = field(default_factory=Header)
    fresh: bool = False  # 제목을 읽은 뒤 아직 금액 행이 없다 (두 줄 제목인지 가린다)
    adjacent: bool = False  # 제목을 읽은 뒤 숫자가 적힌 행이 하나도 없다
    inherited: bool = False  # 앞 표에서 이어받은 제목
    prefix: str | None = None  # 제목 없는 열 이름 앞에 붙여 다른 표의 열과 섞이지 않게 한다
    count: int = 0  # 제목 없는 글줄 표의 열 수
    lost: tuple[tuple[int, Period], ...] = ()  # 모르는 줄을 만나 버린 앞 제목의 기간
    dates: tuple[Period, ...] = ()  # 제목 위에 따로 적힌 기수와 날짜
    titled: bool = False  # 재무제표 이름을 읽은 뒤 아직 기간 제목이 없다
    title: Marks = _NONE  # 재무제표 이름에 적힌 표시
    caption: Marks = _NONE  # 그 앞의 소제목에 적힌 표시
    sheet_marks: Marks = _NONE  # 시트나 파일 이름에 적힌 표시
    foreign: str = ""  # 제목 행 첫 칸에 적힌 '경쟁사'
    pending: str = ""  # 새 표의 이름이나 연도 없는 열 제목. 제목 없이 숫자가 오면 기간을 버린다
    pending_columns: int = 0  # pending이 열 제목이면 열의 수
    unit_used: bool = False  # 지금 단위를 앞의 다른 표가 이미 썼다
    unit_stale: bool = False  # 그 뒤에 새 표의 이름이 나왔다
    not_money: str = ""  # '%'처럼 금액이 아닌 단위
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


@dataclass(frozen=True)
class Dropped:
    """기간을 정하지 못해 버린 행."""

    account: str
    period: Period | None
    text: str
    reason: str
    numbers: frozenset[float] = frozenset()  # 행에 적힌 숫자
    quiet: bool = False  # 계정 전체의 값이 아닌 행. 그 계정을 다른 곳에서 읽었으면 알리지 않는다
