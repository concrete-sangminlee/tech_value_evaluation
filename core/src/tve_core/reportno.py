"""보고서 번호 체계 (Phase K K1).

기관마다 보고서 번호 매기는 방식이 다르다 (예: "기평-2026-0012", "IP2026-012-01"). 관리자가
자리표시자로 번호 형식을 정하고, 발행할 때 번호를 매긴다.

자리표시자 (`{이름}` 또는 자릿수를 붙인 `{이름:4}`):

| 이름 | 뜻 |
|---|---|
| YYYY, YY | 발행 연도 (한국 시간) |
| MM | 발행 월 |
| SEQ | 일련번호. 형식에 연도가 있으면 해마다 1부터, 없으면 계속 이어진다 |
| ID | 프로젝트 고유 번호 앞 6자 (대문자) |
| REV | 판 (개정 1판, 2판…) |
| PURPOSE | 평가 목적 약어 (IP 담보 IP, 기술이전 TT, 현물출자 IK) |

같은 번호가 두 번 나오지 않도록 형식에는 SEQ나 ID가 꼭 있어야 한다. 개정판도 새 번호를 받는다
(REV를 넣으면 몇 판인지 번호에 드러난다). 개정판이 이전 번호를 이어받는 기관 관행은 [확인].
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9), "KST")

DEFAULT_FORMAT = "TVE-{YYYY}-{ID}-{REV:2}"
MAX_LENGTH = 64
MAX_WIDTH = 8
TOKENS = ("YYYY", "YY", "MM", "SEQ", "ID", "REV", "PURPOSE")
TOKEN_HELP = {
    "YYYY": "발행 연도 4자리 (YY는 2자리)",
    "MM": "발행 월",
    "SEQ": "일련번호 (연도가 있으면 해마다 1부터). {SEQ:4} → 0012",
    "ID": "프로젝트 고유 번호 앞 6자",
    "REV": "판 (개정 1판 → 1). {REV:2} → 01",
    "PURPOSE": "평가 목적 (IP 담보 IP, 기술이전 TT, 현물출자 IK)",
}
PURPOSE_CODES = {"ip_collateral": "IP", "tech_transfer": "TT", "in_kind_contribution": "IK"}

_FIELD = re.compile(r"\{([^{}]*)\}")
_SPEC = re.compile(r"^([A-Z]+)(?::(\d{1,2}))?$")
# 자리표시자 밖 글자: 한글·영문·숫자·공백과 몇 가지 구분 기호 (파일명·DOCX에 안전한 것)
_LITERAL = re.compile(r"^[0-9A-Za-z가-힣 _\-./()·]*$")


def _fields(fmt: str) -> list[tuple[str, int]]:
    fields = []
    for raw in _FIELD.findall(fmt):
        m = _SPEC.match(raw.strip())
        if not m or m.group(1) not in TOKENS:
            raise ValueError(
                f"모르는 자리표시자입니다: {{{raw}}} (쓸 수 있는 것: {', '.join(TOKENS)})"
            )
        width = int(m.group(2) or 0)
        if width > MAX_WIDTH:
            raise ValueError(f"자릿수는 {MAX_WIDTH}까지입니다: {{{raw}}}")
        fields.append((m.group(1), width))
    return fields


def validate(fmt: str) -> str:
    """번호 형식을 검사하고 앞뒤 공백을 지운 형식을 돌려준다. 비우면 기본 형식."""
    fmt = (fmt or "").strip()
    if not fmt:
        return DEFAULT_FORMAT
    if len(fmt) > MAX_LENGTH:
        raise ValueError(f"보고서 번호 형식은 {MAX_LENGTH}자까지 적을 수 있습니다")
    names = {name for name, _ in _fields(fmt)}
    if not _LITERAL.match(_FIELD.sub("", fmt)):
        raise ValueError(
            "보고서 번호 형식에는 한글·영문·숫자·공백과 - _ . / ( ) · 만 쓸 수 있습니다"
        )
    if not names & {"SEQ", "ID"}:
        raise ValueError("같은 번호가 나오지 않도록 {SEQ}(일련번호)나 {ID}(프로젝트)를 넣으세요")
    return fmt


def uses_seq(fmt: str) -> bool:
    return any(name == "SEQ" for name, _ in _fields(fmt))


def seq_scope(fmt: str, issued_at: datetime) -> str:
    """일련번호를 세는 범위: 형식에 연도가 있으면 그해, 없으면 전체."""
    if any(name in ("YYYY", "YY") for name, _ in _fields(fmt)):
        return str(issued_at.astimezone(KST).year)
    return "all"


def render(
    fmt: str, *, issued_at: datetime, seq: int, project_id: str, revision: int, purpose: str
) -> str:
    local = issued_at.astimezone(KST)
    values = {
        "YYYY": f"{local.year:04d}",
        "YY": f"{local.year % 100:02d}",
        "MM": f"{local.month:02d}",
        "SEQ": str(seq),
        "ID": project_id.removeprefix("prj_")[:6].upper(),
        "REV": str(revision or 1),
        "PURPOSE": PURPOSE_CODES.get(purpose, purpose[:2].upper()),
    }

    def sub(m: re.Match[str]) -> str:
        spec = _SPEC.match(m.group(1).strip())
        assert spec is not None  # validate()를 거친 형식
        value = values[spec.group(1)]
        width = int(spec.group(2) or 0)
        return value.zfill(width) if value.isdigit() else value

    return _FIELD.sub(sub, fmt)


def example(fmt: str) -> str:
    """관리자 화면 미리보기 (가상의 2026년 12번째 발행, 개정 1판, IP 담보)."""
    return render(
        validate(fmt),
        issued_at=datetime(2026, 12, 16, 10, 0, tzinfo=KST),
        seq=12,
        project_id="prj_3fa2c1d0e9b8",
        revision=1,
        purpose="ip_collateral",
    )
