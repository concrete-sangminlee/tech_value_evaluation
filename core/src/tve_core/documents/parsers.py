"""형식별 파서. 모든 파서는 원문 위치(앵커)가 달린 블록을 만든다."""

from __future__ import annotations

import io
import re
import subprocess
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as SafeET

from .models import Anchor, Block, ParsedContent

# 블록 index는 파이프라인이 다시 매기므로 파서에서는 0으로 둔다
_I = 0


def _block(kind: str, text: str, anchor: Anchor, cells: list[str] | None = None) -> Block:
    return Block(
        index=_I,
        kind=kind,  # type: ignore[arg-type,unused-ignore]
        text=text,
        anchor=anchor,
        cells=tuple(cells) if cells is not None else None,
    )


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


def parse_pdf(data: bytes) -> ParsedContent:
    import pdfplumber

    blocks: list[Block] = []
    warnings: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        pages = len(pdf.pages)
        for page_no, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            if not text.strip():
                warnings.append(f"{page_no}쪽에 텍스트가 없습니다. 스캔 문서라면 OCR이 필요합니다")
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                if line.strip():
                    anchor = Anchor(page=page_no, locator=f"p.{page_no}:l{line_no}")
                    blocks.append(_block("text", line.strip(), anchor))
            for t_no, table in enumerate(page.extract_tables() or [], start=1):
                for r_no, row in enumerate(table, start=1):
                    cells = [_cell_text(c) for c in row]
                    if any(cells):
                        anchor = Anchor(page=page_no, locator=f"p.{page_no}:t{t_no}r{r_no}")
                        blocks.append(
                            _block("table_row", " ".join(c for c in cells if c), anchor, cells)
                        )
    return ParsedContent(blocks=blocks, pages=pages, warnings=warnings)


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def parse_docx(data: bytes) -> ParsedContent:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = docx.Document(io.BytesIO(data))
    blocks: list[Block] = []
    para_no = table_no = 0
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para_no += 1
            paragraph = Paragraph(child, document)
            text = paragraph.text.strip()
            if not text:
                continue
            style = (paragraph.style.name if paragraph.style is not None else "") or ""
            kind = "heading" if style.startswith(("Heading", "Title", "제목")) else "text"
            blocks.append(_block(kind, text, Anchor(locator=f"para:{para_no}")))
        elif tag == "tbl":
            table_no += 1
            table = Table(child, document)
            for r_no, row in enumerate(table.rows, start=1):
                cells = [c.text.strip() for c in row.cells]
                if any(cells):
                    anchor = Anchor(locator=f"table:{table_no}/r{r_no}")
                    blocks.append(
                        _block("table_row", " ".join(c for c in cells if c), anchor, cells)
                    )
    return ParsedContent(blocks=blocks)


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------


def parse_xlsx(data: bytes) -> ParsedContent:
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    values = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    formulas = load_workbook(io.BytesIO(data), data_only=False, read_only=True)
    blocks: list[Block] = []
    missing = 0
    for ws, ws_f in zip(values.worksheets, formulas.worksheets, strict=True):
        rows_f = ws_f.iter_rows(values_only=True)
        for r_no, row in enumerate(ws.iter_rows(values_only=True), start=1):
            row_f = next(rows_f, ())
            # 계산값 없이 저장된 수식 (예: 프로그램이 만든 파일) 은 값이 비어 있다
            missing += sum(
                1
                for v, f in zip(row, row_f, strict=False)
                if v is None and isinstance(f, str) and f.startswith("=")
            )
            cells = [_cell_text(v) for v in row]
            while cells and not cells[-1]:
                cells.pop()
            if not any(cells):
                continue
            last = get_column_letter(len(cells))
            anchor = Anchor(locator=f"sheet:{ws.title}!A{r_no}:{last}{r_no}")
            blocks.append(_block("table_row", " ".join(c for c in cells if c), anchor, cells))
    values.close()
    formulas.close()
    warnings = []
    if missing:
        warnings.append(
            f"계산값이 저장되지 않은 수식 {missing}개가 있습니다. "
            "엑셀에서 열어 저장한 뒤 다시 올리면 값이 읽힙니다"
        )
    return ParsedContent(blocks=blocks, warnings=warnings)


# ---------------------------------------------------------------------------
# HWPX (한글 개방형 문서, ZIP + XML)
# ---------------------------------------------------------------------------

_SECTION_RE = re.compile(r"^Contents/section(\d+)\.xml$")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_hwpx(data: bytes) -> ParsedContent:
    blocks: list[Block] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        sections = sorted(
            (int(m.group(1)), name) for name in zf.namelist() if (m := _SECTION_RE.match(name))
        )
        for sec_no, name in sections:
            root = SafeET.fromstring(zf.read(name))
            counters = {"para": 0, "table": 0}
            for kind, text, cells, locator in _walk_hwpx(root, sec_no, counters):
                blocks.append(_block(kind, text, Anchor(locator=locator), cells))
    return ParsedContent(blocks=blocks)


def _texts(elem: Any, stop: Callable[[Any], bool]) -> Iterator[str]:
    """elem 아래의 텍스트 노드(t)를 순서대로. stop이 참인 하위 요소는 건너뛴다."""
    for child in elem:
        if stop(child):
            continue
        if _local(child.tag) == "t" and child.text:
            yield child.text
        yield from _texts(child, stop)


def _is_table(e: Any) -> bool:
    return _local(e.tag) == "tbl"


def _find_tables(elem: Any) -> Iterator[Any]:
    for child in elem:
        if _is_table(child):
            yield child
        else:
            yield from _find_tables(child)


def _walk_hwpx(
    elem: Any, sec_no: int, counters: dict[str, int]
) -> Iterator[tuple[str, str, list[str] | None, str]]:
    for child in elem:
        tag = _local(child.tag)
        if tag == "p":
            counters["para"] += 1
            text = "".join(_texts(child, _is_table)).strip()
            if text:
                yield "text", text, None, f"sec:{sec_no}/para:{counters['para']}"
            for table in _find_tables(child):
                yield from _hwpx_table(table, sec_no, counters)
        elif tag == "tbl":
            yield from _hwpx_table(child, sec_no, counters)
        else:
            yield from _walk_hwpx(child, sec_no, counters)


def _rows(table: Any) -> Iterator[Any]:
    """이 표의 행만 (셀 안에 중첩된 표의 행은 제외)."""
    for child in table:
        tag = _local(child.tag)
        if tag == "tr":
            yield child
        elif tag != "tbl":
            yield from _rows(child)


def _hwpx_table(
    table: Any, sec_no: int, counters: dict[str, int]
) -> Iterator[tuple[str, str, list[str] | None, str]]:
    counters["table"] += 1
    t_no = counters["table"]
    for r_no, row in enumerate(_rows(table), start=1):
        cells = [
            "".join(_texts(cell, _is_table)).strip() for cell in row if _local(cell.tag) == "tc"
        ]
        if any(cells):
            text = " ".join(c for c in cells if c)
            yield "table_row", text, cells, f"sec:{sec_no}/table:{t_no}/r{r_no}"


# ---------------------------------------------------------------------------
# TXT
# ---------------------------------------------------------------------------


def parse_text(data: bytes) -> ParsedContent:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("텍스트 인코딩을 알 수 없습니다 (UTF-8, CP949 아님)")
    blocks = [
        _block("text", line.strip(), Anchor(locator=f"line:{n}"))
        for n, line in enumerate(text.splitlines(), start=1)
        if line.strip()
    ]
    return ParsedContent(blocks=blocks)


# ---------------------------------------------------------------------------
# HWP (바이너리) → 변환기
# ---------------------------------------------------------------------------


class HwpConverter:
    """LibreOffice로 HWP를 PDF로 변환한다. 변환 품질은 문서마다 다르므로 경고를 남긴다."""

    def __init__(self, soffice: str = "soffice", timeout: float = 120.0) -> None:
        self.soffice = soffice
        self.timeout = timeout

    def to_pdf(self, data: bytes) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "input.hwp"
            src.write_bytes(data)
            result = subprocess.run(
                [self.soffice, "--headless", "--convert-to", "pdf", "--outdir", tmp, str(src)],
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
            out = Path(tmp) / "input.pdf"
            if result.returncode != 0 or not out.exists():
                raise ValueError("HWP 변환에 실패했습니다 (LibreOffice)")
            return out.read_bytes()
