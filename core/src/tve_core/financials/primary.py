"""재무제표 본표의 값을 주석 표의 값보다 앞세운다.

감사보고서의 주석에는 '매출원가 72,966'처럼 본표와 같은 이름의 행이 많다. 퇴직급여나 감가상각비
가운데 매출원가에 들어간 몫이지 회사의 매출원가가 아니다. 매출액과 이익이 함께 적힌 표를
손익계산서로, 자산과 부채의 합계가 함께 적힌 표를 재무상태표로 보고, 거기에 있는 항목은
거기서 읽는다.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from itertools import pairwise

from .accounts import ACCOUNT_LABELS, plain, with_particle
from .captions import statement_title, without_number
from .periods import Period
from .state import Row, Source
from .titles import is_table_name
from .units import strip_unit

COST_DOUBT = "비용을 빼는 금액의 표시(괄호나 △)로 적은 것으로 보고 양수로 읽었습니다. 확인하세요"
INCOME = frozenset({"revenue", "cogs", "gross_profit", "sga", "operating_income", "net_income"})
_BALANCE = frozenset(
    {
        "current_assets",
        "total_assets",
        "current_liabilities",
        "total_liabilities",
        "total_equity",
    }
)
_PARTS = frozenset({"receivables", "inventories", "payables"})  # 주석에서 나누어 적는 잔액
_SPREAD = frozenset({"depreciation", "amortization", "interest_expense"})
_ROUNDING = 3  # 단위를 줄이며 반올림해 생기는 차이
_LONG = 15  # 표가 이만큼 있으면 주석이 달린 감사보고서나 사업보고서로 본다
_LEAST = 3  # 이만큼의 항목이 함께 있어야 본표로 본다


def ranked(
    rows: Sequence[Row], sources: Sequence[Source], name: Callable[[Period], str]
) -> tuple[list[Row], set[int], list[str]]:
    """본표의 행을 앞에 놓은 목록, 본표의 번호, 알릴 말.

    손익계산서에 없는 항목이 다른 표에만 있으면 일부 금액일 수 있어 버린다.
    """
    seen: dict[int, set[str]] = defaultdict(set)
    for r in rows:
        if r.source >= 0:
            seen[r.source].add(r.account)
    income = {n for n, a in seen.items() if "revenue" in a and len(a & INCOME) >= _LEAST}
    for before, n in pairwise(sorted(seen)):  # 다음 쪽으로 이어진 손익계산서
        joined = before in income and _goes_on(sources[before], sources[n])
        if joined and not seen[n] & seen[before]:
            income.add(n)
    balance = {n for n, a in seen.items() if len(a & _BALANCE) >= 2 and n not in income}
    covered = {name(r.period) for r in rows if r.source in income}
    kept: list[Row] = []
    left: dict[str, str] = {}
    held = {(r.account, name(r.period)) for r in rows if r.source in income}
    for r in rows:
        key = (r.account, name(r.period))
        partial = r.account in INCOME and r.source not in income and key[1] in covered
        if partial and key not in held:
            left.setdefault(r.account, r.block.text[:50])
        else:
            kept.append(r)
    notes = [
        f"손익계산서에서 {with_particle(ACCOUNT_LABELS[account], '을', '를')} 찾지 못했습니다. "
        f"다른 표의 '{text}' 행은 일부 금액일 수 있어 쓰지 않았습니다. 원문을 보고 직접 입력하세요"
        for account, text in left.items()
    ]

    annotated = len(sources) >= _LONG

    def order(r: Row) -> tuple[int, int, bool]:
        if r.account in _SPREAD:  # 본표의 상각비도 판매비와관리비에 든 몫일 수 있다
            share = not r.value or _is_share(sources, r)
            return (0 if _by_nature(sources, r) else 2 if share else 1), 0, bool(r.doubt)
        rest = r.source not in (income if r.account in INCOME else balance)
        # 긴 문서에는 부문별 표도 있다. 항목이 가장 많이 적힌 표를 회사 전체의 본표로 본다
        return int(rest), -len(seen[r.source]) if annotated and not rest else 0, bool(r.doubt)

    return sorted(kept, key=order), income | balance, notes


def signs_checked(rows: Sequence[Row], name: Callable[[Period], str]) -> set[tuple[int, str]]:
    """'매출원가 (536,054)'를 양수로 읽어야 이익이 맞는 (표, 계정). 부호를 더 물을 까닭이 없다."""
    tables: dict[tuple[int, str], dict[str, float]] = defaultdict(dict)
    for r in rows:
        tables[r.source, name(r.period)].setdefault(r.account, r.value)
    sure: dict[tuple[int, str], bool] = {}
    for (source, _), found in tables.items():
        for total, whole, part in (
            ("gross_profit", "revenue", "cogs"),
            ("operating_income", "gross_profit", "sga"),
        ):
            if {total, whole, part} <= found.keys():
                right = abs(found[whole] - found[part] - found[total]) <= 2
                sure[source, part] = sure.get((source, part), True) and right
    return {key for key, right in sure.items() if right}


def sums_wrong(
    rows: Sequence[Row], sources: Sequence[Source], name: Callable[[Period], str]
) -> list[str]:
    """같은 표에서 '매출액 - 매출원가 = 매출총이익'처럼 맞아야 할 합이 맞지 않으면 알릴 말.

    잘못 읽었거나 원문에 오타가 있는 경우다.
    """
    tables: dict[tuple[int, str], dict[str, Row]] = defaultdict(dict)
    for r in rows:
        if r.source >= 0:
            tables[r.source, name(r.period)].setdefault(r.account, r)
    told = []
    for (_, period), found in tables.items():
        for total, first, sign, second in (
            ("gross_profit", "revenue", -1, "cogs"),
            ("total_assets", "total_liabilities", 1, "total_equity"),
        ):
            if not {total, first, second} <= found.keys():
                continue
            t, a, b = (found[k] for k in (total, first, second))
            worked = a.value + sign * b.value
            if abs(worked - t.value) > max(_ROUNDING, abs(a.value) * 1e-5):
                one, two, sum_of = (ACCOUNT_LABELS[k] for k in (first, second, total))
                verb = "에서" if sign < 0 else "에"
                told.append(
                    f"{period} {one} {plain(a.value)}{verb} {two} {plain(b.value)}"
                    f"{'만큼 빼면' if sign < 0 else '만큼 더하면'} {plain(worked)}인데 "
                    f"{with_particle(sum_of, '은', '는')} {plain(t.value)}입니다. 잘못 읽었거나 "
                    "원문에 오타가 있을 수 있으니 원문과 비교하세요"
                )
    return told


def _goes_on(before: Source, after: Source) -> bool:
    """같은 재무제표 이름, 기간 제목, 단위 아래에 이어진 표인가."""
    if after.rival or not before.where:
        return False
    for line in after.caption:  # '재무현황'처럼 다른 이름이 적혀 있으면 새로 시작한 표다
        named = is_table_name(without_number(strip_unit(line)))
        if named and statement_title(line) != before.where:
            return False
    return (before.where, before.heading, before.unit) == (after.where, after.heading, after.unit)


def _by_nature(sources: Sequence[Source], r: Row) -> bool:
    """'비용의 성격별 분류'나 현금흐름의 조정 표인가. 판매비와관리비에 든 몫이 아니라 회사 전체의
    상각비가 적힌다."""
    if r.source < 0:
        return False
    return any(re.search(r"성격별|현금\s?흐름", t) for t in sources[r.source].caption)


def _is_share(sources: Sequence[Source], r: Row) -> bool:
    """'감가상각비, 판관비'나 '판매비와관리비' 명세처럼 비용의 일부에 든 상각비인가."""
    above = sources[r.source].caption if r.source >= 0 else ()
    return any(re.search(r"판관비|판매비\s?[와및]", t) for t in (r.label, *above))


def without_notes(
    rows: Sequence[Row], sources: Sequence[Source], main: set[int], name: Callable[[Period], str]
) -> tuple[list[Row], list[str]] | None:
    """주석이 달린 긴 문서에서 본표와 그 기간의 값만 남긴 행과 알릴 말. 그런 문서가 아니면 None."""
    whole = [{r.account for r in rows if r.source == n and r.period.year} for n in main]
    if len(sources) < _LONG or not any("revenue" in a for a in whole):
        return None
    if not any(a & _BALANCE and "revenue" not in a for a in whole):
        return None
    covered = {name(r.period) for r in rows if r.source in main}
    held = {(r.account, name(r.period)) for r in rows if r.source in main}
    kept: list[Row] = []
    costs: dict[tuple[str, str], list[Row]] = defaultdict(list)
    years: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        key = (r.account, name(r.period))
        if r.account in _SPREAD:
            if key[1] in covered:
                costs[key].append(r)
        elif r.source in main or (key[1] in covered and key not in held):
            kept.append(r)
    for (account, period), found in costs.items():
        whole_cost = [r for r in found if r.value and _by_nature(sources, r)]
        chosen = max(whole_cost or found, key=_won)
        kept.append(chosen)
        unsure = len({_won(r) for r in found}) > 1 or _is_share(sources, chosen)
        if account != "interest_expense" and not whole_cost and unsure:
            years.setdefault((account, chosen.block.text[:50]), []).append(period)
    notes = [
        f"{', '.join(named)} {ACCOUNT_LABELS[account]}: 회사 전체의 금액을 적은 표를 찾지 못해 "
        f"'{text}' 행을 썼습니다. 판매비와관리비에 든 몫만일 수 있으니 현금흐름표나 비용의 성격별 "
        "분류와 비교하세요"
        for (account, text), named in years.items()
    ]
    return kept, notes


def _won(r: Row) -> float:
    return abs(r.value) * (r.unit.won_multiplier if r.unit else 1)


def is_part(account: str, first: int | None, other: int | None, main: set[int]) -> bool:
    """본표의 값과 주석의 값이 다른 것인가. 주석에는 일부만 적는 일이 흔해 따로 알리지 않는다."""
    if account in _PARTS and first in main and first == other:
        return True  # 유동자산의 매출채권 다음에 나온 비유동자산의 장기 매출채권
    counted = account in INCOME or account in _BALANCE or account in _PARTS
    return counted and first in main and other not in main
