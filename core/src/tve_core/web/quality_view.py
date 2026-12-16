"""품질관리 점검표 옆에 보여 줄 자동 점검 참고 (판단은 검토자가 한다).

참고는 키(quality.HINTS)별로 만든다. 점검표 항목이 어느 키를 보여 줄지는 항목의 `hint`가 정한다
(기관 점검표는 `[자동:이름]`으로 적는다).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tve_engine.models import ValuationResult

from ..archive import AssumptionRange
from ..engagement import Engagement
from ..reports.placeholders import methods_text
from ..reports.qa import QaReport
from .form_spec import SHEETS
from .forms import get_path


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


def _fmt(value: float | None, unit: str) -> str:
    if value is None:
        return "—"
    return f"{value:.2f}년" if unit == "years" else f"{value * 100:.2f}%"


def similar_hints(ranges: list[AssumptionRange]) -> list[str]:
    """유사 과거 평가 대비 가정 범위 (J2). 범위 밖 항목을 먼저, 판정할 사례가 모자라면 그렇다고."""
    outside = [r for r in ranges if r.status == "outside"]
    inside = [r for r in ranges if r.status == "inside"]
    out = [
        f"유사 과거 평가 {r.cases}건 대비 범위 밖: {r.label} {_fmt(r.current, r.unit)} "
        f"(유사 {_fmt(r.low, r.unit)}~{_fmt(r.high, r.unit)}) — 차이의 까닭이 보고서에 있는지"
        for r in outside
    ]
    if inside:
        out.append("유사 과거 평가 범위 안: " + ", ".join(r.label for r in inside))
    if not out:
        out.append("유사 과거 평가가 3건 미만이라 가정 범위를 판정하지 않았습니다")
    return out


def quality_hints(
    qa: QaReport | None,
    engagement: Engagement,
    draft: Mapping[str, Any],
    notes: Mapping[str, Any],
    result: ValuationResult | None,
    similar: list[AssumptionRange] | None = None,
) -> dict[str, list[str]]:
    hints: dict[str, list[str]] = {}
    if similar:
        hints["similar"] = similar_hints(similar)
    missing = engagement.missing()
    if missing:
        labels = ", ".join(label for _, _, label in missing)
        hints["engagement"] = [f"평가 기본사항 빈 항목: {labels}"]
    if qa is not None:
        req = [i.message for i in qa.issues if i.code.startswith("REQ_")]
        if req:
            hints["required"] = req[:6]
        no_evidence = [i for i in qa.issues if i.code == "MISSING_EVIDENCE"]
        low = [i.message for i in qa.issues if i.code == "LOW_RELIABILITY"]
        b3 = []
        if no_evidence:
            b3.append(f"근거가 없는 문장 {len(no_evidence)}개")
        b3 += low
        if b3:
            hints["sources"] = b3
        hints["qa"] = [f"QA 오류 {len(qa.errors)} · 경고 {len(qa.warnings)}"]
        conservatism = [i.message for i in qa.issues if i.code == "CONSERVATISM"]
        if conservatism:
            hints["revenue"] = conservatism
    sheets = _sheet_hints(draft, notes)
    if sheets:
        hints["scores"] = sheets
    if result is not None:
        rationale = engagement.method_rationale or "(선택 사유 미기재)"
        hints["method"] = [f"적용: {methods_text(result)} · 사유: {rationale[:200]}"]
        if result.warnings:
            first = result.warnings[0][:160]
            hints["engine"] = [f"계산 엔진 경고 {len(result.warnings)}건: {first}"]
    return hints
