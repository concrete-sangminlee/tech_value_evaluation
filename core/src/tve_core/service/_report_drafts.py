"""저장된 보고서 초안을 읽는 규칙과, 동시에 고칠 때 덮어쓰지 않게 하는 규칙."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tve_engine import ValuationInput
from tve_engine.models import ValuationResult

from ..reports import ReportDraft
from ..reports.builder import stale_evidence_section
from ..reports.qa import QaReport, Severity
from ._common import StateError, T


@dataclass
class ReportView:
    """보고서 화면·파일에 쓰는 것: 초안과 그 초안을 만든 산정."""

    draft: ReportDraft
    qa: QaReport
    inp: ValuationInput
    result: ValuationResult
    valued_at: datetime
    outdated: bool  # 초안을 만든 뒤 입력이나 산정이 바뀌었다

    @property
    def notices(self) -> list[str]:
        """초안을 만들 때 생긴 알림 가운데 화면에 보일 것.

        빈 섹션 알림은 평가자가 문장을 쓴 뒤에도 남아 있으므로 뺀다. 지금 비어 있는 섹션은 QA가
        알린다. 저장된 알림은 검토 서명이 가리키는 내용의 일부라 지우지 않는다.
        """
        return [w for w in self.draft.warnings if not w.endswith(EMPTY_SECTION_NOTICE)]


EMPTY_SECTION_NOTICE = "비어 있습니다 (평가자 작성 필요)"

# 고치기 시작할 때 읽은 초안: 보고서 행 번호와 저장된 내용 그대로
Base = tuple[int, dict[str, Any]]


class DraftChangedError(StateError):
    """고치는 사이 다른 사람이 같은 초안을 먼저 저장했다."""


def _load_draft(data: dict[str, Any]) -> ReportDraft:
    draft = ReportDraft.model_validate(data)
    if draft.status != "issued":
        draft.make_ids_unique()
    return draft


def _check_evidence_table(draft: ReportDraft, qa: QaReport) -> None:
    stale = stale_evidence_section(draft)
    if stale is not None and "EVIDENCE_TABLE_MISMATCH" not in qa.codes():
        qa.add(
            Severity.ERROR,
            "EVIDENCE_TABLE_MISMATCH",
            "부록 근거 목록이 본문의 근거 번호와 다릅니다. 보고서 초안을 다시 만드세요",
            stale,
        )


def _stored_qa(draft: ReportDraft, data: dict[str, Any]) -> QaReport:
    """저장된 QA. 근거 목록 검사가 없던 때 만든 초안이면 그 검사를 더한다 (발행본은 그대로)."""
    qa = QaReport.model_validate(data)
    if draft.status != "issued":
        _check_evidence_table(draft, qa)
    return qa


def _qa_note(qa: QaReport) -> str:
    return f"오류 {len(qa.errors)} · 경고 {len(qa.warnings)}"


def _retry(change: Callable[[], T]) -> T:
    """초안에 자동으로 반영하는 일은 다른 사람이 그사이 고쳤으면 새 초안에 다시 한다."""
    for _ in range(4):
        with suppress(DraftChangedError):
            return change()
    return change()
