"""숫자와 떨어져 적힌 '-'가 0인지 음수 표시인지 가린다.

엑셀의 회계 형식은 '-'를 칸의 왼쪽 끝에 두므로, 테두리 없는 PDF에서는 손실이 '영업이익 - 59,000'으로
읽힌다. 0을 '-'로 적는 표도 많아서, 열의 수와 증감이 맞는 쪽을 고르고 정하지 못하면 알린다.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from itertools import pairwise, product

from .accounts import parse_number
from .columns import PERCENT, Fit

_MOST = 6  # 한 행에서 살펴볼 '-'의 수
_UNCLEAR = "숫자와 떨어져 적힌 '-'가 0인지 음수 표시인지 알 수 없어"
_ZERO_DOUBT = (
    "숫자와 떨어져 적힌 '-'를 금액 0으로 읽었습니다. 바로 뒤 숫자의 음수 표시이면 부호와 기간이 "
    "틀리니 원문과 비교하세요"
)


def _joined(tokens: Sequence[str]) -> list[list[str]]:
    """'-'를 뒤 숫자에 붙인 모든 경우. 첫 번째는 하나도 붙이지 않은 것이다."""
    at = [
        n
        for n, (t, after) in enumerate(pairwise(tokens))
        if t == "-" and after[:1].isdigit() and (PERCENT.match(after) or parse_number(after))
    ]
    out: list[list[str]] = []
    for choice in product((False, True), repeat=len(at)) if len(at) <= _MOST else ():
        glued = {n for n, join in zip(at, choice, strict=True) if join}
        out.append(
            [f"-{t}" if n - 1 in glued else t for n, t in enumerate(tokens) if n not in glued]
        )
    return out or [list(tokens)]


def fit_signs(
    tokens: Sequence[str],
    fit: Callable[[Sequence[str]], Fit | str],
    widths: set[int],
    *,
    signed: bool,
) -> tuple[Fit | str, Sequence[str]]:
    """'-'를 읽는 여러 방법 가운데 열에 맞는 것과 그때의 토큰.

    widths는 칸이 모두 찬 행에 있을 숫자의 수다. signed는 음수가 흔한 계정(이익)이라는 뜻이다.
    비용은 0으로 읽어 맞지 않을 때만 붙여 본다.
    """
    variants = _joined(tokens)
    plain = fit(tokens)
    if len(variants) == 1:
        return plain, tokens
    zero = isinstance(plain, Fit) and not plain.paired
    if zero and not signed:
        return plain, tokens
    found = [(r, v) for v in variants[1:] if isinstance(r := fit(v), Fit) and not r.paired]
    if not signed:  # 비용의 어느 해에만 음수 표시가 붙지는 않는다
        found = [f for f in found if len({(v or 0) < 0 for _, v in f[0].amounts}) == 1]
    if isinstance(plain, Fit) and plain.sure and len(tokens) > max(widths):
        # 제목에 없는 증감액 열이 있다고 보아야 0이 되는데, 붙이면 제목의 열과 수가 맞는다
        if any(len(v) in widths for v in variants[1:]):
            return _UNCLEAR, tokens
        return plain, tokens
    if zero and isinstance(plain, Fit) and len(tokens) <= max(widths):
        found.insert(0, (plain, list(tokens)))
    full = [f for f in found if len(f[1]) in widths]
    alike = [list(tokens), variants[-1]]  # 한 행 안에서는 모두 0이거나 모두 음수 표시인 것이 먼저다
    tiers = [
        [f for f in full if f[1] in alike],
        [f for f in found if f[0].sure and f[1] == variants[-1]],
        full,
        [f for f in found if f[0].sure],
        found,
    ]
    for some in tiers:
        if not some:
            continue
        if any(r.amounts != some[0][0].amounts for r, _ in some):
            break
        best, used = some[0]
        left = any(t == "-" and n[:1].isdigit() for t, n in pairwise(used))
        # 증감이 맞아도 모두 음수 표시로 보면 해의 수와 맞는 행은 어느 쪽인지 알 수 없다
        both = len(variants[-1]) == len(best.amounts)
        if left and (both or not (best.sure and used == list(tokens))):
            best = replace(best, doubt=best.doubt or _ZERO_DOUBT)
        return best, used
    return (_UNCLEAR if signed else plain), tokens


def by_count(tokens: Sequence[str], count: int) -> Sequence[str]:
    """기간을 모르는 표에서 앞 행과 숫자의 수가 같아지도록 '-'를 붙인 토큰."""
    same = [v for v in _joined(tokens) if len(v) == count]
    return same[0] if len(tokens) != count and len(same) == 1 else tokens
