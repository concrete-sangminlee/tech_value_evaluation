"""표 이름에서 아는 말을 빼고 남는 말 찾기.

'한빛테크 재무현황'이나 '합병 전 재무현황'은 신청 회사 자신의 값이 아닐 수 있지만, 그런 말을
모두 적어 둘 수는 없다. 그래서 재무 표의 이름에 흔히 쓰는 말을 적어 두고, 그 밖의 말이 남으면
알린다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import lru_cache
from itertools import combinations

from ..evidence.verify import normalize

# 재무 표의 이름임을 알리는 말
_FINANCIAL = (
    r"재무(?:제표|상태표?|현황|정보|자료|구조|성과|실적|비율|제반)?|손익(?:계산서|현황|구조)?"
    r"|포괄손익(?:계산서)?|대차대조표|현금흐름표?|경영(?:성과|실적|현황)?|매출(?:액|현황|실적)?|영업(?:실적|성과|이익)?"
    r"|실적|자산|부채|자본|수익|비용|원가|이익|총이익|순이익"
)
_COMMON = (
    r"요약|약식|신규|성과|손실|제품|주요|최근|과거|연도별|연간|월별|분기|반기|중간|기말|당기|전기|당해|직전|연결|별도|개별|비교|계속|누적|누계"
    r"|현황|추이|분석|내역|구성|지표|비율|정보|자료|표|사항|결과|개요|검토|평가|상태|기준|단위|금액|계정|과목|항목"
    r"|구분|전체|합계|총계?|총괄|종합|세부|상세|핵심|일반|기본|기초|관련|및|등|각|별|간|의|에|대한|관한|위한|기타"
    r"|회사|기업|법인|당사|자사|본사|신청|대상|보유|주식회사|유한회사|\(주\)|감사(?:받은|전|후)?|미감사|검토|결산|확정"
    r"|추정|예상|예측|계획|전망|향후|미래|목표|사업|재무제표|제조|판매비?|관리비|판관비|인건비|운전|유동|비유동"
    r"|고정|투자|설비|차입금?|활동|안정성|수익성|성장성|활동성|생산성|규모|변동|증감|추세|산출|산정|적용|작성|근거"
    r"|출처|참고|부록|첨부|별첨|붙임|제출|용|기술|가치|보고서?|명세서?|계산서|제|장|절|항|호|년도?|월|일|기|말|현재"
    r"|개년|개월|부터|까지|국내|단순|평균|계속기업|표준|세무|법인세|신고|납입|이력|주주|연혁|천원|백만원|억원|원"
    r"|와|과|구조|상황|하이라이트|재무적|요약본|증명원?|증명서|회계|국세청|세무서|홈택스|공시|외부|내부|별지"
    r"|채권|채무|재고|(?:용역|공사|분양|상품|도급)(?:매출)?원가|상품|원재료|재공품|미지급금|미수금|선급금|선수금"
    r"|현금성?|예금|차입금|사채|이자|잉여금|이익잉여금|결손금|처분|처리|배당|급여|퇴직|충당금?|충당부채|복리후생비"
    r"|감가|상각비?|무형|유형|유무형|경상|연구|개발비?|지급|수수료|지급수수료|광고선전비|세금|공과|잡|외|영업외|법인세비용"
    r"|부속|매입|매입처|매출처|거래처|주석|회수|운용|데이터|총|순|전년|전년도|전기|동기|대비|비중|율|률|증가|감소|변화|흐름|현금|손익분석|운영|자금|조달|상환"
    r"|성격별|분류|조정|재상|포손|손계|대차|원명|잔액표|결산서|부표|갑지|을지|양식|서식|재무팀|경영지원팀"
    r"|월차|월간|년간|최종|수정|수정본|초안|복사본|사본|스캔본?|원본|합본|송부|업로드|시산표|합계잔액|잔액|잔액시산표"
)
_KNOWN = re.compile(rf"{_FINANCIAL}|{_COMMON}|\d+")
_LONGEST = 9  # 위에 적은 말의 가장 긴 길이
_LATIN = re.compile(
    r"(?:K-?)?(?:IFRS|GAAP)|FY\d*|CY\d*|[A-Z]|No|Table|Summary|Income|Statements?|Balance|Sheets?|of|and|the"
    r"|Highlights?|Final|Copy|Draft|Data|Key|Selected|Consolidated|Separate|Comprehensive|Notes?|v|ver|rev"
    r"|FS|F/S|OI|COGS|SGA|SG&A|won|million|thousand|in|to|for|year|years|ended|as|Report|Result|Results"
    r"|Financial|Position|Profit|Loss|Cash|Flows?|Unit|KRW|IS|BS|PL|CF|P/L|B/S|I/S|YoY|QoQ|CAGR|Audit(?:ed)?",
    re.IGNORECASE,
)
_WORD = re.compile(r"\(주\)|[가-힣]+|[A-Za-z][A-Za-z\-/&]*")
_TITLE = re.compile(_FINANCIAL)
_ATTACHED = re.compile(r"주석\S*\s.*재무제표의\s*일부")  # '별첨 주석은 본 재무제표의 일부입니다'
_COMPANY_END = re.compile(
    r"[가-힣A-Za-z&]+(?:테크|텍|전자|산업|바이오|시스템즈?|소프트|솔루션즈?|화학|제약|정밀|기계|소재|엔지니어링"
    r"|코리아|홀딩스|그룹|인터내셔널|네트웍스|물산|상사|건설|에너지|머티리얼즈|랩스?|메디칼|모빌리티|로보틱스)"
)
# 회사 자신의 표라도 한 해의 결산값이 아님을 알리는 말
_CONDITION = re.compile(
    r"시나리오|낙관|비관|보수적|민감도|합병\s?기준|(?<![가-힣])가정(?!용)|(?<![가-힣])가상|모의|예시|샘플|손익\s?분기점|신고용|정상화"
    r"|(?:합병|분할|인수|증자|투자|수정|(?:결산|세무)?\s?조정)\s?(?:전|후)(?![가-힣])"
    r"|(?<![A-Za-z])(?:Pro[\s\-]?forma|(?:Base|Best|Worst)\s?case)",
    re.IGNORECASE,
)


def condition_word(text: str) -> str:
    """'시나리오 1 (낙관)', '합병 전'처럼 결산값과 다른 조건의 값임을 알리는 말."""
    m = _CONDITION.search(normalize(text))
    return m[0] if m else ""


def is_plain_title(text: str) -> bool:
    """'재무상태', '요약재무', '당사 재무상태'처럼 아는 말로만 된 재무 표의 이름인가."""
    words = _WORD.findall(normalize(text))
    named = re.search(r"손익|재무|실적|성과|상태|현금흐름|대차", "".join(words))
    return bool(named) and len(words) <= 7 and not _strange(words)


def different_names(words: Sequence[str]) -> bool:
    """뜻을 모르는 말들이 서로 다른 이름인가. 한쪽이 다른 쪽에 들어 있으면 같은 이름이다."""
    names = [re.sub(r"\W|주식회사|주", "", w) or w for w in dict.fromkeys(words) if w]
    return any(a not in b and b not in a for a, b in combinations(names, 2))


@lru_cache(maxsize=4096)
def _is_known(word: str) -> bool:
    """아는 말로만 이어진 낱말인가: '판매비와관리비' → 판매비 + 와 + 관리비.

    말을 되풀이하는 정규식 하나로 맞추면 긴 낱말에서 끝나지 않으므로 앞에서부터 나눈 자리만 센다.
    """
    reached = {0}
    for end in range(1, len(word) + 1):
        starts = range(max(0, end - _LONGEST), end)
        if any(n in reached and _KNOWN.fullmatch(word, n, end) for n in starts):
            reached.add(end)
    return len(word) in reached


def _strange(words: list[str]) -> list[str]:
    return [
        w
        for w in words
        if len(w) > 1
        and not (_LATIN.fullmatch(w) if w[0].isascii() and w != "(주)" else _is_known(w))
    ]


def strange_words(text: str, *, above: bool = False) -> str:
    """재무 표의 이름에서 뜻을 모르는 말. 재무 표의 이름으로 보이지 않으면 빈 글.

    '한빛테크'처럼 회사 이름으로 보이는 말만 홀로 적힌 줄이면 그 말을 돌려준다. above는 재무제표
    바로 위에 적힌 줄이라는 뜻이고, 이때는 재무 표의 이름으로 보이지 않아도 찾는다.
    """
    s = normalize(text)
    words = _WORD.findall(s)
    strange = _strange(words)
    if not strange or len(words) > 7 or _ATTACHED.search(s):
        return ""
    if above:
        return " ".join(strange) if len(words) <= 4 else ""
    if len(words) == 1:
        return strange[0] if _COMPANY_END.fullmatch(words[0]) else ""
    known = [w for w in words if w not in strange]
    if len(strange) > 2 or not any(_TITLE.search(w) for w in known):
        return ""
    return " ".join(strange)
