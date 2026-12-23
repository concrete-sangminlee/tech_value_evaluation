"""Phase X: 날짜와 화면의 시각은 한국 시각이다. 서버 시간대(UTC)를 따르지 않는다."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from tve_core import clock
from tve_core.reports.models import ReportDraft, Signature
from tve_core.reports.render import signature_rows


def test_kst_conversion() -> None:
    late = datetime(2026, 12, 31, 16, 0, tzinfo=UTC)
    assert clock.kst(late) == "2027-01-01 01:00"
    assert clock.kst(late.replace(tzinfo=None), "%Y-%m-%d") == "2027-01-01"  # SQLite
    assert clock.kst(late.isoformat()) == "2027-01-01 01:00"
    assert clock.kst(None) == ""


def test_today_is_korean_date(monkeypatch: pytest.MonkeyPatch) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return datetime(2026, 12, 22, 20, 0, tzinfo=UTC).astimezone(tz)  # type: ignore[arg-type]

    monkeypatch.setattr(clock, "datetime", Frozen)
    assert clock.today() == date(2026, 12, 23)


def test_issued_report_carries_korean_dates() -> None:
    at = datetime(2026, 12, 31, 16, 0, tzinfo=UTC)
    draft = ReportDraft.model_construct(
        status="issued",
        issued_at=at,
        signatures=[Signature(role="평가자", name="가상", username="kim", at=at)],
    )
    assert [row[2] for row in signature_rows(draft)] == ["2027-01-01", "2027-01-01"]
