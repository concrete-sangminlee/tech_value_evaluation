"""재무제표 계정과목 이름과 숫자 표기."""

from __future__ import annotations

import re

from ..evidence.verify import compact

# 표준 계정 → 별칭 (공백 제거 후 비교)
ACCOUNTS: dict[str, tuple[str, ...]] = {
    "revenue": ("매출액", "매출", "영업수익", "수익(매출액)", "매출수익", "순매출액"),
    "cogs": ("매출원가", "영업원가"),
    "gross_profit": ("매출총이익", "매출총이익(손실)", "매출총손실", "매출총손익"),
    "sga": (
        "판매비와관리비",
        "판매비및관리비",
        "판매관리비",
        "판관비",
        "판매비와일반관리비",
        "판매비및일반관리비",
        "일반관리비및판매비",
        "관리비및판매비",
        "판매및관리비",
    ),
    "operating_income": ("영업이익", "영업이익(손실)", "영업손실", "영업손익"),
    "net_income": (
        "당기순이익",
        "당기순이익(손실)",
        "당기순손실",
        "당기순손익",
        "순이익",
        "연결당기순이익",
        "연결당기순이익(손실)",
        "연결당기순손실",
        "연결당기순손익",
    ),
    "depreciation": ("감가상각비", "유형자산감가상각비", "유형자산상각비"),
    "amortization": ("무형자산상각비", "무형고정자산상각비", "무형자산상각"),
    "interest_expense": ("이자비용",),
    "total_assets": ("자산총계", "총자산", "자산합계"),
    "total_liabilities": ("부채총계", "총부채", "부채합계"),
    "total_equity": ("자본총계", "자본합계", "순자산", "자기자본"),
    "current_assets": ("유동자산",),
    "current_liabilities": ("유동부채",),
    "receivables": ("매출채권", "매출채권및기타채권", "매출채권및기타유동채권"),
    "inventories": ("재고자산",),
    "payables": ("매입채무", "매입채무및기타채무", "매입채무및기타유동채무"),
}

ACCOUNT_LABELS = {
    "revenue": "매출액",
    "cogs": "매출원가",
    "gross_profit": "매출총이익",
    "sga": "판매비와관리비",
    "operating_income": "영업이익",
    "net_income": "당기순이익",
    "depreciation": "감가상각비",
    "amortization": "무형자산상각비",
    "interest_expense": "이자비용",
    "total_assets": "자산총계",
    "total_liabilities": "부채총계",
    "total_equity": "자본총계",
    "current_assets": "유동자산",
    "current_liabilities": "유동부채",
    "receivables": "매출채권",
    "inventories": "재고자산",
    "payables": "매입채무",
}

# 이름 자체가 손실을 뜻하면 양수 값을 음수로 본다
LOSS_LABELS = {"영업손실", "당기순손실", "연결당기순손실", "매출총손실"}

_ALIAS_INDEX = {compact(alias): key for key, aliases in ACCOUNTS.items() for alias in aliases}
ENUM_PREFIX = re.compile(
    r"^(?:(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+|[IVX]+|\d{1,2}|[가-하])[.)]|\((?:\d{1,2}|[가-하])\)(?=.))"
)
# 이름 앞의 글머리표와 번호: 'ㆍ매출채권', '①매출액', '1-1.매출액', 'A.매출액', 'Ⅰ매출액'
CIRCLED_NAME = re.compile("^[\u2460-\u2487\u24d0-\u24ff\u2776-\u2793]")
_BULLET = re.compile(
    r"^(?:[·ㆍᆞ・•∙◦○●□■◇◆▶▷▪▫*※\-]+|[\u2460-\u2473]|\d{1,2}(?:-\d{1,2})+[.)]?|[A-Za-z][.)]"
    r"|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVX]+(?=[가-힣])|\d{1,2}(?=[가-힣])|[ivx]+[.)])(?=.)"
)
_FRAMED = re.compile(r"[\[<【「『\"]([^\[\]<>【】「」『』\"]+)[\]>】」』\"]")  # '[유동자산]'
# 계정의 일부일 수 있는 이름. 그 계정으로 읽지 않고, 계정을 다른 곳에서 못 읽었을 때 알린다
_PARTS = {
    "총매출액": "revenue",
    "매출총액": "revenue",
    "일반관리비": "sga",
    "외상매출금": "receivables",
    "받을어음": "receivables",
    "외상매입금": "payables",
    "지급어음": "payables",
}
_NOTE_REF = re.compile(
    r"\((?:주석?|註|Notes?)[\d,.\s]*\)|\(\*?\d{1,2}(?:,\d{1,2})*\)|\(\*\)|\[\d{1,2}\]",
    re.IGNORECASE,
)
# '매출액 5,6', '매출액 주4', '매출액 4~5', '매출액 5.1.2', '재고자산 1)', '재고자산*'의 끝
# 되짚으면 숫자가 긴 줄에서 끝나지 않으므로 '*+', '++'로 한 번 읽은 것은 되돌리지 않는다
_LAST_NOTE = re.compile(r"(?:(?:주석?|註|[*†‡§]++)?\d[\d,.~∼\-]*+\)?|,|[*†‡§]++\)?)+$")
_SUM_WORD = re.compile(r"(?:합계|총계|계)$")
# 괄호 안에 있어도 그 계정 전체를 뜻하는 말
_WHOLE = re.compile(
    r"합계|총계|계|전체|전사|회사전체|당사|순액|연간|[A-Z]|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVX]+|[\d+\-=*/A-ZⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+"
    r"|.*(?:손실|이익|수익|손익|포함|차감후|\+.*)|K?-?IFRS|K-?GAAP|부가세별도|VAT별도|연결|별도|개별"
    r"|sales|(?:net)?revenues?|turnover|cogs|costof(?:sales|goodssold|revenue)|sg&?a|gross(?:profit|margin)"
    r"|operating(?:income|profit)(?:\(loss\))?|net(?:income|profit)|ebit|d&?a|depreciation|amortization"
    r"|interestexpenses?|(?:accounts|trade)?(?:receivables?|payables?)|inventor(?:y|ies)",
    re.IGNORECASE,
)
_WHOLE_OF = {"depreciation": {"유형자산"}, "amortization": {"무형자산"}}
# 여는 괄호 없이 닫기만 한 '1)'은 각주 번호이고, '0,000'과 '000'은 띄어쓰기로 잘린 조각이다
_NUMBER = re.compile(
    r"^(?:\(\s*[△▲−\-]?\s*(?P<in>\d[\d,]*)(?:\.\d+)?\)?|[△▲−\-]?\s*(?P<out>\d[\d,]*)(?:\.\d+)?)$"
)
_DIGITS = re.compile(r"\d{1,3}(?:,\d{3})+|\d+")
_CUT = re.compile(r"0[\d,]")
# 음수 표시로 쓰는 여러 글자: 그리스 문자 델타, 작은 세모, 내림 세모, 여러 길이의 줄표
_NEGATIVE = str.maketrans("∆Δ▵▽▼", "△△△△△")
_LONG_DASH = re.compile(r"[‐‑‒–—―－\u00ad](?=\s*\d)")  # PDF 글꼴에 따라 숨은 붙임표로 읽힌다
_BRACKET_SIGN = re.compile(r"\(\s*[-−–△▲]\s*\)\s*(?=\d)")
_FOOTNOTE = re.compile(r"(?<=[\d)])[*†‡]+$")


def normalize_label(label: str) -> str:
    s = compact(CIRCLED_NAME.sub("", label.strip()))
    s = ENUM_PREFIX.sub("", _BULLET.sub("", s))
    if framed := _FRAMED.fullmatch(s):
        s = framed[1]
    s = _NOTE_REF.sub("", s)
    return _LAST_NOTE.sub("", s)  # '매출액 5,6', '매출액 주4', '매출액 4~5'처럼 붙어 온 주석 번호


def match_account(label: str) -> str | None:
    s = normalize_label(label)
    if s in _ALIAS_INDEX:
        return _ALIAS_INDEX[s]
    stripped = re.sub(r"\(.*?\)|\[.*?\]", "", s)
    return _ALIAS_INDEX.get(stripped) or _ALIAS_INDEX.get(_SUM_WORD.sub("", stripped))


def odd_account(label: str) -> tuple[str, str] | None:
    """계정 이름에 모르는 표시가 붙은 이름이면 계정과 그 표시: '매출액 A', '매출원가 ※'.

    '매출액 증가율'처럼 다른 말이 이어지면 그 계정이 아니다.
    """
    bare = re.sub(r"[^가-힣]", "", label)
    if (account := _ALIAS_INDEX.get(bare)) and bare != compact(label):
        return account, re.sub(r"[가-힣\s]", "", label) or label
    words = label.split()
    for n in range(len(words) - 1, 0, -1):
        rest = " ".join(words[n:])
        if re.search(r"[가-힣]{2}|[%율률]|YoY|QoQ|CAGR", rest, re.IGNORECASE):
            continue
        if account := match_account(" ".join(words[:n])):
            return account, rest
    return None


def part_of(label: str) -> tuple[str, str] | None:
    """'외상매출금'처럼 계정의 일부일 수 있는 이름이면 계정과 그 이름."""
    s = normalize_label(label)
    return (_PARTS[s], s) if s in _PARTS else None


def label_part(label: str) -> str:
    """'매출액(내수)'의 '내수'처럼 계정의 일부나 다른 뜻을 가리키는 괄호 안의 말. 없으면 빈 글.

    괄호를 무시하고 읽으면 내수 매출이나 증가율이 회사 전체의 매출액이 된다.
    """
    s = normalize_label(label)
    if s in _ALIAS_INDEX:
        return ""
    account = match_account(label)
    for word in re.findall(r"[(\[](.*?)[)\]]", s):
        same = _ALIAS_INDEX.get(word) == account or word in _WHOLE_OF.get(account or "", ())
        if word and not same and not _WHOLE.fullmatch(word):
            return str(word)
    return ""


def join_signs(text: str) -> str:
    """'△ 50', '( 120 )'의 띄어쓰기를 없애고 '(-)50', '∆50', '–50'을 같은 음수 표시로 바꾼다.

    홀로 쓴 '-'는 0이므로 붙이지 않는다.
    """
    text = _BRACKET_SIGN.sub("-", _LONG_DASH.sub("-", text.translate(_NEGATIVE)))
    text = re.sub(r"([△▲(])\s+(?=[△▲\d])", r"\1", text)
    return re.sub(r"(?<=\d)\s+\)", ")", text)


def parse_number(token: str) -> float | None:
    t = join_signs(token.strip().replace("（", "(").replace("）", ")"))
    if t in {"-", "−", "–", "—", "―"}:
        return 0.0
    t = _FOOTNOTE.sub("", t)
    m = _NUMBER.match(t)
    written = (m["in"] or m["out"]) if m else ""
    if not _DIGITS.fullmatch(written) or _CUT.match(written):
        return None
    negative = t.startswith(("(", "△", "▲", "-", "−"))
    digits = re.sub(r"[^\d.]", "", t)
    value = float(digits)
    return -value if negative else value


def with_particle(word: str, closed: str, opened: str) -> str:
    """받침이 있으면 closed, 없으면 opened를 붙인 말: '매출원가를', '영업이익을'."""
    last = ord(word[-1]) - ord("가")
    return word + (closed if 0 <= last < 11172 and last % 28 else opened)


def plain(value: float) -> str:
    """경고에 적을 금액: 1.523e+10이 아니라 15,230,000,000."""
    return f"{value:,.4f}".rstrip("0").rstrip(".")
