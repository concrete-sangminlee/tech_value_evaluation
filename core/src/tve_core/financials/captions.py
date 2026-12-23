"""표 위에 적힌 글 읽기: 재무제표 이름, 연결·별도와 추정 표시, 연도 없는 열 제목.

'추정 손익계산서', '[별도]', '경쟁사 현황'은 그 아래 금액이 누구의 어떤 값인지를 바꾼다. '국내 수출'
처럼 연도 없는 열 제목 아래의 숫자에는 앞 표의 연도를 붙이지 않는다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from ..evidence.verify import compact
from .accounts import ENUM_PREFIX, match_account
from .periods import Period, one_period
from .units import strip_unit

_TITLE_WORDS = (
    r"요약|약식|비교|계속|연결|별도|개별|중간|반기|분기|추정|예상|예측|계획|향후|감사(?:받은|전|후)?"
    r"|\d개년"
)
_STATEMENT_TITLE = re.compile(
    rf"(?:{_TITLE_WORDS})*(재무상태표|대차대조표|(?:포괄)?손익계산서|현금흐름표|자본변동표"
    rf"|제조원가명세서)(?:{_TITLE_WORDS})*"
)
_BASIS = re.compile(
    r"(?<![가-힣])(연결|별도|개별)(?=$|기준|재무|요약|손익|포괄|현금|자본|대차|실적|매출|경영|추정)"
)
_FORECAST = re.compile(r"추정|예상|예측|전망|향후|미래|계획|예산|목표")
_ACTUAL = re.compile(r"실적|대비|결산")
_PARTIAL = re.compile(r"중간|반기|분기")
FOREIGN = re.compile(
    r"경쟁(?:사|업체|기업)|동종업|동종기업|업종평균|업계|타사|유사기업|비교(?:기업|회사|대상)"
)
_OWN = re.compile(r"당사|자사|본사")
_SENTENCE = re.compile(r"[.。:]$|[가-힣](?:다|음|임|함|며|고)$")
_NAMED = re.compile(
    r"주식회사|유한회사|㈜|\(주\)|대표이사|회계법인|공인회계사|페이지|별첨|주석|참조"
)
# 새 표의 이름. 이 줄 아래에 제목 없이 숫자가 나오면 앞 표의 연도를 쓰지 않는다
_TABLE_NAME = re.compile(
    r"(?:구성|내역|현황|비교|실적|배부|배분|명세|지표|분석|분류|추이|요약|계획|전망|추정|예산|비율"
    r"|성장성|수익성|안정성|활동성|증가율|성장률|구성비|별|(?:요약|주요|경영|연간|추정)손익)(?:서|표|자료|내역|현황)?$"
)
_COMPARED = re.compile(
    r"계획|실적|예산|목표|추정|전망|차이|달성률|당사|자사|경쟁사|타사|(?:업종|업계)?평균|[A-Z가-하]사"
)
_COUNTED = re.compile(r"\d(?:차년도|차연도|개년|/?4?분기|단계)")
_RATES = re.compile(r"(?:율|률|비율|구성비|비중|성장성|수익성|안정성|활동성)(?:지표|분석|표)?$")
# 금액이 없는 계정이나 묶음의 이름은 이런 말로 끝난다: '유형 자산', '영업외 수익'
_ACCOUNT_END = re.compile(
    r"(?:자산|부채|자본|잉여금|수익|비용|원가|손익|이익|손실|소득|활동|현금흐름|관리비|매출|채권|채무"
    r"|금|비|료|세|상각|환입|처분|등|항목|증권|사채|차입|예금|기타|관련|부문|사항|주당)$"
)
# 홀로도 열 이름이 되는 말. 이런 말만 나란하면 계정 이름이 아니라 열 제목이다
_COLUMN_WORD = re.compile(
    r"자산|부채|자본|수익|비용|원가|매출|매출원가|제조원가|판관비|판매비와관리비|제품|상품|용역|합계|계"
    r"|국내|해외|내수|수출|금액"
)


@dataclass(frozen=True)
class Marks:
    """아래 금액에 붙는 표시. 빈 글이면 적혀 있지 않다."""

    basis: str = ""  # 연결, 별도, 개별
    forecast: bool = False
    partial: str = ""  # 중간, 반기, 분기
    foreign: str = ""  # 경쟁사, 업계

    def over(self, other: Marks) -> Marks:
        """이 표시에 없는 것을 other에서 채운다."""
        return Marks(
            self.basis or other.basis,
            self.forecast or other.forecast,
            self.partial or other.partial,
            self.foreign or other.foreign,
        )


@dataclass(frozen=True)
class Caption:
    """숫자 없이 글만 적힌 줄에서 알아낸 것."""

    marks: Marks = Marks()
    title: bool = False  # 새 표의 이름
    columns: int = 0  # 연도 없는 열 제목이면 열의 수
    rates: bool = False  # 비율이나 증가율의 표


def marks_of(text: str) -> Marks:
    """짧은 글에 적힌 연결·별도, 추정, 중간·반기 표시."""
    s = re.sub(r"[()\[\]<>]", "", compact(text))
    bases = set(_BASIS.findall(s))
    foreign = FOREIGN.search(s)
    partial = _PARTIAL.search(s)
    return Marks(
        basis=bases.pop() if len(bases) == 1 else "",
        forecast=bool(_FORECAST.search(s)) and not _ACTUAL.search(s),
        partial=partial[0] if partial else "",
        foreign=foreign[0] if foreign and not _OWN.search(s) else "",
    )


def statement_title(text: str) -> str | None:
    """재무제표 이름만 적힌 줄이면 그 이름."""
    bare = compact(strip_unit(text)).strip("<>-.[]")
    m = _STATEMENT_TITLE.fullmatch(re.sub(r"[()\[\]]", "", ENUM_PREFIX.sub("", bare)))
    return m[1] if m else None


def dated_title(text: str) -> tuple[str, Period | None] | None:
    """재무제표 이름과 함께 적힌 기간: '손익계산서 (2025년 1월 1일부터 12월 31일까지)'."""
    if (title := statement_title(text)) is not None:
        return title, None
    words = strip_unit(text).split()
    for n in range(1, len(words)) if len(words) <= 16 else ():
        for name, rest in ((words[:n], words[n:]), (words[n:], words[:n])):
            if (title := statement_title(" ".join(name))) is None:
                continue
            period = one_period(" ".join(rest))
            if period is not None and period.year is not None:
                return title, period
    return None


def read_caption(text: str) -> Caption:
    """숫자가 없는 줄이 새 표의 이름인지, 연도 없는 열 제목인지 가린다."""
    bare = strip_unit(text)
    words = bare.split()
    if not words or len(words) > 8 or _SENTENCE.search(bare) or _NAMED.search(bare):
        return Caption()
    if all(len(w) == 1 for w in words):
        words = ["".join(words)]  # '유 동 자 산'
    s = re.sub(r"[()\[\]<>%]", "", ENUM_PREFIX.sub("", compact(bare)))
    if re.search(r"\d", _COUNTED.sub("", s)):
        return Caption()  # '공장 준공 2024년', '감사보고서일 2026.03.15'
    marks = marks_of(bare)
    if re.fullmatch(r"(?:연결|별도|개별)(?:기준|재무제표)?", s):
        return Caption(marks)
    if len(words) > 1 and (len(set(words)) == 1 or words[-1] == words[-2]):
        return Caption()  # '실적 실적', '감사의견 적정 적정'은 해마다 하나씩 적은 말이다
    if re.search(r"(?:전환|지속|신규)$", bare):
        return Caption()  # 금액이 빈 '자산총계 신규', '매출채권 흑자전환' 행의 비고
    if len(words) > 1 and all(_COMPARED.fullmatch(w) for w in words):
        return Caption(columns=len(words))  # '계획 실적', '당사 경쟁사'
    if _TABLE_NAME.search(s):
        return Caption(marks, title=True, rates=bool(_RATES.search(s)))
    names = _joined(words)
    alone = [bool(_COLUMN_WORD.fullmatch(re.sub(r"[()\[\]]", "", n))) for n in names]
    if len(names) < 2 or match_account(bare) or (_ACCOUNT_END.search(s) and not all(alone)):
        marks = replace(marks, partial="")  # '하반기 신제품 출시'
        return Caption(marks, title=marks != Marks())
    if any(compact(n).strip("()") == "금액" for n in names):
        return Caption(marks, title=True)  # '자산 금액 부채 및 자본 금액'
    if not all(re.search(r"[가-힣]{2}", n) for n in names):
        return Caption(marks)  # '신용등급 BB+ BB'
    return Caption(marks, columns=len(names))


def _joined(words: Sequence[str]) -> list[str]:
    """'부채 및 자본'을 한 이름으로 묶고 '1.', '가.' 같은 번호는 뺀다."""
    names: list[str] = []
    glue = False
    for w in words:
        if not names and ENUM_PREFIX.fullmatch(w):
            continue
        if w in {"및", "와", "과", "·", "/"} or (names and re.fullmatch(r"\(.*\)", w)):
            glue = w[0] != "("
            continue
        if glue or (names and names[-1].endswith("와") and w.startswith("관리")):
            names[-1] += w
        else:
            names.append(w)
        glue = False
    return names
