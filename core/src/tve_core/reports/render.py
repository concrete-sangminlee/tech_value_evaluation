"""보고서 DOCX 렌더링. 숫자는 이 단계에서만 자리표시자를 채워 넣는다."""

from __future__ import annotations

import contextlib
from pathlib import Path

from tve_engine.models import ValuationInput, ValuationResult

from .builder import evidence_numbers
from .models import ReportDraft, clean_model
from .placeholders import PLACEHOLDER, Resolver, UnresolvedPlaceholderError
from .spec import ReportSpec

FONT = "맑은 고딕"
DRAFT_BANNER = "AI 활용 초안 — 평가자 검토 전 (외부 제출 금지)"


def render_text(resolver: Resolver, text: str) -> str:
    def one(m: object) -> str:
        try:
            return resolver.value(m.group(1), m.group(2))  # type: ignore[attr-defined]
        except UnresolvedPlaceholderError:
            return f"【미해결: {m.group(0)}】"  # type: ignore[attr-defined]

    return PLACEHOLDER.sub(one, text)


def render_docx(
    draft: ReportDraft,
    spec: ReportSpec,
    inp: ValuationInput,
    result: ValuationResult,
    path: str | Path,
    extra_meta: dict[str, str] | None = None,
    template: bytes | None = None,
) -> Path:
    """보고서 DOCX. template(기관 양식 DOCX)이 있으면 그 문서의 스타일·머리말·꼬리말·용지 설정을
    그대로 두고 본문만 채운다."""
    draft = clean_model(draft)
    inp = inp.model_copy(update={"meta": clean_model(inp.meta)})
    import io

    import docx
    from docx.oxml.ns import qn
    from docx.shared import Pt

    resolver = Resolver(inp, result, spec.clauses, spec.validity, extra_meta)
    numbers = evidence_numbers(draft)
    if template is not None:
        doc = docx.Document(io.BytesIO(template))
        body = doc.element.body
        for child in list(body):
            if child.tag != qn("w:sectPr"):  # 용지·머리말 설정은 남긴다
                body.remove(child)
    else:
        doc = docx.Document()
        normal = doc.styles["Normal"]
        normal.font.name = FONT
        normal.font.size = Pt(10)
        normal.element.rPr.rFonts.set(qn("w:eastAsia"), FONT)

    if draft.status != "issued":
        header = doc.sections[0].header
        first = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
        if first.text.strip():
            first.insert_paragraph_before(DRAFT_BANNER)
        else:
            first.text = DRAFT_BANNER

    def heading(text: str, level: int) -> None:
        try:
            doc.add_heading(text, level=level)
        except KeyError:  # 기관 양식에 제목 스타일이 없을 때
            doc.add_paragraph().add_run(text).bold = True

    heading(draft.title, 0)
    doc.add_paragraph(f"평가 대상: {inp.meta.name}")
    doc.add_paragraph(
        f"평가기준일: {inp.meta.valuation_date.isoformat()}  ·  금액 단위: {draft.currency_unit}"
    )
    doc.add_paragraph(f"양식: {draft.form_status}  ·  엔진 {draft.engine_version}")

    for section in draft.sections:
        heading(section.title, 1)
        if section.requires_evaluator and not section.approved:
            doc.add_paragraph().add_run("※ 평가자 검토·승인 전 초안").italic = True
        for sentence in section.sentences:
            marks = "".join(f"[{numbers[e]}]" for e in sentence.evidence_ids if e in numbers)
            doc.add_paragraph(render_text(resolver, sentence.text) + (f" {marks}" if marks else ""))
        for table in section.tables:
            doc.add_paragraph(table.title).runs[0].bold = True
            if not table.rows:
                if table.note:
                    doc.add_paragraph(table.note)
                continue
            t = doc.add_table(rows=1 + len(table.rows), cols=len(table.columns))
            with contextlib.suppress(
                KeyError, ValueError
            ):  # 기관 양식에 표 스타일이 없으면 기본 표
                t.style = "Table Grid"
            for j, col in enumerate(table.columns):
                t.cell(0, j).text = col
            for i, row in enumerate(table.rows, start=1):
                for j, cell in enumerate(row[: len(table.columns)]):
                    t.cell(i, j).text = cell
            size = Pt(7) if len(table.columns) > 7 else Pt(8.5)
            for row_cells in t.rows:
                for c in row_cells.cells:
                    for para in c.paragraphs:
                        for run in para.runs:
                            run.font.size = size
            if table.note:
                doc.add_paragraph(table.note)

    out = Path(path)
    doc.save(str(out))
    return out
