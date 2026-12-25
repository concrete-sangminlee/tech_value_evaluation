"""표 위에 적힌 글 읽기: 재무제표 이름, 누구의 어떤 값인지 알리는 표시, 연도 없는 열 제목.

'추정 손익계산서', '[표 2] 별도 재무상태표', '경쟁사 (주)다라 재무현황'은 그 아래 금액의 뜻을
바꾼다. '국내 수출', '1공장 2공장'처럼 연도 없는 열 제목 아래의 숫자에는 앞 표의 연도를 붙이지
않는다. 뜻을 모르는 줄은 버리지 않고 unknown으로 돌려주어, 그 아래 값에 경고를 붙이게 한다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from ..evidence.verify import compact, normalize
from .accounts import ENUM_PREFIX, match_account
from .partial import is_other_matter, names_amounts, part_of_year
from .periods import Period, one_period, scan_header, without_years
from .spelling import period_count, title_texts
from .titles import is_dated_event, is_event, is_table_name
from .units import strip_unit
from .vocabulary import condition_word

_TITLE_WORDS = (
    r"요약|약식|비교|계속|연결|별도|개별|중간|반기|분기|추정|예상|예측|계획|향후|감사(?:받은|전|후)?"
    r"|\d개년"
)
_STATEMENT_TITLE = re.compile(
    rf"(?:{_TITLE_WORDS})*(재무상태표|대차대조표|(?:포괄)?손익계산서|현금흐름표|자본변동표"
    rf"|제조원가명세서)(?:{_TITLE_WORDS})*"
)
# 제목 앞의 번호와 글머리표: '[표 5]', '<표 3-2>', '표 5.', '3.2', '1-1.', '□'
_NUMBERING = re.compile(
    r"^\s*(?:[□■○●◎◇◆▶▷•◦☞*※·\-]+(?=\s*[^\d\s])"
    r"|[<(\[]?\s*(?:표|별표|별첨|첨부|붙임|그림|Table)\s*\d+(?:\s*[.\-]\s*\d+)*\s*[>)\]]?\s*[.:]?"
    r"|\d{1,2}(?:[.\-]\d{1,2})+[.)]?(?=\s)|[<(\[]\s*\d{1,2}(?:[.\-]\d{1,2})*\s*[>)\]]"
    r"|(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+|[IVX]+|\d{1,2}|[가-하])[.)](?!\d))\s*",
    re.IGNORECASE,
)
# 표의 기준이 아니라 연결할 회사를 설명한 말: '연결대상 종속회사 개황'
_MENTIONED = re.compile(r"연결\s?(?:대상|실체|범위)\S*")
_BASIS = re.compile(
    r"(?:(?<![가-힣])|(?<=요약))(연결|별도|개별)(?=\s*(?:$|[,/·|]|기준|재무|요약|손익|포괄|현금|자본|대차|실적"
    r"|매출|경영|추정))"
)
_FORECAST = re.compile(r"추정|예상|예측|전망|향후|미래|계획|예산|목표")
# '사업계획'은 표가 놓인 장이나 시트의 이름일 뿐일 수 있다. 끝난 해의 값까지 추정으로 보지는 않는다
_PLAN = re.compile(r"(?:사업화?|영업|경영)\s?계획(?:서|안)?")
_ACTUAL = re.compile(r"실적|대비|결산")
_PROVISIONAL = re.compile(r"가결산|가마감|잠정|미확정")
_PARTIAL = re.compile(
    r"(?:제?\s*[1-4]\s*/?\s*4?\s*분기|[1-4]\s?Q|[12]\s?H(?=\s?'?\d{2}|\W|$)|(?<!일)[상하]?반기(?!업)|분기(?!점)"
    r"|연\s?환산|최근\s?12\s?개월|월\s?평균|중간(?!재|지주|제품|단계|관리)|(?<!\d)(?:[1-9]|1[01])\s*개월(?!\s*(?:이내|이상|이하|미만|초과|만기)))"
    r"(?:\s*누(?:적|계))?|(?<![가-힣])누(?:적|계)(?!\s*(?:액|결손|적자|흑자|이익|잉여|손실|상각))",
    re.IGNORECASE,
)
_FOUR_QUARTERS = re.compile(r"1\s*[~∼〜\-]\s*4\s*분기|1\s*Q\s*[~∼〜\-]\s*4\s*Q", re.IGNORECASE)
_YEARS = re.compile(r"(?<!\d)(20\d{2})(?!\d)|(?<![\d.])'?([1-4]\d)(?=\.?[1-4]\s?Q|\s*년)")
_JOSA = r"(?=$|[^가-힣]|[의는은와과이가]|에\s)"
_COMPETITOR = re.compile(
    r"경쟁\s?(?:사(?![항업])|업체|기업|회사|\(주\)|[A-Z](?![A-Za-z]))|동종\s?(?:업계|업종|업체|기업|회사|산업)"
    r"|(?<![가-힣])(?:업종|업계|산업)\s?평균|유사\s?(?:기업|회사|업체)|비교\s?(?:기업|회사|업체)"
    r"|비교\s?대상(?:\s?(?:기업|회사|업체)|$)|유사\s?상장\s?(?:기업|회사|사)|피어\s?(?:그룹|기업)?(?![가-힣])"
    r"|(?:중소|대|중견|상장)\s?기업\s?평균|(?<![A-Za-z])Peers?(?![A-Za-z])"
    rf"|(?<![가-힣])(?:업계|타사){_JOSA}"
)
# 뒤에 '투자주식', '거래'가 오면 신청 회사 자신의 계정이나 거래다
_RELATED = re.compile(
    r"(?<![가-힣])(?:자회사|(?<![와과및]\s)(?<![와과및]\s그\s)(?:종속\s?(?:회사|기업)(?!\s?[,·]\s?(?:공동|관계)\s?기업)|관계\s?(?:회사|기업|사))|모\s?(?:회사|기업)|그룹|합산|지배\s?회사"
    r"|계열\s?(?:회사|사)|특수\s?관계자|피투자\s?(?:회사|기업)|피합병\s?(?:회사|법인)|(?:기술\s?)?(?:도입|이전|실시)\s?(?:기업|회사)"
    r"|(?:해외|현지|합작|합자|종속|미국|중국|일본|베트남|인도|유럽|독일|홍콩|싱가포르|태국|멕시코)\s?법인)"
    r"(?=(?:별|의|와의|에\s?대한)?\s*(?:$|[:,]|채권\S*채무|거래\s?(?:내역|현황)|\(주\)|주식회사|요약|재무|손익(?!에)|경영|실적|현황|매출|대차))"
)
_TRADED = re.compile(
    r"(?:거래처|고객사|매출처|매입처|협력\s?(?:사|업체)|투자\s?(?:회사|기업|사))(?:의)?\s*(?:요약\s*)?(?:재무|손익|경영)"
)
_OWN = re.compile(
    r"(?<![가-힣])(?:당사|자사|본사|당\s?회사)(?!\s?(?:와|과|대비))|(?:평가|분석)\s?대상\s?(?:기업|회사)|신청\s?(?:기업|회사)"
)
_COMPANY = re.compile(
    r"(?:\(주\)|주식회사|유한회사)\s*([가-힣A-Za-z0-9&]+)|([가-힣A-Za-z0-9&]+)\s*(?:\(주\)|주식회사|유한회사)"
)
_NAMED_LETTER = re.compile(r"(?<![A-Za-z가-힣])[A-Z]\s?사(?![가-힣])")  # 'A사 재무현황'
_COMPANY_LABEL = re.compile(r"(?:회사|법인|상호|업체|기업)\s*(?:명|이름)?\s*[:|]\s*(\S+)")
COMPANY_CELL = re.compile(r"(?:회사|업체|기업|법인)(?:명|이름)|상호(?:명)?|회사")
_NOT_COMPANY = re.compile(r"(?:주식|주식수|주|수량|배당금?|이익|평균|발행|유통)$|회계법인")
# 회사 전체가 아니라 일부의 값일 수 있음을 알리는 말
_PART = re.compile(
    r"사업부|(?:중단|신규)\s?사업(?!손익|\s?(?:이익|손실|자|계획|투자))|부문별|(?:^|[\dA-Z가-힣]\s?)(?:공장|지점|호점|부문)(?![가-힣])|대상\s?기술|해당\s?기술"
    r"|(?:제품|상품|품목|지역|거래처|고객|프로젝트|과제)(?:별|군)|대상\s?(?:제품|사업)|적용\s?제품"
)
# 신청 회사의 거래 상대나 과제의 다른 참여자. 회사 자신과의 거래만 적은 표일 수 있다
_PARTY = re.compile(
    r"수요\s?기업|공동\s?연구\s?기관|참여\s?기업|특수\s?관계자"
    r"|(?<!신규)(?<!신규 )거래처|매출처|담보"
)
# 표의 제목이 아니라 앞날의 수치를 적은 줄: '향후 3년간 매출 100억원 예상', '추정기간 5년'
_QUANTITY = re.compile(
    r"\d\s*(?:조|억|천만|백만|천|만)?\s*(?:원|달러|건|명|개사|배)(?![가-힣])|\d\s*[조억%]"
    r"|(?:기간|수명)\D{0,4}\d|(?:증가|확대|달성|성장|개선|확보|돌파|감소)\s*(?:예상|전망|목표|추정)$"
)
_IN_TITLE_DATE = re.compile(r"(?<=\S)\s*(?<![가-힣])기준\s?(?:일자?|월)\s*[:：]?\s*(?=['\d])")
SENTENCE = re.compile(r"[.。]$|[가-힣](?:다|음|임|함|됨|며|고)$")
_ANNOUNCE = re.compile(r"(?:다음|아래|하기)(?:와|과|의)?\s|(?:같다|같습니다|같음)[.]?$")
# 읽는 값의 뜻을 바꾸지 않는 줄: 쪽 번호, 서명, 감사와 회계기준 표시, 주석이 붙어 있다는 안내
_HARMLESS = re.compile(
    r"^[\W\d]*$|페이지|page|^\W*\d+\s*/\s*\d+\W*$|별첨|재무제표의\s*일부|주석\s*(?:은|참조)|참조$|계속"
    r"|대표\s?이사|대표자|회계법인|공인회계사|세무사|감사인|감사보고서|(?:작성|출력|인쇄|승인|보고)\s?일|감사\s?전(?![가-힣])"
    r"|K-?(?:IFRS|GAAP)|IFRS|회계\s?기준|(?:감사|검토)(?:받[은지]|\s?의견)|적정|재작성|이하\s?여백"
    r"|보고서$|^(?:\(주\)|주식회사|유한회사)\s*\S+$|^\S+\s*(?:\(주\)|주식회사|유한회사)$"
    r"|주주총회|이사회|\d\s?명(?:\s|$)|(?:흑자|적자)\s?(?:전환|지속|축소|확대)|신규|없음$|신용\s?등급|단위",
    re.IGNORECASE,
)
# 새 표의 이름. 이 줄 아래에 제목 없이 숫자가 나오면 앞 표의 연도를 쓰지 않는다
_TABLE_NAME = re.compile(
    r"(?:구성|내역|현황|비교|실적|배부|배분|명세|지표|분석|분류|추이|요약|계획|전망|추정|예산|비율"
    r"|성장성|수익성|안정성|활동성|증가율|성장률|구성비|별|(?:요약|주요|경영|연간|추정)손익)"
    r"(?:서|표|자료|내역|현황)?$"
)
_COMPARED = re.compile(
    r"계획|실적|예산|목표|추정|전망|차이|달성률|당사|자사|경쟁사|타사|(?:업종|업계)?평균|[A-Z가-하]사"
)
_RATES = re.compile(
    r"(?:율|률|구성비|비중)(?:지표|분석|표|추이|현황)*$|백분율|공통형|common.?size|=100",
    re.IGNORECASE,
)
_MAYBE_RATES = re.compile(
    r"(?:성장성|수익성|안정성|활동성|성장|증감|대비)(?:지표|분석|표|추이|현황)*$"
)
# 잔액이 아니라 해마다의 변동액을 적은 표의 이름
_FLOW = re.compile(
    r"(?:자산|부채|자본|채권|채무|재고|항목|계정|잔액)\S*\s*(?:의\s*)?(?:순\s*)?(?:증감|변동|변화|증가|감소)(?!\s*[률율])"
    r"|현금(?:의|흐름의)?\s*(?:유출|유입|조정)|활동으로\s*인한|활동\s?현금흐름"
)
_YEARLY_LEAD = re.compile(r"(?:사업|회계)?(?:연도|년도)\s|(?:계정)?과목\s|구분\s|항목\s")
_PER_HEAD = re.compile(
    r"(?:1\s?인|직원|종업원|인|주|평|건|대)당(?![가-힣])|생산성|회전\s?(?:기간|일수?|율|률)|(?<![가-힣])일수"
)
# 금액이 없는 계정이나 묶음의 이름은 이런 말로 끝난다: '유형 자산', '영업외 수익'
_ACCOUNT_END = re.compile(
    r"(?:자산|부채|자본|잉여금|수익|비용|원가|손익|이익|손실|소득|활동|현금흐름|관리비|매출|채권|채무"
    r"|금|(?<!구성)비|료|세|급여|상여|상각|환입|처분|등|항목|증권|사채|차입|예금|기타|관련|부문|사항|주당)$"
)
# 홀로도 열 이름이 되는 말. 이런 말만 나란하면 계정 이름이 아니라 열 제목이다
_COLUMN_WORD = re.compile(
    r"자산|부채|자본|수익|비용|원가|매출|매출원가|제조원가|판관비|판매비와관리비|제품|상품|용역|합계|계"
    r"|국내|해외|내수|수출|금액"
)
_ROW_LEAD = re.compile(
    r"품목|제품명?|부문|사업부문?|지역|거래처|업체명?|회사명?|구분|항목|과목|계정"
)
_GROUP = re.compile(
    r"(?:요약|주요|기타)?(?:손익|포괄손익|재무|재무상태|재무현황|영업|경영|현금흐름|수익성?|비용|원가|이익"
    r"|자산|부채|자본|유동|비유동|매출|규모|안정성|활동성|성장성|운전자본|판관비|회사|당사|전사|전체|합계"
    r"|계정|과목|구분|항목|계정과목)(?:성과|실적|현황|계산서?|표|항목|계정|상태|관련|부문)?"
    r"|(?:비)?유동(?:자산|부채)|[A-Z가-하]{1,2}|No"
)
_JOINING = {"및", "와", "과", "·", "/"}


@dataclass(frozen=True)
class Marks:
    """아래 금액에 붙는 표시. 빈 글이면 적혀 있지 않다."""

    basis: str = ""  # 연결, 별도, 개별
    forecast: bool = False
    partial: str = ""  # 중간, 반기, 3분기
    foreign: str = ""  # 경쟁사, 업계, 자회사
    plan: bool = False  # '사업계획': 아직 끝나지 않은 해의 값만 추정으로 본다
    year: int | None = None  # partial이 가리키는 해. 적혀 있지 않으면 None

    def over(self, other: Marks) -> Marks:
        """이 표시에 없는 것을 other에서 채운다."""
        first = self if self.partial else other
        return Marks(
            self.basis or other.basis,
            self.forecast or other.forecast,
            first.partial,
            self.foreign or other.foreign,
            self.plan or other.plan,
            first.year,
        )


@dataclass(frozen=True)
class Caption:
    """숫자 없이 글만 적힌 줄에서 알아낸 것."""

    marks: Marks = Marks()
    title: bool = False  # 새 표의 이름
    columns: int = 0  # 연도 없는 열 제목이면 열의 수
    rates: str = ""  # 금액이 아닌 값의 표이면 그 단위: '%', '1인당', 아니면 SURE_RATES, MAYBE_RATES
    unknown: bool = False  # 뜻을 모르는 줄. 아래 값이 앞 표에 이어지는 값인지 알 수 없다
    doubt: str = ""  # 아래 값에 붙일 경고
    flow: str = ""  # 잔액이 아니라 변동액을 적은 표의 이름


SURE_RATES, MAYBE_RATES = "비율", "비율이나 증감"  # 표의 이름으로만 짐작한 비율


def _spaced(text: str) -> str:
    """괄호를 띄어쓰기로 바꾸고 '손 익 계 산 서'처럼 벌려 쓴 글을 붙인 글. '(주)'는 그대로 둔다."""
    s = re.sub(r"\(\s*주\s*\)", "\0", normalize(text))
    s = re.sub(r"[()\[\]<>{}\"]", " ", s).replace("\0", " (주) ").strip()
    if len(s.split()) > 2 and all(len(w) == 1 for w in s.split()):
        return "".join(s.split())
    return re.sub(r"\s+", " ", s)


def is_own(text: str) -> bool:
    """'당사 재무상태'처럼 신청 회사 자신의 표임을 적은 이름인가."""
    s = _spaced(text)
    return bool(_OWN.search(s)) and not _COMPETITOR.search(s)


def foreign_word(text: str) -> str:
    """'경쟁사', '업계 평균', '자회사'처럼 다른 회사를 가리키는 말. 없으면 빈 글."""
    s = _spaced(text)
    found = _COMPETITOR.search(s) or _RELATED.search(s) or _TRADED.search(s)
    return compact(found[0]) if found else ""


def halves(text: str) -> tuple[str, str] | None:
    """'당사 경쟁사', '(주)가나다 (주)한빛전자'처럼 나란한 두 표의 주인을 적은 줄을 둘로 나눈다."""
    s = normalize(text)
    names = [m.start() for m in re.finditer(r"\(주\)|주식회사|㈜", s)]
    if len(names) == 2 and names[0] == 0:
        return s[: names[1]].strip(), s[names[1] :].strip()
    words = s.split()
    for n in range(1, len(words)):
        left, right = " ".join(words[:n]), " ".join(words[n:])
        if foreign_word(words[n]) and not foreign_word(left):
            return left, right
    return None


def marks_of(text: str, *, months: bool = True) -> Marks:
    """글의 길이나 번호와 상관없이 적힌 연결·별도, 추정, 일부 기간, 다른 회사 표시.

    months가 False면 '9월', '1~9월'처럼 달로 적은 기간은 보지 않는다. 다른 곳에서 읽을 때 쓴다.
    """
    s = _spaced(text)
    if (m := _IN_TITLE_DATE.search(s)) and is_table_name(s[: m.start()]):
        s = f"{s[: m.start()]} 기준 {s[m.end() :]}"  # '재무현황 (기준일: 2025.09.30)'
    bases = set() if "기준서" in s else set(_BASIS.findall(_MENTIONED.sub(" ", s)))
    found = _PARTIAL.search(_FOUR_QUARTERS.sub(" ", s))
    partial = compact(found[0]) if found else ""
    years = {int(a or f"20{b}") for a, b in _YEARS.findall(s)}
    if months and partial and is_other_matter(s):
        partial = ""  # '상반기 종업원 23명'
    elif months and not partial and names_amounts(s) and not is_other_matter(s):
        partial, year = part_of_year(s)
        years = {year} if year else years
    foreign = foreign_word(s)
    compared = _OWN.search(s) or re.search(rf"{re.escape(foreign)}\s?대비", compact(s))
    return Marks(
        basis=bases.pop() if len(bases) == 1 else "",
        forecast=bool(_FORECAST.search(_PLAN.sub("", s))) and not _ACTUAL.search(s),
        partial=partial,
        foreign="" if compared else foreign,
        plan=bool(_PLAN.search(s)) and not _ACTUAL.search(s),
        year=max(years) if partial and years else None,
    )


_NAME_YEAR = re.compile(
    r"(?<![\d.])(?:(20\d{2})(?!\d)|'?([1-4]\d)(?=\s*년|\s*\.\s*\d{1,2}\s*월|\.[1-4]Q))"
)
_NAME_MONTH = re.compile(
    r"(?<!\d)(?:20\d{2}|'?[1-4]\d)\s*(?:년도?|[.\-])\s*(?:0?1\s*월?\s*[~∼\-]\s*)?(0?[1-9]|1[0-2])"
    r"(?!\d|\.\d)\s*(?:월\s*말?)?|(?<!\d)20\d{2}(0[1-9]|1[0-2])(?!\d)"
)
_MADE = re.compile(r"제출|작성|수정|출력|최종|송부|인쇄|업데이트|ver|v\d", re.IGNORECASE)


def name_year(name: str) -> int | None:
    """'손익계산서_2025', '손익(24년)'처럼 파일이나 시트 이름에 하나만 적힌 해."""
    s = normalize(name.replace("_", " "))
    if _MADE.search(s):
        return None
    years = {int(m[1] or f"20{m[2]}") for m in _NAME_YEAR.finditer(s)}
    return years.pop() if len(years) == 1 else None


def marks_in_name(name: str) -> Marks:
    """시트나 파일 이름에 적힌 표시. '2025년 9월말', '손익계산서(2025.1~9)'의 달도 읽는다."""
    s = normalize(name.replace("_", " "))
    marks, month = marks_of(s, months=False), _NAME_MONTH.search(s)
    if marks.partial or month is None or _MADE.search(s):
        return marks
    number = int(month[1] or month[2])
    year = _NAME_YEAR.search(s) or re.search(r"(20\d{2})()", month[0])
    if number == 12 or year is None:
        return marks
    written = int(year[1] or f"20{year[2]}")
    return replace(marks, partial=f"{number}월", year=written)


def without_number(text: str) -> str:
    """'[표 5]', '3.2', '□' 같은 번호와 글머리표를 뗀 제목."""
    bare = normalize(text)
    while (m := _NUMBERING.match(bare)) and m.end() < len(bare):
        bare = bare[m.end() :]
    return bare


def company_name(text: str) -> str:
    """'(주)가나다', '회사명: 가나다'에 적힌 회사 이름."""
    s = normalize(text)
    found = _COMPANY_LABEL.search(s) if not _COMPANY.search(s) else _COMPANY.search(s)
    if found and re.search(
        r"(?:[가-힣](?:은|는)|(?:회사|법인|상호)명?)\s+(?:(?:주식|유한)회사|\(주\))$", found[0]
    ):
        # '우리는 주식회사 가나다의 …', '회사명 (주)가나다'
        found = _COMPANY.search(s, found.end(found.lastindex or 0)) or found
    name = next((g for g in found.groups() if g), "") if found else ""
    name = re.sub(r"(?<=[가-힣A-Za-z]{2})(?:의|은|는|와|과)$", "", name)
    return "" if len(name) < 2 or _NOT_COMPANY.search(name) or _NOT_COMPANY.search(s) else name


def statement_title(text: str) -> str | None:
    """재무제표 이름만 적힌 줄이면 그 이름."""
    bare = compact(without_number(strip_unit(text))).strip("<>-.[]")
    m = _STATEMENT_TITLE.fullmatch(re.sub(r"[()\[\]]", "", ENUM_PREFIX.sub("", bare)))
    return m[1] if m else None


def dated_title(text: str) -> tuple[str, Period | None] | None:
    """재무제표 이름과 함께 적힌 기간: '손익계산서 (2025년 1월 1일부터 12월 31일까지)'."""
    if (title := statement_title(text)) is not None:
        return title, None
    words = re.sub(r"(?=\()", " ", without_number(strip_unit(text))).split()
    for n in range(1, len(words)) if len(words) <= 16 else ():
        for name, rest in ((words[:n], words[n:]), (words[n:], words[:n])):
            if (title := statement_title(" ".join(name))) is None:
                continue
            period = one_period(" ".join(rest))
            if period is not None and period.year is not None:
                return title, without_years(period)
    return None


def month_doubt(text: str) -> tuple[str, int | None]:
    """'2025년 9월 매출 100억 돌파'처럼 달이 적혔지만 표의 기간인지 모르는 줄의 경고와 그 해."""
    bare = without_number(strip_unit(text))
    month, year = part_of_year(bare)
    if not month or is_harmless(bare) or is_other_matter(bare) or names_amounts(bare):
        return "", None
    told = (
        f"'{bare[:60]}' 아래의 값입니다. 이 글에 적힌 달이 아래 표의 기간이면 한 해 전체의 "
        "값이 아니니 확인하세요"
    )
    return told, year


def is_harmless(text: str) -> bool:
    """값이 누구의 어느 기간 것인지를 바꾸지 않는다고 알려진 줄인가."""
    bare = without_number(strip_unit(text))
    bare = re.sub(r"\s\d{1,2}(?:[,.]\d{1,2})*$", "", bare)  # 금액이 빈 '법인세비용 5,6' 행
    s = re.sub(r"[()\[\]<>:%]", "", compact(bare))
    words = bare.split()
    if not s or _HARMLESS.search(bare) or match_account(bare):
        return True
    if is_dated_event(bare):
        return True
    if is_event(bare) and not _FORECAST.search(bare):
        return True  # '2025년 하반기 신제품 출시 예정'
    if len(words) > 1 and (len(set(words)) == 1 or words[-1] == words[-2]):
        return True  # '실적 실적', '감사의견 적정 적정'은 해마다 하나씩 적은 말이다
    names = _joined(words)
    alike = len(names) > 1 and all(
        _COLUMN_WORD.fullmatch(n) or (len(n) > 2 and _ACCOUNT_END.search(n)) for n in names
    )
    return bool(_ACCOUNT_END.search(s)) and not alike and not _PART.search(bare)


def is_known_group(name: str) -> bool:
    """계정 이름 앞의 칸에 적힌 '손익', '재무상태', '당사'처럼 회사 전체의 표를 나눈 이름인가."""
    s = re.sub(r"[()\[\]<>\d.]", "", compact(without_number(name)))
    if not s or _GROUP.fullmatch(s) or statement_title(name) is not None:
        return True
    first, _, rest = name.partition(" ")  # '재무상태표 | 자산 | 유동자산'처럼 묶음을 두 칸에 적었다
    return bool(rest) and statement_title(first) is not None and is_known_group(rest)


def is_item(text: str) -> bool:
    """'추정 매출액 20억원', '추정 기간 : 5년'처럼 제목이 아닌 앞날의 수치인가."""
    bare = without_number(strip_unit(text))
    if not _FORECAST.search(bare) or re.search(r"재무제표|계산서|상태표", bare):
        return False
    return bool(_QUANTITY.search(bare)) or (":" in bare and not is_table_name(bare))


def without_plan(marks: Marks) -> Marks:
    """추정과 계획의 표시를 뺀 것."""
    return replace(marks, forecast=False, plan=False)


def read_caption(text: str) -> Caption:
    """금액이 없는 줄이 새 표의 이름인지, 연도 없는 열 제목인지, 뜻을 모르는 줄인지 가린다."""
    bare = without_number(strip_unit(title_texts([text])[0]))
    marks = marks_of(bare)
    if item := is_item(bare):
        marks = without_plan(marks)  # 한 줄의 예상이 아래 재무제표를 추정으로 만들지 않는다
    if item and marks == Marks():
        return Caption(doubt=_item_doubt(bare))
    found = _named(bare, marks)
    # '법인세율 (2025년 20%, 2024년 19%)'의 %는 표의 단위가 아니다
    rates = "%" if re.search(r"(?<![\d ])\s*%", bare) else ""
    if per := _PER_HEAD.search(bare):
        rates = compact(per[0])
    elif not rates and _RATES.search(plain := re.sub(r"[()\[\]<>]", "", compact(bare))):
        rates = SURE_RATES
    elif not rates and _MAYBE_RATES.search(plain):
        rates = MAYBE_RATES
    columns = scan_header(bare) or []
    if rates and (_YEARLY_LEAD.match(bare) or (len(columns) > 1 and "금액" in bare)):
        rates = ""  # '연도 매출액 증가율(%) 영업이익'은 해마다 한 행인 표의 제목이다
    if rates and not is_harmless(bare) and not match_account(bare):
        found = replace(found, rates=rates, title=True, columns=0)
    if flow := flow_name(bare):
        named = found.title or not is_harmless(bare)
        found = replace(found, flow=flow, title=named, columns=0)
    return replace(found, doubt=_doubt(bare, marks))


def flow_name(text: str) -> str:
    """'영업활동으로 인한 자산부채의 변동', '현금흐름표'처럼 변동액을 적은 표의 이름."""
    s = normalize(text)
    return s[:40] if _FLOW.search(s) or _FLOW.search(compact(s)) else ""


def _item_doubt(bare: str) -> str:
    return (
        f"'{bare[:60]}' 아래의 값입니다. 이 글이 아래 표를 두고 한 말이면 결산한 값이 아니니 "
        "확인하세요"
    )


def _doubt(bare: str, marks: Marks) -> str:
    """아래 값이 회사 전체의 결산값인지 의심하게 하는 말이 있으면 그 경고."""
    written = f"'{bare[:60]}' 아래의 값입니다. "
    if foreign_word(bare) and not marks.foreign:
        return written + "당사와 다른 회사의 값이 섞여 있을 수 있으니 누구의 값인지 확인하세요"
    if _NAMED_LETTER.search(bare):
        return written + "글자로 가린 회사 이름이 있으니 누구의 값인지 확인하세요"
    party = _PARTY.search(bare)
    counted = re.search(r"[:：]|\d\s?(?:개|곳|명)", bare) or SENTENCE.search(bare)
    if party and not marks.foreign and not counted:
        return written + (
            f"'{party[0]}'의 값이거나 그와 거래한 금액뿐이면 이 회사 전체의 값이 아니니 확인하세요"
        )
    if _PART.search(bare) and not is_dated_event(bare):
        return written + "회사 전체가 아니라 일부의 값일 수 있으니 확인하세요"
    if word := condition_word(bare):
        return written + f"'{word}'의 조건을 붙인 값이면 결산값이 아니니 확인하세요"
    if _PROVISIONAL.search(bare):
        return written + "확정하지 않은 결산값일 수 있으니 확인하세요"
    if SENTENCE.search(bare) and not _ANNOUNCE.search(bare):
        if marks.foreign or marks.forecast or marks.partial:
            return (
                written + "이 글이 아래 표를 설명한 것이면 회사 자신의 한 해 결산값인지 확인하세요"
            )
        return ""
    if _FORECAST.search(_PLAN.sub("", bare)) and not marks.forecast:
        return written + "실적과 추정이 섞여 있을 수 있으니 결산한 값인지 확인하세요"
    return ""


def _named(bare: str, marks: Marks) -> Caption:
    words = bare.split()
    if not words:
        return Caption()
    if all(len(w) == 1 for w in words) and all(re.fullmatch(r"[가-힣]", w) for w in words):
        words = ["".join(words)]  # '유 동 자 산'
    s = re.sub(r"[()\[\]<>%]", "", compact(bare))
    if _ANNOUNCE.search(bare):
        return Caption(marks, title=True)
    if SENTENCE.search(bare) or len(words) > 8:
        # 본문의 한 문장이다. 표의 이름이 아니므로 표시를 아래 표에 붙이지 않는다
        return Caption(unknown=not is_harmless(bare))
    if re.fullmatch(r"(?:연결|별도|개별)(?:기준|재무제표)?", s):
        return Caption(marks)
    if len(words) > 1 and len(set(words)) == 1 and marks == Marks():
        return Caption()  # '실적 실적'
    if len(set(words)) > 1 and all(_COMPARED.fullmatch(w) for w in words):
        return Caption(columns=len(words))  # '계획 실적', '당사 경쟁사'
    if _TABLE_NAME.search(s) and not match_account(bare) and one_period(bare) is None:
        return Caption(marks, title=True)
    if marks.foreign and re.search(r"채권|채무|거래", s) and match_account(bare) is None:
        return Caption(marks, title=True)  # '특수관계자 채권채무'
    if is_harmless(bare):
        named = marks != Marks() and is_table_name(bare) and not match_account(bare)
        return Caption(marks, title=named) if named else Caption()
    period = one_period(bare)
    if period is not None and period.note and marks.partial and re.search(r"실적|결산", bare):
        return Caption(marks, title=True)  # '2025년 3분기 실적'
    if period is not None:
        return Caption()  # 날짜만 적힌 줄은 기간 제목을 읽을 때 적어 둔다
    if marks.foreign:
        return Caption(marks, title=True)
    if marks.forecast and period_count(bare) > 1 and not is_table_name(bare):
        return Caption(unknown=True)  # '시장 규모 전망 2024년 2028년'은 재무 표의 이름이 아니다
    names = _joined(words)
    if marks != Marks() and is_table_name(bare):
        return Caption(marks, title=True)
    if is_event(bare):
        return Caption(unknown=True)  # '하반기 신제품 출시'
    dated = any(re.search(r"(?:19|20)\d{2}", n) for n in names)
    if len(names) < 2 or dated or _is_remark(names):
        return Caption(marks, title=marks != Marks(), unknown=True)
    if any(compact(n).strip("()") == "금액" for n in names) and not _ROW_LEAD.fullmatch(names[0]):
        return Caption(marks, title=True)  # '자산 금액 부채 및 자본 금액'
    lead = 1 if len(names) > 2 and _ROW_LEAD.fullmatch(names[0]) else 0
    return Caption(marks, marks != Marks(), columns=len(names) - lead, unknown=True)


def _is_remark(names: Sequence[str]) -> bool:
    """'1공장 2공장'이 아니라 숫자가 섞인 설명인가."""
    return any(re.search(r"\d{3,}|\d,\d", n) for n in names)


def _joined(words: Sequence[str]) -> list[str]:
    """'부채 및 자본'을 한 이름으로 묶고 '1.', '가.' 같은 번호는 뺀다."""
    names: list[str] = []
    glue = False
    for w in words:
        if not names and ENUM_PREFIX.fullmatch(w):
            continue
        if w in _JOINING or (names and re.fullmatch(r"\(.*\)", w)):
            glue = w[0] != "("
            continue
        if names and (glue or (names[-1].endswith("와") and w.startswith("관리"))):
            names[-1] += w
        else:
            names.append(w)
        glue = False
    return names
