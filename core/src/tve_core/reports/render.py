"""보고서 DOCX 렌더링. 숫자는 이 단계에서만 자리표시자를 채워 넣는다."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from tve_engine.models import ValuationInput, ValuationResult

from ..clock import kst
from .builder import evidence_numbers
from .models import ReportDraft, clean_model
from .placeholders import Resolver
from .spec import ReportSpec

FONT = "맑은 고딕"
DRAFT_BANNER = "AI 활용 초안 — 평가자 검토 전 (외부 제출 금지)"


OUTDATED_NOTICE = "입력이나 산정 결과가 바뀌기 전의 초안입니다. 초안을 다시 만드세요"
REBUILT_NOTICE = "발행본 파일이 없어 다시 만든 파일입니다. 발행 당시 파일과 다를 수 있습니다"


def banner(draft: ReportDraft, notice: str | None) -> str:
    """문서 맨 위에 적는 알림 (DOCX 머리말·HWPX 첫 줄 공통). 없으면 빈 글."""
    lines = [DRAFT_BANNER] if draft.status != "issued" else []
    return " / ".join([*lines, notice] if notice else lines)


def cover_lines(draft: ReportDraft, inp: ValuationInput, meta: dict[str, str] | None) -> list[str]:
    """표지 정보 (DOCX·HWPX 공통)."""
    lines = [f"평가 대상: {inp.meta.name}"]
    institution = (meta or {}).get("institution_name")
    if institution:
        lines.append(f"평가기관: {institution}")
    lines.append(
        f"평가기준일: {inp.meta.valuation_date.isoformat()}  ·  금액 단위: {draft.currency_unit}"
    )
    if draft.status == "issued" and draft.issued_at is not None:
        issued = kst(draft.issued_at, "%Y-%m-%d")
        lines.append(f"보고서 번호: {draft.report_no}  ·  발행일: {issued}")
        lines.append(f"계산 엔진 {draft.engine_version}")
    else:
        lines.append(f"양식: {draft.form_status}  ·  엔진 {draft.engine_version}")
    return lines


SIGNATURE_COLUMNS = ["구분", "성명", "일자", "서명"]


def signature_rows(draft: ReportDraft, meta: dict[str, str] | None = None) -> list[list[str]]:
    """서명란 (평가자·검토자·승인자와 기술평가기관장, 운영지침 제71조). 발행 전에는 자리만
    보여 준다."""
    head = (meta or {}).get("institution_head", "")
    if draft.status == "issued" and draft.signatures:
        rows = [[x.role, x.name, kst(x.at, "%Y-%m-%d"), ""] for x in draft.signatures]
        when = kst(draft.issued_at, "%Y-%m-%d")
        return [*rows, ["기술평가기관장", head, when, ""]]
    rows = [[role, "(발행 시 기재)", "", ""] for role in ("평가자", "검토자", "승인자")]
    return [*rows, ["기술평가기관장", head or "(발행 시 기재)", "", ""]]


def render_text(resolver: Resolver, text: str) -> str:
    """보고서용: 풀 수 없는 자리표시자는 표시만 하고 계속한다 (QA가 오류로 잡는다)."""
    return resolver.resolve(text, on_missing=lambda raw: f"【미해결: {raw}】")


def render_docx(
    draft: ReportDraft,
    spec: ReportSpec,
    inp: ValuationInput,
    result: ValuationResult,
    path: str | Path,
    extra_meta: dict[str, str] | None = None,
    template: bytes | None = None,
    notice: str | None = None,
) -> Path:
    """보고서 DOCX. template(기관 양식 DOCX)이 있으면 그 문서의 스타일·머리말·꼬리말·용지 설정을
    그대로 두고 본문만 채운다. notice는 머리말에 함께 적는 알림이다."""
    draft = clean_model(draft)
    inp = inp.model_copy(update={"meta": clean_model(inp.meta)})
    import io

    import docx
    from docx.oxml.ns import qn
    from docx.shared import Pt

    resolver = Resolver(inp, result, spec.clauses, spec.validity, extra_meta, draft=draft)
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

    if top := banner(draft, notice):
        header = doc.sections[0].header
        first = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
        if first.text.strip():
            first.insert_paragraph_before(top)
        else:
            first.text = top

    def heading(text: str, level: int) -> None:
        try:
            doc.add_heading(text, level=level)
        except KeyError:  # 기관 양식에 제목 스타일이 없을 때
            doc.add_paragraph().add_run(text).bold = True

    heading(draft.title, 0)
    for line in cover_lines(draft, inp, extra_meta):
        doc.add_paragraph(line)
    if template is None:
        _page_numbers(doc)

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

    heading("평가 확인", 1)
    signatures = signature_rows(draft, extra_meta)
    sig = doc.add_table(rows=1 + len(signatures), cols=len(SIGNATURE_COLUMNS))
    with contextlib.suppress(KeyError, ValueError):
        sig.style = "Table Grid"
    for j, col in enumerate(SIGNATURE_COLUMNS):
        sig.cell(0, j).text = col
    for i, row in enumerate(signatures, start=1):
        for j, cell in enumerate(row):
            sig.cell(i, j).text = cell

    out = Path(path)
    doc.save(str(out))
    return out


def _page_numbers(doc: Any) -> None:
    """꼬리말 가운데에 쪽 번호 (기관 양식을 쓰면 양식의 꼬리말을 따른다)."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    footer = doc.sections[0].footer
    para = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "1"
    run.append(text)
    field.append(run)
    para._p.append(field)
