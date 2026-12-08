"""품질관리 점검표 옆에 보여 줄 자동 점검 참고 (판단은 검토자가 한다)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tve_engine.models import ValuationResult

from ..engagement import Engagement
from ..reports.placeholders import methods_text
from ..reports.qa import QaReport
from .forms import SHEETS, get_path


def _sheet_hints(draft: Mapping[str, Any], notes: Mapping[str, Any]) -> list[str]:
    """점수를 매겼는데 근거 메모가 없는 소항목 (실무가이드 <표 8> '평점 근기 여부')."""
    out = []
    for sheet in SHEETS.values():
        scored: list[int] = []
        for path, start, end in sheet.paths:
            values = get_path(draft, path)
            if isinstance(values, list) and values:
                scored += list(range(start, min(end, start + len(values))))
        if not scored:
            continue
        memos = notes.get(sheet.id) or {}
        missing = [i for i in scored if not str(memos.get(str(i), "")).strip()]
        if missing:
            out.append(f"{sheet.title}: 근거 메모 없는 항목 {len(missing)}/{len(scored)}개")
    return out


def quality_hints(
    qa: QaReport | None,
    engagement: Engagement,
    draft: Mapping[str, Any],
    notes: Mapping[str, Any],
    result: ValuationResult | None,
) -> dict[str, list[str]]:
    hints: dict[str, list[str]] = {}
    missing = engagement.missing()
    if missing:
        hints["B1"] = ["평가 기본사항 빈 항목: " + ", ".join(label for _, _, label in missing)]
    if qa is not None:
        req = [i.message for i in qa.issues if i.code.startswith("REQ_")]
        if req:
            hints["B2"] = req[:6]
        no_evidence = [i for i in qa.issues if i.code == "MISSING_EVIDENCE"]
        low = [i.message for i in qa.issues if i.code == "LOW_RELIABILITY"]
        b3 = []
        if no_evidence:
            b3.append(f"근거가 없는 문장 {len(no_evidence)}개")
        b3 += low
        if b3:
            hints["B3"] = b3
        hints["B4"] = [f"QA 오류 {len(qa.errors)} · 경고 {len(qa.warnings)}"]
        conservatism = [i.message for i in qa.issues if i.code == "CONSERVATISM"]
        if conservatism:
            hints["V2"] = conservatism
    sheets = _sheet_hints(draft, notes)
    if sheets:
        hints["A7"] = sheets
    if result is not None:
        rationale = engagement.method_rationale or "(선택 사유 미기재)"
        hints["V1"] = [f"적용: {methods_text(result)} · 사유: {rationale[:200]}"]
        if result.warnings:
            hints["V4"] = [f"계산 엔진 경고 {len(result.warnings)}건: {result.warnings[0][:160]}"]
    return hints
