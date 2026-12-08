"""한국어 조사 고르기: 앞말의 받침에 따라 을/를, 은/는, 와/과, 으로/로를 정한다.

숫자는 읽는 소리로 판단한다 (1 일, 3 삼, 6 육, 7 칠, 8 팔, 0 영은 받침이 있다). 퍼센트(%)는
"퍼센트"로 읽어 받침이 없다. 괄호로 끝나면 괄호 앞 말에 붙인다.
"""

from __future__ import annotations

import re

PAIRS = {
    "을": ("을", "를"),
    "를": ("을", "를"),
    "은": ("은", "는"),
    "는": ("은", "는"),
    "과": ("과", "와"),
    "와": ("과", "와"),
    "으로": ("으로", "로"),
    "로": ("으로", "로"),
}
_DIGIT_FINAL = {"0": 21, "1": 8, "2": 0, "3": 16, "4": 0, "5": 0, "6": 1, "7": 8, "8": 8, "9": 0}
RIEUL = 8


def _final(word: str) -> int | None:
    """마지막 글자의 받침 번호 (0: 없음, 8: ㄹ). 알 수 없으면 None."""
    text = word.rstrip()
    while text.endswith(")"):
        depth, i = 0, len(text) - 1
        for i in range(len(text) - 1, -1, -1):
            depth += {")": 1, "(": -1}.get(text[i], 0)
            if depth == 0:
                break
        text = text[:i].rstrip()
    if not text:
        return None
    ch = text[-1]
    if "가" <= ch <= "힣":
        return (ord(ch) - 0xAC00) % 28
    if ch in _DIGIT_FINAL:
        return _DIGIT_FINAL[ch]
    if ch in "%배":
        return 0
    return None


def particle(word: str, given: str) -> str:
    """word 뒤에 올 조사를 고른다 (given은 어느 쪽 형태든 좋다)."""
    with_final, without = PAIRS[given]
    final = _final(word)
    if final is None:
        return given
    if with_final == "으로":
        return "로" if final in (0, RIEUL) else "으로"
    return without if final == 0 else with_final


def attach(word: str, given: str) -> str:
    return word + particle(word, given)


# 자리표시자 바로 뒤 조사 (뒤가 글자로 이어지지 않을 때만: "로열티"의 "로"는 건드리지 않는다)
FOLLOWING = re.compile(r"^(으로|로|을|를|은|는|와|과)(?![가-힣])")
