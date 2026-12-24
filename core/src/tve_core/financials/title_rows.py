"""행을 가려 읽기 전에 표의 제목만 적힌 행을 한 가지 모양으로 고친다.

'경쟁사 현황 |  | (단위: 천원)', '재무현황 - 추정', '재무현황(25.09)', '경쟁사 현황 1'은 값이 '-'나
숫자인 행이 아니라 표의 제목이다. 제목으로 읽지 못하면 그 안에 적힌 표시가 조용히 사라진다.
"""

from __future__ import annotations

import re

from ..documents.models import Block
from ..evidence.verify import normalize
from .accounts import match_account, parse_number
from .captions import SENTENCE, read_caption, statement_title, without_number
from .lines import as_period
from .periods import is_lead_word
from .spelling import CIRCLED
from .units import find_unit, strip_unit
from .vocabulary import is_plain_title

# 이름과 덧붙인 말 사이의 줄표. '1월 1일 - 9월 30일'의 줄표는 기간의 범위다
_DASH = re.compile(r"\s+[-‐‑–—―−]\s+(?!\d)|(?<![\d일월년.])\s+[-‐‑–—―−]\s+(?=\d)")
_WON = re.compile(r"(?:천|백만|만|억)?원$")
_MONTH = r"(0?[1-9]|1[0-2])"
_SHORT_DATE = re.compile(
    rf"\(\s*'?(2\d)\s*[./]\s*{_MONTH}(?:\s*[./]\s*(\d{{1,2}}))?\s*\.?\s*(말|기준|현재)?\s*\)"
)
_LAST_DATE = re.compile(rf"(?:\(\s*|\s)20(2\d)\s*[./]\s*{_MONTH}()()\.?\s*\)?$")
_FIRST_DATE = re.compile(
    rf"^((?:[^\w\s(\[]+\s+|[(\[]?(?:\d{{1,2}}|[가-하])[.)\]]\s+|[ᄀ-ᄒㄱ-ㅎ]\s+)*)'?(?:20)?(2\d)\.{_MONTH}(?=\s+[가-힣])"
)
# '- 2025년 상반기 실적', '① 2025년 손익계산서'의 줄표와 번호는 금액이 아니다
_BEFORE_YEAR = re.compile(rf"^\s*(?:[-‐‑–—―−\xad]\s+|{CIRCLED.pattern}\s*)(?=['’]?\d)")
_LAST_YEAR = re.compile(r"(\(\s*|\s)(20\d{2})(?:\s*([~∼〜\-])\s*(20\d{2}))?(\s*\))?$")
# '가나다(주) 재무제표'처럼 모르는 말로 시작해도 제목임을 아는 끝말
_NAME_END = re.compile(
    r"(?:재무\s?(?:제표|현황|상태표?|정보|자료)|손익\s?(?:현황|계산서)|경영\s?(?:실적|성과))$"
)
# '※ 별첨: 재무제표'는 각주가 아니라 붙인 표의 제목이다
_STARRED = re.compile(r"※\s*(?=(?:붙임|별첨|첨부|부록|참고\s?자료|당사|자사|신청\s?기업)[\s:：\d])")
_SOURCE = re.compile(r"\W*(?:자료|출처|주)\s*\d*\s*[:：)]")  # '자료: 국세청 2025'
_LAST_NUMBER = re.compile(r"(?:\s*[①-⑳]|\s+[\-–—]|\s+(?:[1-9]|\([1-9]\)))$")


def title_row(row: Block) -> Block:
    """제목만 적힌 행이면 고친 행. 단위가 다른 칸에 있으면 제목 뒤에 붙여 한 칸으로 만든다."""
    if row.cells is None:
        text = normalize(row.text)
        title = _plain(_bulleted(row.text))
        return row if title == text else row.model_copy(update={"text": title})
    filled = list(dict.fromkeys(_bulleted(c) for c in row.cells if c.strip()))
    units = [c for c in filled if find_unit(c) and not strip_unit(c).strip("()[] ")]
    names = [c for c in filled if c not in units]
    if len(names) != 1 or len(units) > 1:
        return row
    (name,) = names
    title = _plain(name)
    if not units and title in {normalize(c) for c in row.cells}:
        return row
    if units and not _takes_unit(name, units[0], first=_bulleted(row.cells[0]) == name):
        return row
    text = " ".join([title, *units])
    return row.model_copy(update={"text": text, "cells": (text, *[""] * (len(row.cells) - 1))})


def _bulleted(text: str) -> str:
    """해로 시작하는 제목 앞의 '-'와 '①'을 다른 글머리표와 같은 '·'로 바꾼 글."""
    m = _BEFORE_YEAR.match(text)
    rest = normalize(text[m.end() :]) if m else ""
    words = rest.split()[1:]
    if not _is_title(rest) or any(parse_number(_WON.sub("", w)) is not None for w in words):
        return normalize(text)
    return f"· {rest}"


def _takes_unit(name: str, unit: str, *, first: bool) -> bool:
    """'구분 | (단위: 천원)', '2025년 | (천원)'처럼 열 제목이거나 금액이 빈 행이 아닌가."""
    if parse_number(name) is not None or is_lead_word(name) or match_account(name):
        return False
    if as_period(name) is not None:
        return first
    mark = find_unit(unit)
    return _is_title(name) or (mark is not None and not mark.alone)


def _is_title(name: str) -> bool:
    """재무 표의 이름이나 '경쟁사 현황'처럼 새 표를 여는 이름인가. 계정과 본문, 비율은 아니다."""
    bare = without_number(name)
    if not bare or _SOURCE.match(name):
        return False
    if match_account(bare) or SENTENCE.search(bare) or is_lead_word(bare.split()[0]):
        return False
    found = read_caption(bare)
    named = _NAME_END.search(bare) or statement_title(bare) is not None
    return bool(found.title or is_plain_title(bare) or named) and not found.rates


def _plain(text: str) -> str:
    """제목에 붙은 줄표, 짧은 날짜, 끝의 번호를 풀어 적은 글. 제목이 아니면 그대로 둔다."""
    mark = find_unit(text)
    if mark is None:
        return _plain_name(text)
    start, end = mark.start, mark.end
    if text[start - 1 : start] in ("(", "[") and text[end : end + 1] in (")", "]"):
        start, end = start - 1, end + 1
    head, tail = text[:start].strip(), text[end:].strip()
    if tail or not head or strip_unit(text[start:end]).strip("()[] "):
        return text
    name = _plain_name(head)
    return text if name == head else f"{name} {text[start:end]}"


def _plain_name(text: str) -> str:
    text = _STARRED.sub("", text) if _NAME_END.search(text) else text
    out = _FIRST_DATE.sub(_written, text)
    if out != text and not _is_title(out):
        out = text
    m = _DASH.search(out)
    if m and _is_title(out[: m.start()]) and _is_words(out[m.end() :]):
        out = f"{out[: m.start()].rstrip()} : {_DASH.sub(' : ', out[m.end() :])}"
    for pattern in (_SHORT_DATE, _LAST_DATE):
        m = pattern.search(out)
        if m and _takes_date(f"{out[: m.start()]} {out[m.end() :]}"):
            out = f"{out[: m.start()].rstrip()} ({_written(m)}){out[m.end() :]}"
    m = _LAST_YEAR.search(out)
    if m and bool(m[1].strip()) == bool(m[5]) and _takes_date(out[: m.start()]):
        years = f"{m[2]}년" + (f"~{m[4]}년" if m[4] else "")
        out = f"{out[: m.start()].rstrip()} ({years})"
    m = _LAST_NUMBER.search(out)
    if m and _opens_table(out[: m.start()]):
        out = out[: m.start()].rstrip()
    return out


def _takes_date(name: str) -> bool:
    """다른 날짜가 없는 제목인가. '손익 2025 2024'의 숫자는 열마다의 해다."""
    return _is_title(name) and not re.search(r"\d{4}|\d\s*[./년월]", without_number(name))


def _opens_table(name: str) -> bool:
    bare = without_number(name)
    return _is_title(name) and (read_caption(bare).title or statement_title(bare) is not None)


def _is_words(text: str) -> bool:
    """줄표 뒤가 금액이 아니라 이름이나 기간인가."""
    words = text.split()
    numbers = [w for w in words if parse_number(w) is not None and not re.match(r"20\d{2}", w)]
    return bool(re.search(r"[가-힣A-Za-z]|20\d{2}", text)) and not numbers


def _written(m: re.Match[str]) -> str:
    """'25.09' → '2025년 9월', '25.09.30 기준' → '2025년 9월 30일 기준'."""
    if m.re is _FIRST_DATE:
        return f"{m[1]}20{m[2]}년 {int(m[3])}월"
    day = f" {int(m[3])}일" if m[3] else ""
    return f"20{m[1]}년 {int(m[2])}월{day}" + (f" {m[4]}" if m[4] else "")
