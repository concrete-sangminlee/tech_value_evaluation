"""형식별 파서. 모든 파서는 원문 위치(앵커)가 달린 블록을 만든다."""

from __future__ import annotations

import csv
import io
import operator
import re
import subprocess
import tempfile
import zipfile
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as SafeET

from .models import HIDDEN_SHEET_MARK, Anchor, Block, ParsedContent
from .safety import UnreadableDocumentError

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


# 이보다 글이 적고 그림이 쪽을 덮으면 스캔한 쪽에 쪽 번호·바닥글만 붙은 것으로 본다
_SCAN_TEXT_MAX = 50
_SCAN_IMAGE_AREA = 0.7
# 그래프 축 이름처럼 짧은 것까지 알리지는 않는다
_SIDEWAYS_MIN = 20


def _page_ranges(numbers: list[int]) -> str:
    """[1, 2, 3, 5] → '1~3쪽, 5쪽'"""
    ranges: list[list[int]] = []
    for n in numbers:
        if ranges and ranges[-1][1] == n - 1:
            ranges[-1][1] = n
        else:
            ranges.append([n, n])
    return ", ".join(f"{a}쪽" if a == b else f"{a}~{b}쪽" for a, b in ranges)


def _is_sideways(obj: dict[str, Any]) -> bool:
    """90도 돌아간 글자인가. 비스듬한 배경 글자(워터마크)는 아니다."""
    if obj.get("object_type") != "char" or obj.get("upright", True):
        return False
    a, b = obj["matrix"][:2]
    return bool(abs(a) < 0.01 * abs(b))


def _stand_up(char: dict[str, Any]) -> dict[str, Any]:
    """옆으로 누운 글자를 읽는 방향에 맞춘 좌표로 옮긴다."""
    if char["matrix"][1] > 0:  # 아래에서 위로 읽는 글
        x0, x1, top, bottom = -char["bottom"], -char["top"], char["x0"], char["x1"]
    else:  # 위에서 아래로 읽는 글
        x0, x1, top, bottom = char["top"], char["bottom"], -char["x1"], -char["x0"]
    box = {"x0": x0, "x1": x1, "top": top, "bottom": bottom, "doctop": top}
    return {**char, **box, "width": x1 - x0, "height": bottom - top, "upright": True}


def _hidden_spaces(chars: list[dict[str, Any]]) -> set[tuple[float, float]]:
    """다른 글자 위에 겹쳐 찍힌 빈칸의 자리.

    양쪽 맞춤으로 저장한 PDF에는 이런 빈칸이 있어 '31,630'이 '3 1,630'으로 갈라진다.
    """
    lines: dict[int, list[tuple[float, float]]] = {}
    for c in chars:
        if not c["text"].isspace():
            lines.setdefault(round(c["top"]), []).append((c["x0"], c["x1"]))
    for spans in lines.values():
        spans.sort()
    found = set()
    for c in chars:
        if not c["text"].isspace():
            continue
        middle = (c["x0"] + c["x1"]) / 2
        for top in range(round(c["top"]) - 1, round(c["top"]) + 2):
            spans = lines.get(top, [])
            n = bisect_right(spans, (middle, float("inf"))) - 1
            if n >= 0 and middle < spans[n][1]:
                found.add((c["x0"], c["top"]))
    return found


def _image_share(page: Any) -> float:
    """그림이 쪽을 덮는 비율. 스캐너가 한 쪽을 여러 조각으로 저장하기도 해 넓이를 더한다."""
    covered = 0.0
    for image in page.images:
        width = min(image["x1"], page.width) - max(image["x0"], 0)
        height = min(image["bottom"], page.height) - max(image["top"], 0)
        covered += max(width, 0) * max(height, 0)
    return covered / (float(page.width * page.height) or 1.0)


# 빈칸을 '…' 글꼴로 그린 PDF: '유…동…자…산', 'Ⅱ.…매출원가'. 문장 끝의 말줄임표는 그대로 둔다
_FILLED_GAP = re.compile(r"(?<=[가-힣ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ.)])…+(?=[가-힣(\d])|^…+(?=\S)")


def parse_pdf(data: bytes) -> ParsedContent:
    import pdfplumber
    from pdfplumber.utils.text import extract_text

    blocks: list[Block] = []
    empty: list[int] = []
    scanned: list[int] = []
    turned: list[int] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        pages = len(pdf.pages)
        for page_no, page in enumerate(pdf.pages, start=1):
            # 옆으로 누운 글자는 그대로 읽으면 숫자가 거꾸로 되거나 한 낱말씩 끊긴다
            sideways = [c for c in page.chars if _is_sideways(c)]
            covered = _hidden_spaces(page.chars)

            def shown(o: dict[str, Any], covered: set[tuple[float, float]] = covered) -> bool:
                space = o.get("object_type") == "char" and o["text"].isspace()
                return not _is_sideways(o) and not (space and (o["x0"], o["top"]) in covered)

            body = page.filter(shown) if sideways or covered else page
            lines = (body.extract_text() or "").splitlines()
            for up in (True, False):
                group = [_stand_up(c) for c in sideways if (c["matrix"][1] > 0) == up]
                lines += extract_text(group).splitlines() if group else []
            if sum(not c["text"].isspace() for c in sideways) >= _SIDEWAYS_MIN:
                turned.append(page_no)
            lines = [_FILLED_GAP.sub(" ", line) for line in lines]
            if not any(line.strip() for line in lines):
                empty.append(page_no)
                continue
            length = sum(len("".join(line.split())) for line in lines)
            if length < _SCAN_TEXT_MAX and _image_share(page) >= _SCAN_IMAGE_AREA:
                scanned.append(page_no)
            for line_no, line in enumerate(lines, start=1):
                if line.strip():
                    anchor = Anchor(page=page_no, locator=f"p.{page_no}:l{line_no}")
                    blocks.append(_block("text", line.strip(), anchor))
            for t_no, table in enumerate(body.extract_tables() or [], start=1):
                for r_no, row in enumerate(table, start=1):
                    cells = [_FILLED_GAP.sub(" ", _cell_text(c)) for c in row]
                    if any(cells):
                        anchor = Anchor(page=page_no, locator=f"p.{page_no}:t{t_no}r{r_no}")
                        blocks.append(
                            _block("table_row", " ".join(c for c in cells if c), anchor, cells)
                        )
    warnings = []
    if empty:
        warnings.append(
            f"{_page_ranges(empty)}에 텍스트가 없습니다. 스캔 문서라면 OCR이 필요합니다"
        )
    if scanned:
        warnings.append(
            f"{_page_ranges(scanned)}은 그림이 대부분이고 글자가 거의 없습니다. 스캔 쪽일 수 있음: "
            "그림 속 내용은 읽지 못했으니 OCR한 파일을 올리거나 원본을 확인하세요"
        )
    if turned:
        warnings.append(
            f"{_page_ranges(turned)}에 옆으로 누운 글이 있어 바로 세워 읽었습니다. "
            "표의 칸은 나누지 못했으니 숫자를 원본과 대조하세요"
        )
    return ParsedContent(blocks=blocks, pages=pages, warnings=warnings)


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------


_SECTION_CONDITION = re.compile(r"\[(<=|>=|<>|<|>|=)(-?\d+(?:\.\d+)?)\]")
_FORMAT_LITERAL = re.compile(r'"[^"]*"|\\.|[_*].|\[[^\]]*\]')
_YEAR_FORMAT = re.compile(r'(?:[0#]+|General)((?:\s|"[^"]*"|\\.|[()]|[^\W\d_])+)')
_UNIT_CELL = re.compile(r"단위[^가-힣]*(천|백만|십억)\s*원")
_UNIT_CELL_MAX = 40
_YEAR_MARK = re.compile(
    r"(?:년도?)?\s*\(?\s*(?:[ABEFP]|추정치?|예상치?|예측|전망|계획|목표|잠정|가결산|실적|결산|말)?\s*\)?"
)
_COMPARE: dict[str, Callable[[float, float], bool]] = {
    "<": operator.lt,
    ">": operator.gt,
    "=": operator.eq,
    "<=": operator.le,
    ">=": operator.ge,
    "<>": operator.ne,
}


@lru_cache(maxsize=1024)
def _format_sections(number_format: str) -> tuple[tuple[str, float, int], ...]:
    """서식의 구역마다 (조건 기호, 조건 값, 줄여 보이는 천 단위 횟수)."""
    sections = []
    # 따옴표 안의 글자는 구역을 나누는 ';'나 자릿수로 세지 않는다
    for section in re.split(r';(?=(?:[^"]*"[^"]*")*[^"]*$)', number_format):
        condition = _SECTION_CONDITION.search(section)
        plain = _FORMAT_LITERAL.sub(" ", section)
        # 마지막 자릿수 뒤의 쉼표만 천 단위로 줄인다. '#,##0'의 쉼표는 자릿수 구분이다
        scale = sum(len(c) for c in re.findall(r"[0#?](,+)(?![0#?,])", plain))
        op, limit = condition.groups() if condition else ("", "0")
        sections.append((op, float(limit), scale))
    return tuple(sections)


def _display_scale(value: float, number_format: str) -> int:
    """화면에 value ÷ 1,000^n으로 보이는 n. 0이면 저장된 값 그대로 보인다."""
    if "," not in number_format:
        return 0
    sections = _format_sections(number_format)
    if any(op for op, _, _ in sections):
        for op, limit, scale in sections:
            if not op or _COMPARE[op](value, limit):
                return scale
        return 0
    return sections[1 if value < 0 and len(sections) > 1 else 0][2]


def _written_scale(text: str) -> int:
    """'(단위: 백만원)'이면 2, '(단위: 천원)'이면 1. 단위를 적은 칸이 아니면 0."""
    m = _UNIT_CELL.search(text) if len(text) < _UNIT_CELL_MAX else None
    return {"천": 1, "백만": 2, "십억": 3}[m[1]] if m else 0


def _as_shown(value: float, number_format: str) -> str:
    """엑셀 화면에 보이는 자릿수로 반올림한 글."""
    m = re.search(r"\.([0#?]+)", number_format.partition(";")[0])
    return f"{value:.{len(m[1]) if m else 0}f}"


def _year_literal(value: object, number_format: str) -> str:
    """'0"E"' 서식의 2026은 화면에 '2026E'로 보인다. 연도에 붙어 보이는 글자를 돌려준다."""
    if not isinstance(value, int) or isinstance(value, bool) or not 1990 <= value <= 2100:
        return ""
    m = _YEAR_FORMAT.fullmatch(number_format.partition(";")[0])
    literal = re.sub(r'["\\\\]', "", m[1]).strip() if m else ""
    return literal if _YEAR_MARK.fullmatch(literal) else ""


def _number_format(cell: Any) -> str:
    try:
        return str(cell.number_format)
    except IndexError:  # 서식 번호가 틀린 파일도 값은 읽는다
        return "General"


def parse_xlsx(data: bytes) -> ParsedContent:
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    values = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    formulas = load_workbook(io.BytesIO(data), data_only=False, read_only=True)
    blocks: list[Block] = []
    missing = 0
    hidden: list[str] = []
    scaled: dict[tuple[str, int], list[str]] = {}
    for ws, ws_f in zip(values.worksheets, formulas.worksheets, strict=True):
        # 파일에 적힌 시트 범위가 틀리면 그 밖의 행·열이 빠진다: 범위를 믿지 않고 끝까지 읽는다
        ws.reset_dimensions()
        ws_f.reset_dimensions()
        sheet = ws.title
        if ws.sheet_state != "visible":
            sheet = f"{ws.title} {HIDDEN_SHEET_MARK}"
        rows_f = ws_f.iter_rows(values_only=True)
        written = 0  # 시트에 적힌 금액 단위가 줄여 보이는 천 단위 횟수: 백만원이면 2
        for r_no, row_cells in enumerate(ws.iter_rows(), start=1):
            row = [c.value for c in row_cells]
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
            written = next((n for c in cells if (n := _written_scale(c))), written)
            for c_no, (cell, value) in enumerate(zip(row_cells, row, strict=True), start=1):
                if literal := _year_literal(value, _number_format(cell)):
                    cells[c_no - 1] += literal
                if isinstance(value, int | float) and not isinstance(value, bool) and value:
                    scale = _display_scale(value, _number_format(cell))
                    if scale and scale == written:  # '(단위: 백만원)' 아래에 백만 단위로 보인다
                        cells[c_no - 1] = _as_shown(value / 1000**scale, _number_format(cell))
                    elif scale:
                        where = f"{get_column_letter(c_no)}{r_no}"
                        scaled.setdefault((sheet, scale), []).append(where)
            if sheet != ws.title and ws.title not in hidden:
                hidden.append(ws.title)
            last = get_column_letter(len(cells))
            anchor = Anchor(locator=f"sheet:{sheet}!A{r_no}:{last}{r_no}")
            blocks.append(_block("table_row", " ".join(c for c in cells if c), anchor, cells))
    values.close()
    formulas.close()
    warnings = []
    if missing:
        warnings.append(
            f"계산값이 저장되지 않은 수식 {missing}개가 있습니다. "
            "엑셀에서 열어 저장한 뒤 다시 올리면 값이 읽힙니다"
        )
    if hidden:
        warnings.append(
            f"숨은 시트도 읽었습니다: {', '.join(hidden)}. 엑셀 화면에는 보이지 않는 내용이니 "
            f"옛 자료가 아닌지 확인하세요 (위치에 {HIDDEN_SHEET_MARK} 표시)"
        )
    for (sheet, scale), where_list in scaled.items():
        unit = {1: "천", 2: "백만", 3: "십억"}.get(scale, f"1,000의 {scale}제곱")
        warnings.append(
            f"'{sheet}' 시트의 숫자 {len(where_list)}개({where_list[0]} 등)는 셀 서식 때문에 "
            f"엑셀에서 {unit} 단위로 줄어 보입니다. 저장된 값을 그대로 읽었으므로 표에 적힌 "
            f"금액 단위와 {1000**scale:,}배 차이가 날 수 있습니다. 쓰기 전에 단위를 확인하세요"
        )
    return ParsedContent(blocks=blocks, warnings=warnings)


# ---------------------------------------------------------------------------
# HWPX (한글 개방형 문서, ZIP + XML)
# ---------------------------------------------------------------------------

_SECTION_RE = re.compile(r"^Contents/section(\d+)\.xml$")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


_Found = tuple[str, str, list[str] | None, str]
# 문장 안에 끼어 있지만 따로 읽어야 하는 글 → 위치에 쓰는 이름
_STORIES = {
    "footNote": "footnote",
    "endNote": "endnote",
    "header": "header",
    "footer": "footer",
    "caption": "caption",
}
_MAX_COLUMNS = 1000  # 잘못 적힌 열 번호가 끝없는 행을 만들지 않게 한다


def parse_hwpx(data: bytes) -> ParsedContent:
    blocks: list[Block] = []
    tracked = False
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        sections = sorted(
            (int(m.group(1)), name) for name in zf.namelist() if (m := _SECTION_RE.match(name))
        )
        manifest = "META-INF/manifest.xml"
        if manifest in zf.namelist() and b"encryption-data" in zf.read(manifest):
            raise UnreadableDocumentError(
                "암호를 걸었거나 배포용으로 저장한 한글 파일이라 읽을 수 없습니다. 암호를 풀어 "
                "다시 저장하거나, 한글에서 PDF로 저장해 올려 주세요"
            )
        for sec_no, name in sections:
            root = SafeET.fromstring(zf.read(name))
            tracked = tracked or any(
                _local(e.tag) in ("insertBegin", "deleteBegin") for e in root.iter()
            )
            prefix = f"sec:{sec_no}/"
            for kind, text, cells, locator in _walk_hwpx(root, prefix, prefix, Counter()):
                blocks.append(_block(kind, text, Anchor(locator=locator), cells))
    warnings = []
    if tracked:
        warnings.append(
            "변경 내용 추적이 남아 있는 문서입니다. 삽입한 글은 넣고 삭제한 글은 빼고 읽었으니 "
            "확정된 내용인지 원본에서 확인하세요"
        )
    boxed = sum("/box:" in b.anchor.locator for b in blocks)
    if boxed > _MANY_BOXES and boxed * 2 > len(blocks):
        warnings.append(
            "글 대부분이 글상자에 흩어져 있어 표의 행과 열을 알 수 없습니다. PDF를 한글로 바꾼 "
            "파일이면 원래의 PDF를 올려 주세요"
        )
    return ParsedContent(blocks=blocks, warnings=warnings)


_MANY_BOXES = 30


def _hwpx_text(paragraph: Any) -> str:
    """문단의 글. 표와, 자기 문단을 따로 가진 각주·글상자 등(subList)은 빼고 읽는다."""
    parts: list[str] = []
    deleting = False

    def inline(elem: Any) -> None:
        # 형광펜·탭·줄 바꿈은 글 사이에 빈 요소로 끼어 있어, 뒤따르는 글이 그 요소의 tail에 있다
        nonlocal deleting
        if elem.text and not deleting:
            parts.append(elem.text)
        for child in elem:
            tag = _local(child.tag)
            if tag == "deleteBegin":
                deleting = True
            elif tag == "deleteEnd":
                if not deleting:
                    parts.clear()  # 앞 문단에서 시작된 삭제가 여기서 끝난다
                deleting = False
            elif not deleting and tag in _HWPX_SPACES:
                parts.append(_HWPX_SPACES[tag])
            elif tag not in ("tbl", "subList"):
                inline(child)
            if child.tail and not deleting:
                parts.append(child.tail)

    def descend(elem: Any) -> None:
        for child in elem:
            tag = _local(child.tag)
            if tag == "t":
                inline(child)
            elif tag not in ("tbl", "subList"):
                descend(child)

    descend(paragraph)
    return "".join(parts).strip()


_HWPX_SPACES = {"tab": "\t", "lineBreak": "\n", "nbSpace": " ", "fwSpace": " ", "hyphen": "-"}


def _hwpx_paragraphs(elem: Any) -> Iterator[Any]:
    """elem 바로 아래 층의 문단. 문단과 표 안으로는 들어가지 않는다."""
    for child in elem:
        tag = _local(child.tag)
        if tag == "p":
            yield child
        elif tag != "tbl":
            yield from _hwpx_paragraphs(child)


def _hwpx_inner(elem: Any) -> Iterator[tuple[str, Any]]:
    """elem 안에 끼어 있는 표와 딸린 글(각주·머리글·글상자 등)을 순서대로 (이름, 요소)로."""
    for child in elem:
        tag = _local(child.tag)
        if tag == "tbl":
            yield "table", child
        elif tag == "subList":
            yield _STORIES.get(_local(elem.tag), "box"), child
        else:
            yield from _hwpx_inner(child)


def _walk_hwpx(elem: Any, prefix: str, table_prefix: str, counts: Counter[str]) -> Iterator[_Found]:
    """문단과 표를 차례로 읽는다. 표 번호(counts)는 글상자 안의 표까지 구역 단위로 센다."""
    paragraphs = 0

    def walk(parent: Any) -> Iterator[_Found]:
        nonlocal paragraphs
        for child in parent:
            tag = _local(child.tag)
            if tag == "p":
                paragraphs += 1
                locator = f"{prefix}para:{paragraphs}"
                if text := _hwpx_text(child):
                    yield "text", text, None, locator
                yield from _hwpx_attached(child, locator, table_prefix, counts)
            elif tag == "tbl":
                yield from _hwpx_table(child, table_prefix, counts)
            else:
                yield from walk(child)

    yield from walk(elem)


def _hwpx_attached(
    elem: Any, locator: str, table_prefix: str, counts: Counter[str]
) -> Iterator[_Found]:
    """문단·칸에 딸린 표, 각주, 글상자를 그 문단 다음의 별도 블록으로 낸다."""
    for kind, inner in _hwpx_inner(elem):
        if kind == "table":
            yield from _hwpx_table(inner, table_prefix, counts)
        else:
            name = f"{locator}/{kind}"
            counts[name] += 1
            yield from _walk_hwpx(inner, f"{name}:{counts[name]}/", table_prefix, counts)


def _rows(table: Any) -> Iterator[Any]:
    """이 표의 행만 (셀 안에 중첩된 표의 행은 제외)."""
    for child in table:
        tag = _local(child.tag)
        if tag == "tr":
            yield child
        elif tag != "tbl":
            yield from _rows(child)


def _cell_number(cell: Any, tag: str, name: str) -> int:
    """칸의 위치·병합 값 (cellAddr의 colAddr, cellSpan의 colSpan). 없거나 이상하면 0."""
    found = next((e for e in cell if _local(e.tag) == tag), None)
    value = found.get(name, "") if found is not None else ""
    return int(value) if value.isdecimal() and int(value) <= _MAX_COLUMNS else 0


def _hwpx_table(table: Any, prefix: str, counts: Counter[str]) -> Iterator[_Found]:
    counts[prefix] += 1
    locator = f"{prefix}table:{counts[prefix]}"
    captions = (e for e in table if _local(e.tag) == "caption")  # '(단위: 천원)'이 오기도 한다
    for n, caption in enumerate(captions, start=1):
        yield from _walk_hwpx(caption, f"{locator}/caption:{n}/", prefix, counts)
    inner: list[tuple[str, Any]] = []
    for r_no, row in enumerate(_rows(table), start=1):
        where = f"{locator}/r{r_no}"
        cells: list[str] = []
        for cell in row:
            if _local(cell.tag) != "tc":
                continue
            # 합친 칸은 첫 칸에만 글이 있고 나머지는 빈 칸으로 둔다 (엑셀과 같은 모양)
            column = _cell_number(cell, "cellAddr", "colAddr")
            cells += [""] * (column - len(cells))
            paragraphs = list(_hwpx_paragraphs(cell))
            cells.append("\n".join(_hwpx_text(p) for p in paragraphs).strip())
            cells += [""] * (_cell_number(cell, "cellSpan", "colSpan") - 1)
            inner += [(where, p) for p in paragraphs]
        if any(cells):
            yield "table_row", " ".join(c for c in cells if c), cells, where
    # 안쪽 표와 각주는 바깥 표의 행이 끊기지 않게 표가 끝난 뒤에 놓는다
    for where, paragraph in inner:
        yield from _hwpx_attached(paragraph, where, f"{where}/", counts)


# ---------------------------------------------------------------------------
# TXT
# ---------------------------------------------------------------------------


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise UnreadableDocumentError("텍스트 인코딩을 알 수 없습니다 (UTF-8, CP949 아님)")


def parse_text(data: bytes) -> ParsedContent:
    text = _decode(data)
    blocks = [
        _block("text", line.strip(), Anchor(locator=f"line:{n}"))
        for n, line in enumerate(text.splitlines(), start=1)
        if line.strip()
    ]
    return ParsedContent(blocks=blocks)


def _delimiter(text: str) -> str:
    """가장 많은 줄에 나오는 구분 기호. 같으면 탭·세미콜론이 먼저다 (금액에 쉼표가 있을 수 있다)."""
    lines = re.sub(r'"[^"]*"', "", text).splitlines()
    return max("\t;,", key=lambda d: sum(d in line for line in lines))


def parse_csv(data: bytes) -> ParsedContent:
    text = _decode(data)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text))
    blocks: list[Block] = []
    line_no = 1
    for row in reader:
        # 따옴표로 묶은 칸은 여러 줄에 걸칠 수 있다: 행이 시작한 줄을 위치로 쓴다
        anchor = Anchor(locator=f"line:{line_no}")
        line_no = reader.line_num + 1
        cells = [c.strip() for c in row]
        while cells and not cells[-1]:
            cells.pop()
        if cells:
            blocks.append(_block("table_row", " ".join(c for c in cells if c), anchor, cells))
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
