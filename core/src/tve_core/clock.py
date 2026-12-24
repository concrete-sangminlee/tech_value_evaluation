"""한국 시각. DB와 로그에는 UTC로 저장하고, 날짜를 정하거나 화면·보고서에 보일 때만 바꾼다.

서버와 컨테이너의 시간대는 보통 UTC라 ``date.today()``를 쓰면 한국 시각 오전 9시 전에 어제가 된다.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9), "KST")


def today() -> date:
    return datetime.now(KST).date()


def to_kst(value: datetime | str) -> datetime:
    """시간대가 없는 값(SQLite, 옛 기록)은 UTC로 본다."""
    at = datetime.fromisoformat(value) if isinstance(value, str) else value
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(KST)


def kst(value: datetime | str | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return to_kst(value).strftime(fmt) if value else ""
