"""DOCX 파서.

python-docx의 ``paragraph.text``와 ``cell.text``는 변경 추적으로 삽입된 글, 콘텐츠 컨트롤,
글상자, 표 안의 표를 말없이 건너뛴다. 그래서 XML을 직접 따라가며 읽는다.

본문의 ``para:N``·``table:N`` 번호는 본문에 바로 놓인 문단·표만 센다. 그 밖의 내용은 자기가
놓인 곳을 앞에 붙인 위치를 쓴다 (``sdt:1/para:1``, ``para:3/box:1/para:1``, ``header:1/para:1``).
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from typing import Any

from .models import Anchor, Block, ParsedContent

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
# 글이 아닌 서식 정보, 지워진 글, 같은 글상자를 한 번 더 적은 호환용 사본(mc:Fallback)
_SKIP = {"pPr", "rPr", "sdtPr", "tcPr", "del", "moveFrom", "Fallback", "rt"}
_TRACKED = ("ins", "del", "moveFrom", "moveTo")
_MAX_SPAN = 1000  # 잘못 적힌 칸 병합 값이 끝없는 행을 만들지 않게 한다


def _name(elem: Any) -> str:
    # 주석·처리 명령은 tag가 문자열이 아니다
    return elem.tag.rsplit("}", 1)[-1] if isinstance(elem.tag, str) else ""


def _val(elem: Any, path: str) -> str | None:
    """``w:tcPr/w:gridSpan`` 같은 설정 요소의 w:val. 요소가 없으면 None, 값이 없으면 빈 글."""
    found = elem.find("/".join(f"{_W}{p}" for p in path.split("/")))
    return None if found is None else found.get(f"{_W}val", "")


def _count(elem: Any, path: str) -> int:
    value = _val(elem, path) or ""
    return min(int(value), _MAX_SPAN) if value.isdigit() else 0


def _inline(elem: Any, boxes: list[Any]) -> Iterator[str]:
    """문단 안의 글을 순서대로. 글상자는 문장 가운데 끼우지 않고 boxes에 모은다."""
    for child in elem.iterchildren():
        name = _name(child)
        if name in _SKIP:
            continue
        if name == "txbxContent":
            boxes.append(child)
        elif name == "t" and child.tag in (f"{_W}t", f"{_M}t"):
            yield child.text or ""
        elif name in ("tab", "ptab"):
            yield "\t"
        elif name == "cr" or (name == "br" and child.get(f"{_W}type", "textWrapping")[0] == "t"):
            yield "\n"
        elif name == "noBreakHyphen":
            yield "-"
        elif name == "sdt" and child.find(f"{_W}sdtPr/{_W}showingPlcHdr") is not None:
            continue  # 아직 채우지 않은 칸의 안내 문구
        else:
            yield from _inline(child, boxes)


def _within(elem: Any, wanted: str, stop: tuple[str, ...]) -> Iterator[Any]:
    """elem 아래의 wanted 요소. 찾은 요소와 stop 요소 안으로는 들어가지 않는다."""
    for child in elem.iterchildren():
        name = _name(child)
        if name == wanted:
            yield child
        elif name not in stop and name not in _SKIP:
            yield from _within(child, wanted, stop)


class _Reader:
    def __init__(self, document: Any) -> None:
        self.document = document
        self.blocks: list[Block] = []

    def _add(self, kind: Any, text: str, locator: str, cells: list[str] | None = None) -> None:
        self.blocks.append(
            Block(
                index=0,
                kind=kind,
                text=text,
                anchor=Anchor(locator=locator),
                cells=tuple(cells) if cells is not None else None,
            )
        )

    def story(self, container: Any, prefix: str = "") -> None:
        """문단과 표가 차례로 놓인 곳(본문, 콘텐츠 컨트롤, 글상자, 머리글 등)을 읽는다."""
        para = table = control = 0
        for child in container.iterchildren():
            name = _name(child)
            if name == "p":
                para += 1
                self._paragraph(child, f"{prefix}para:{para}")
            elif name == "tbl":
                table += 1
                self._table(child, f"{prefix}table:{table}")
            elif name in ("sdt", "customXml"):
                control += 1
                # 자동 목차는 본문 제목의 사본이고, 쪽 번호가 금액으로 읽힐 수 있어 넣지 않는다
                gallery = _val(child, "sdtPr/docPartObj/docPartGallery")
                if gallery != "Table of Contents":
                    content = child.find(f"{_W}sdtContent") if name == "sdt" else child
                    if content is not None:
                        self.story(content, f"{prefix}sdt:{control}/")

    def _boxes(self, boxes: list[Any], locator: str) -> None:
        for n, box in enumerate(boxes, start=1):
            self.story(box, f"{locator}/box:{n}/")

    def _paragraph(self, elem: Any, locator: str) -> None:
        from docx.text.paragraph import Paragraph

        boxes: list[Any] = []
        text = "".join(_inline(elem, boxes)).strip()
        if text:
            style = Paragraph(elem, self.document).style
            name = (style.name if style is not None else "") or ""
            heading = name.startswith(("Heading", "Title", "제목"))
            self._add("heading" if heading else "text", text, locator)
        self._boxes(boxes, locator)

    def _table(self, tbl: Any, locator: str) -> None:
        above: list[str] = []
        inner: list[tuple[str, list[Any], list[Any]]] = []
        for r_no, row in enumerate(_within(tbl, "tr", ("tbl",)), start=1):
            if row.find(f"{_W}trPr/{_W}del") is not None:
                continue  # 변경 추적으로 지운 행
            where = f"{locator}/r{r_no}"
            boxes: list[Any] = []
            nested: list[Any] = []
            cells = [""] * _count(row, "trPr/gridBefore")
            for tc in _within(row, "tc", ("tbl",)):
                span = max(_count(tc, "tcPr/gridSpan"), 1)
                if _val(tc, "tcPr/vMerge") in ("", "continue"):  # 위 칸과 합친 칸은 위의 글
                    start = len(cells)
                    copied = above[start : start + span]
                    cells += copied + [""] * (span - len(copied))
                    continue
                paragraphs = _within(tc, "p", ("tbl",))
                text = "\n".join("".join(_inline(p, boxes)) for p in paragraphs).strip()
                cells += [text] * span
                nested += _within(tc, "tbl", ("p",))
            above = cells
            if any(cells):
                self._add("table_row", " ".join(c for c in cells if c), where, cells)
            if nested or boxes:
                inner.append((where, nested, boxes))
        # 안쪽 표와 글상자는 바깥 표의 행이 끊기지 않게 표가 끝난 뒤에 놓는다
        for where, tables, found in inner:
            for n, table in enumerate(tables, start=1):
                self._table(table, f"{where}/table:{n}")
            self._boxes(found, where)


def parse_docx(data: bytes) -> ParsedContent:
    import docx
    from docx.oxml.parser import parse_xml

    document = docx.Document(io.BytesIO(data))
    body = document.element.body
    reader = _Reader(document)
    reader.story(body)
    roots = [body]

    parts = sorted(
        ((r.reltype.rsplit("/", 1)[-1], r.target_part) for r in document.part.rels.values()
         if not r.is_external),
        key=lambda item: str(item[1].partname),
    )  # fmt: skip
    for kind, tag in (("footnotes", "footnote"), ("endnotes", "endnote")):
        for _, part in (p for p in parts if p[0] == kind):
            root = parse_xml(part.blob)
            roots.append(root)
            for note in root.iterchildren(f"{_W}{tag}"):
                if note.get(f"{_W}type", "normal") == "normal":  # 구분선은 뺀다
                    reader.story(note, f"{tag}:{note.get(f'{_W}id')}/")
    # 머리글·바닥글은 쪽마다가 아니라 한 번만 넣는다 (첫 쪽·짝수 쪽용이 같은 글이면 하나만)
    for kind in ("header", "footer"):
        seen: set[tuple[str, ...]] = set()
        for _, part in (p for p in parts if p[0] == kind):
            start = len(reader.blocks)
            root = parse_xml(part.blob)
            reader.story(root, f"{kind}:{len(seen) + 1}/")
            texts = tuple(b.text for b in reader.blocks[start:])
            if not texts or texts in seen:
                del reader.blocks[start:]
                continue
            seen.add(texts)
            roots.append(root)

    warnings = []
    if any(next(root.iter(*(f"{_W}{t}" for t in _TRACKED)), None) is not None for root in roots):
        warnings.append(
            "변경 내용 추적이 남아 있는 문서입니다. 삽입한 글은 넣고 삭제한 글은 빼고 읽었으니 "
            "확정된 내용인지 원본에서 확인하세요"
        )
    return ParsedContent(blocks=reader.blocks, warnings=warnings)
