"""자료 파싱 결함 회귀 시험: 말없이 빠지거나 바뀌는 글·숫자가 없어야 한다."""

from __future__ import annotations

import io
import logging
import re
import zipfile
from collections.abc import Callable
from datetime import date

import pytest
from fastapi.testclient import TestClient

from tve_core.auth import Role
from tve_core.documents import (
    HIDDEN_SHEET_MARK,
    Document,
    UnsafeDocumentError,
    UnsupportedFormatError,
    ingest,
)
from tve_core.documents.detect import detect_format
from tve_core.documents.models import FileFormat
from tve_core.documents.parsers import _display_scale
from tve_core.financials import extract_financials
from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .builders import HP, HS, INCOME_STATEMENT_ROWS, make_docx, make_hwpx, make_pdf, make_xlsx
from .test_workbench import PASSWORD, _login, service  # noqa: F401

FONT = "HYSMyeongJo-Medium"


def _texts(doc: Document) -> list[str]:
    return [b.text for b in doc.blocks]


def _at(doc: Document) -> dict[str, str]:
    found = {b.anchor.locator: b.text for b in doc.blocks}
    assert len(found) == len(doc.blocks), "위치가 겹치면 인용이 다른 글을 가리킨다"
    return found


def _rewrite(data: bytes, edit: Callable[[str, bytes], bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as out:
        for name in src.namelist():
            out.writestr(name, edit(name, src.read(name)))
    return buf.getvalue()


# --- HWPX -------------------------------------------------------------------


def _p(*inner: str) -> str:
    return "<hp:p>" + "".join(f"<hp:run>{x}</hp:run>" for x in inner) + "</hp:p>"


def _t(text: str) -> str:
    return f"<hp:t>{text}</hp:t>"


def _tc(*paragraphs: str, extra: str = "") -> str:
    return f"<hp:tc><hp:subList>{''.join(paragraphs)}</hp:subList>{extra}</hp:tc>"


def _tbl(*rows: str, caption: str = "") -> str:
    return f"<hp:tbl>{caption}{''.join(f'<hp:tr>{r}</hp:tr>' for r in rows)}</hp:tbl>"


def _hwpx(body: str) -> Document:
    section = f'<hs:sec xmlns:hs="{HS}" xmlns:hp="{HP}">{body}</hs:sec>'.encode()
    data = _rewrite(make_hwpx(["x"]), lambda n, b: section if "section0" in n else b)
    return ingest(data, "자료.hwpx")


def test_hwpx_reads_text_after_inline_elements() -> None:
    doc = _hwpx(
        _p(_t("매출은 <hp:markpenBegin/>1,200백만원<hp:markpenEnd/>이고 이익률 8%"))
        + _p(_t("비용은 <hp:strong>700</hp:strong>백만원"))
        + _p(_t('과목<hp:tab width="4000"/>2025<hp:tab/>2024'))
        + _p(_t("첫 줄<hp:lineBreak/>둘째 300억원<hp:nbSpace/>이상"))
    )
    assert _texts(doc) == [
        "매출은 1,200백만원이고 이익률 8%",
        "비용은 700백만원",
        "과목\t2025\t2024",
        "첫 줄\n둘째 300억원 이상",
    ]
    assert doc.warnings == []


def test_hwpx_leaves_out_tracked_deletions() -> None:
    doc = _hwpx(
        _p(
            _t("매출 <hp:deleteBegin/>1,000"),
            _t("원<hp:deleteEnd/><hp:insertBegin/>1,200<hp:insertEnd/>백만원"),
        )
        + _p(_t("다음 문단"))
    )
    assert _texts(doc) == ["매출 1,200백만원", "다음 문단"]
    assert any("변경 내용 추적" in w for w in doc.warnings)


def test_hwpx_cells_keep_lines_apart_and_nested_tables_are_read() -> None:
    nested = _tbl(_tc(_p(_t("안쪽 매출"))) + _tc(_p(_t("9,999"))))
    doc = _hwpx(
        _p(
            _tbl(
                _tc(_p(_t("매출액")), _p(_t("매출원가"))) + _tc(_p(_t("1,200")), _p(_t("700"))),
                _tc(_p(_t("바깥"), nested)) + _tc(_p()),
                _tc(_p(_t("끝 행"))) + _tc(_p()),
            )
        )
        + _p(_tbl(_tc(_p(_t("다음 표")))))
    )
    assert doc.blocks[0].cells == ("매출액\n매출원가", "1,200\n700")
    assert doc.blocks[1].cells == ("바깥", "")
    assert list(_at(doc).items())[1:] == [
        ("sec:0/table:1/r2", "바깥"),
        ("sec:0/table:1/r3", "끝 행"),
        ("sec:0/table:1/r2/table:1/r1", "안쪽 매출 9,999"),
        ("sec:0/table:2/r1", "다음 표"),  # 안쪽 표가 바깥 표의 번호를 밀지 않는다
    ]


def test_hwpx_merged_cells_keep_columns_in_place() -> None:
    def cell(text: str, column: int, span: int = 1) -> str:
        where = f'<hp:cellAddr colAddr="{column}" rowAddr="0"/><hp:cellSpan colSpan="{span}"/>'
        return _tc(_p(_t(text)), extra=where)

    doc = _hwpx(
        _p(
            _tbl(
                cell("과목", 0) + cell("2025", 1, 2) + cell("2024", 3, 2),
                cell("1,200", 2) + cell("700", 4),  # 첫 열은 위 칸과 세로로 합쳐져 없다
                cell("이상한 열", 99_999_999),
            )
        )
    )
    assert [b.cells for b in doc.blocks] == [
        ("과목", "2025", "", "2024", ""),
        ("", "", "1,200", "", "700"),
        ("이상한 열",),
    ]


def test_hwpx_notes_boxes_and_headers_do_not_join_the_sentence() -> None:
    def ctrl(tag: str, text: str) -> str:
        return f"<hp:ctrl><hp:{tag}><hp:subList>{_p(_t(text))}</hp:subList></hp:{tag}></hp:ctrl>"

    box = f"<hp:rect><hp:drawText><hp:subList>{_p(_t('상자 777억원'))}</hp:subList></hp:drawText>"
    caption = f"<hp:caption><hp:subList>{_p(_t('(단위: 천원)'))}</hp:subList></hp:caption>"
    noted = _p(_t("5"), ctrl("footNote", "칸 각주"))
    doc = _hwpx(
        _p(ctrl("header", "머리글"), _t("매출은 100"), ctrl("footNote", "2024년 기준"), _t("억원"))
        + _p(_t("둘째"), box + "</hp:rect>", ctrl("endNote", "미주 글"))
        + _p(_tbl(_tc(noted, noted), caption=caption))
    )
    assert _at(doc) == {
        "sec:0/para:1": "매출은 100억원",
        "sec:0/para:1/header:1/para:1": "머리글",
        "sec:0/para:1/footnote:1/para:1": "2024년 기준",
        "sec:0/para:2": "둘째",
        "sec:0/para:2/box:1/para:1": "상자 777억원",
        "sec:0/para:2/endnote:1/para:1": "미주 글",
        "sec:0/table:1/caption:1/para:1": "(단위: 천원)",
        "sec:0/table:1/r1": "5\n5",
        "sec:0/table:1/r1/footnote:1/para:1": "칸 각주",
        "sec:0/table:1/r1/footnote:2/para:1": "칸 각주",
    }


# --- XLSX -------------------------------------------------------------------


def test_xlsx_does_not_trust_a_wrong_dimension_tag() -> None:
    good = make_xlsx({"손익": INCOME_STATEMENT_ROWS})
    bad = _rewrite(good, lambda _, b: re.sub(rb'<dimension ref="[^"]*"', b'<dimension ref="A1"', b))
    assert bad != good
    assert ingest(bad, "a.xlsx").blocks == ingest(good, "a.xlsx").blocks


def _workbook(edit: Callable[..., None]) -> Document:
    from openpyxl import Workbook

    wb = Workbook()
    edit(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return ingest(buf.getvalue(), "재무.xlsx")


@pytest.mark.parametrize("state", ["hidden", "veryHidden"])
def test_xlsx_hidden_sheet_is_marked(state: str) -> None:
    def edit(wb) -> None:  # type: ignore[no-untyped-def]
        old = wb.active
        old.title = "구버전"
        old.append(["매출액", 900])
        old.sheet_state = state
        wb.create_sheet("빈 시트").sheet_state = "hidden"
        wb.create_sheet("손익계산서").append(["매출액", 1200])
        wb.active = 2

    doc = _workbook(edit)
    assert HIDDEN_SHEET_MARK == "(숨은 시트)"
    assert _at(doc) == {
        "sheet:구버전 (숨은 시트)!A1:B1": "매출액 900",
        "sheet:손익계산서!A1:B1": "매출액 1200",
    }
    (warning,) = doc.warnings
    assert "숨은 시트" in warning and "구버전" in warning and "빈 시트" not in warning


def test_xlsx_warns_when_the_cell_format_scales_amounts() -> None:
    def edit(wb) -> None:  # type: ignore[no-untyped-def]
        ws = wb.active
        ws.title = "손익"
        for row in (["(단위: 원)"], ["매출액", 1_500_000_000, 1_200_000_000], ["비율", 1200]):
            ws.append(row)
        ws["B2"].number_format = ws["C2"].number_format = "#,##0,,"
        ws["B3"].number_format = "#,##0"

    doc = _workbook(edit)
    assert doc.blocks[1].cells == ("매출액", "1500000000", "1200000000")  # 저장된 값 그대로
    (warning,) = doc.warnings
    assert "'손익'" in warning and "2개(B2 등)" in warning
    assert "백만 단위" in warning and "1,000,000배" in warning


def test_xlsx_reads_scaled_amounts_as_shown_when_the_unit_agrees() -> None:
    """실제 회사의 실적 파일은 원으로 저장하고 '(단위: 백만원)' 아래에 백만 단위로 줄여 보인다."""

    def edit(wb) -> None:  # type: ignore[no-untyped-def]
        ws = wb.active
        for row in (["(단위: 백만원)"], ["매출액", 1_500_400_000, -1_200_000_000]):
            ws.append(row)
        ws["B2"].number_format = "#,##0.0,,"
        ws["C2"].number_format = "#,##0,,"

    doc = _workbook(edit)
    assert doc.blocks[1].cells == ("매출액", "1500.4", "-1200") and not doc.warnings


@pytest.mark.parametrize(
    ("value", "number_format", "scale"),
    [
        (1e9, "General", 0),
        (1e9, "#,##0", 0),
        (1e9, "#,##0.00;[Red]-#,##0.00", 0),
        (1e9, "#,##0,", 1),
        (1e9, "#,##0.0,,", 2),
        (1e9, "0,,.0", 2),
        (1e9, '_-* #,##0,,_-;-* #,##0_-;_-* "-"_-', 2),
        (-1e9, "#,##0,,;(#,##0)", 0),
        (-1e9, "#,##0;(#,##0,)", 1),
        (1e9, '#,##0"원, 약;"', 0),
        (1e9, '#,##0, "천원"', 1),
        (5e3, '[>=1000000]0.0,,"M";[>=1000]0,"K";0', 1),
        (5.0, '[>=1000000]0.0,,"M";[>=1000]0,"K";0', 0),
    ],
)
def test_display_scale(value: float, number_format: str, scale: int) -> None:
    assert _display_scale(value, number_format) == scale


def test_xlsx_with_a_wrong_style_number_is_still_read() -> None:
    data = _rewrite(
        make_xlsx({"s": [["매출액", 1200]]}),
        lambda n, b: b.replace(b'<c r="B1"', b'<c r="B1" s="99"') if "sheet1" in n else b,
    )
    assert ingest(data, "a.xlsx").blocks[0].cells == ("매출액", "1200")


# --- 텍스트·CSV -------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["utf-8", "cp949"])
def test_long_korean_text_is_accepted_wherever_the_sample_is_cut(encoding: str) -> None:
    body = "고체전해질 합성 공정 매출은 증가하였다. 시장 자료 요약\n" * 200
    for shift in range(6):
        data = ("a" * shift + body).encode(encoding)
        assert detect_format(data, "메모.txt") == FileFormat.TXT, shift


def test_short_text_with_a_broken_ending_is_still_refused() -> None:
    with pytest.raises(UnsupportedFormatError):
        ingest("한글".encode()[:-1], "메모.txt")


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp949"])
@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
def test_csv_statement_is_split_into_columns(encoding: str, delimiter: str) -> None:
    rows = [
        ["손익계산서"],
        ["(단위: 백만원)"],
        ["과목", "주석", "2025", "2024"],
        ["매출액", "", '"1,500"', '"1,200"'],
        [],
        ['"매출\n원가"', "", "900", "700"],
        ["끝", "", ""],
    ]
    text = "\r\n".join(delimiter.join(r) for r in rows)
    doc = ingest(text.encode(encoding), "손익.CSV")
    assert [(b.anchor.locator, b.cells) for b in doc.blocks] == [
        ("line:1", ("손익계산서",)),
        ("line:2", ("(단위: 백만원)",)),
        ("line:3", ("과목", "주석", "2025", "2024")),
        ("line:4", ("매출액", "", "1,500", "1,200")),
        ("line:6", ("매출\n원가", "", "900", "700")),
        ("line:8", ("끝",)),
    ]
    revenue = extract_financials(doc).get("revenue", "2025")
    assert revenue is not None and revenue.value == 1500


# --- DOCX -------------------------------------------------------------------

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def _r(text: str) -> str:
    return f"<w:r><w:t>{text}</w:t></w:r>"


def _wp(*inner: str) -> str:
    return f"<w:p>{''.join(inner)}</w:p>"


def _docx(body: str, edit: Callable[..., None] | None = None) -> Document:
    """body를 본문 맨 앞에 넣은 DOCX."""
    import docx
    from docx.oxml.parser import parse_xml

    d = docx.Document()
    root = parse_xml(f'<w:body xmlns:w="{W}" xmlns:mc="{MC}">{body}</w:body>')
    for n, child in enumerate(list(root)):
        d.element.body.insert(n, child)
    if edit:
        edit(d)
    buf = io.BytesIO()
    d.save(buf)
    return ingest(buf.getvalue(), "자료.docx")


def test_docx_reads_tracked_changes_and_content_controls() -> None:
    placeholder = "<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>{}</w:sdtContent>"
    toc = (
        "<w:sdt><w:sdtPr><w:docPartObj><w:docPartGallery w:val='Table of Contents'/>"
        f"</w:docPartObj></w:sdtPr><w:sdtContent>{_wp(_r('매출액 5'))}</w:sdtContent></w:sdt>"
    )
    doc = _docx(
        _wp(
            _r("매출은 "),
            "<w:del><w:r><w:delText>1,000</w:delText></w:r></w:del>",
            f"<w:moveFrom>{_r('3,000')}</w:moveFrom><w:ins>{_r('1,200')}</w:ins>",
            _r("백만원이다"),
        )
        + toc
        + f"<w:sdt><w:sdtContent>{_wp(_r('양식 문단 55'))}</w:sdtContent></w:sdt>"
        + _wp(
            _r("규모는 "),
            f"<w:sdt><w:sdtContent>{_r('3,400억원')}</w:sdtContent></w:sdt>",
            f"<w:smartTag>{_r('이다')}</w:smartTag>",
            placeholder.format(_r("여기를 누르세요")) + "</w:sdt>",
        )
    )
    assert _at(doc) == {
        "para:1": "매출은 1,200백만원이다",
        "sdt:2/para:1": "양식 문단 55",
        "para:2": "규모는 3,400억원이다",
    }
    (warning,) = doc.warnings
    assert "변경 내용 추적" in warning


def test_docx_text_box_is_read_once_and_apart() -> None:
    inner = f"<w:txbxContent>{_wp(_r('상자 777억원'))}</w:txbxContent>"
    box = (
        f"<w:r><mc:AlternateContent><mc:Choice Requires='wps'>{inner}</mc:Choice>"
        f"<mc:Fallback><w:pict>{inner}</w:pict></mc:Fallback></mc:AlternateContent></w:r>"
    )
    doc = _docx(_wp(_r("매출 "), box, _r("100")))
    assert _at(doc) == {"para:1": "매출 100", "para:1/box:1/para:1": "상자 777억원"}


def test_docx_tables_keep_columns_and_nested_tables() -> None:
    def tc(content: str, props: str = "") -> str:
        return f"<w:tc><w:tcPr>{props}</w:tcPr>{content}</w:tc>"

    nested = f"<w:tbl><w:tr>{tc(_wp(_r('안쪽 매출')))}{tc(_wp(_r('9,999')))}</w:tr></w:tbl>"
    span = '<w:gridSpan w:val="2"/>'
    merged = '<w:vMerge w:val="restart"/>'
    control = f"<w:sdt><w:sdtContent>{_wp(_r('양식'))}</w:sdtContent></w:sdt>"
    doc = _docx(
        "<w:tbl>"
        f"<w:tr>{tc(_wp(_r('과목')), merged)}{tc(_wp(_r('2025')), span)}</w:tr>"
        f"<w:tr>{tc(_wp(), '<w:vMerge/>')}{tc(_wp())}{tc(_wp(_r('1,2')) + _wp(_r('700')))}</w:tr>"
        f"<w:tr>{tc(_wp(_r('바깥')) + nested + _wp())}"
        f"{tc(control, span)}</w:tr>"
        f"<w:tr><w:trPr><w:gridBefore w:val='1'/></w:trPr>{tc(_wp(_r('밀린')), span)}</w:tr>"
        f"<w:tr><w:trPr><w:del/></w:trPr>{tc(_wp(_r('지운 행')))}</w:tr>"
        "</w:tbl>" + _wp() + f"<w:tbl><w:tr>{tc(_wp(_r('다음 표')))}</w:tr></w:tbl>"
    )
    assert [(b.anchor.locator, b.cells) for b in doc.blocks] == [
        ("table:1/r1", ("과목", "2025", "2025")),
        ("table:1/r2", ("과목", "", "1,2\n700")),
        ("table:1/r3", ("바깥", "양식", "양식")),
        ("table:1/r4", ("", "밀린", "밀린")),
        ("table:1/r3/table:1/r1", ("안쪽 매출", "9,999")),
        ("table:2/r1", ("다음 표",)),
    ]


def test_docx_headers_footers_and_footnotes_are_read_once() -> None:
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part

    def edit(d) -> None:  # type: ignore[no-untyped-def]
        d.sections[0].header.paragraphs[0].text = "(단위: 천원)"
        d.sections[0].footer.paragraphs[0].text = "가상기업"
        d.sections[0].different_first_page_header_footer = True
        d.sections[0].first_page_header.paragraphs[0].text = "(단위: 천원)"
        notes = (
            f'<w:footnotes xmlns:w="{W}"><w:footnote w:type="separator" w:id="0">{_wp(_r("---"))}'
            f'</w:footnote><w:footnote w:id="2">{_wp(_r("시장은 5조원"))}</w:footnote>'
            "</w:footnotes>"
        )
        kind = "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"
        part = Part(PackURI("/word/footnotes.xml"), kind, notes.encode(), d.part.package)
        d.part.relate_to(part, RT.FOOTNOTES)

    doc = _docx(_wp(_r("본문")), edit)
    assert _at(doc) == {
        "para:1": "본문",
        "footnote:2/para:1": "시장은 5조원",
        "header:1/para:1": "(단위: 천원)",
        "footer:1/para:1": "가상기업",
    }
    assert doc.warnings == []


# --- PDF --------------------------------------------------------------------


def _pdf(*draw: Callable[..., None], **options: object) -> bytes:
    from reportlab.pdfgen import canvas

    make_pdf([["글꼴 등록"]])
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(595, 842), **options)
    for page in draw:
        c.setFont(FONT, 10)
        page(c)
        c.showPage()
    c.save()
    return buf.getvalue()


@pytest.mark.parametrize("angle", [90, -90])
def test_pdf_sideways_table_is_stood_up(angle: int) -> None:
    lines = ["(단위: 백만원)", "과목 2025 2024", "매출액 1,520 1,234", "매출원가 700 600"]

    def draw(c) -> None:  # type: ignore[no-untyped-def]
        c.drawString(50, 800, "1. 요약 재무")
        c.saveState()
        c.translate(300, 400)
        c.rotate(angle)
        c.setFont(FONT, 10)
        for n, line in enumerate(lines):
            c.drawString(0, -16 * n, line)
        c.restoreState()

    doc = ingest(_pdf(draw), "보고서.pdf")
    assert _texts(doc) == ["1. 요약 재무", *lines]
    assert [b.anchor.locator for b in doc.blocks] == [f"p.1:l{n}" for n in range(1, 6)]
    (warning,) = doc.warnings
    assert warning.startswith("1쪽") and "옆으로 누운" in warning


def _image(c, x: float, y: float, w: float, h: float) -> None:  # type: ignore[no-untyped-def]
    from PIL import Image
    from reportlab.lib.utils import ImageReader

    c.drawImage(ImageReader(Image.new("RGB", (20, 20), "gray")), x, y, w, h)


def test_pdf_scanned_pages_with_a_printed_footer_are_warned() -> None:
    def scan(c) -> None:  # type: ignore[no-untyped-def]
        _image(c, 0, 0, 595, 842)
        c.drawString(250, 20, "가상회계법인 - 1 -")

    def strips(c) -> None:  # type: ignore[no-untyped-def]
        for n in range(4):
            _image(c, 0, n * 200, 595, 200)
        c.drawString(250, 20, "- 2 -")

    def background(c) -> None:  # type: ignore[no-untyped-def]
        _image(c, 0, 0, 595, 842)
        c.drawString(50, 700, "그림 바탕 위에 본문이 충분히 있는 쪽은 스캔한 쪽이 아니다. " * 3)

    def logo(c) -> None:  # type: ignore[no-untyped-def]
        _image(c, 50, 700, 100, 50)
        c.drawString(50, 500, "표지")

    def blank(c) -> None:  # type: ignore[no-untyped-def]
        c.rect(100, 100, 200, 200)

    doc = ingest(_pdf(scan, strips, background, logo, scan, blank, blank), "감사보고서.pdf")
    empty, scanned = doc.warnings
    assert empty.startswith("6~7쪽에 텍스트가 없습니다") and "OCR" in empty
    assert scanned.startswith("1~2쪽, 5쪽은") and "스캔 쪽일 수 있음" in scanned


# --- 읽을 수 없는 파일 ------------------------------------------------------


def _password_pdf() -> bytes:
    from reportlab.lib.pdfencrypt import StandardEncryption

    return _pdf(lambda c: c.drawString(50, 800, "비밀"), encrypt=StandardEncryption("pw"))


def _bad_crc(data: bytes) -> bytes:
    """압축하지 않고 담은 본문의 한 글자를 바꿔 검사 값이 어긋나게 한다."""
    assert data.count("원본 글".encode()) == 1
    return data.replace("원본 글".encode(), "바뀐 글".encode())


OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600

UNREADABLE: dict[str, tuple[str, Callable[[], bytes], str]] = {
    "암호 PDF": ("a.pdf", _password_pdf, "암호가 걸린 파일"),
    "잘린 PDF": ("a.pdf", lambda: make_pdf([["가"] * 30])[:900], "손상"),
    "깨진 시트": (
        "a.xlsx",
        lambda: _rewrite(make_xlsx({"s": [[1]]}), lambda n, b: b[:60] if "sheet1" in n else b),
        "손상",
    ),
    "깨진 본문": (
        "a.docx",
        lambda: _rewrite(make_docx("h", ["p"]), lambda n, b: b[:99] if "document.xml" in n else b),
        "손상",
    ),
    "XML 아닌 구역": (
        "a.hwpx",
        lambda: _rewrite(make_hwpx(["x"]), lambda n, b: b"\x01\x02" if "section0" in n else b),
        "손상",
    ),
    "검사 값 오류": ("a.hwpx", lambda: _bad_crc(make_hwpx(["원본 글"])), "손상"),
    "잘린 압축": ("a.xlsx", lambda: make_xlsx({"s": [[1]]})[:-200], "손상"),
    "암호 오피스": (
        "a.xlsx",
        lambda: OLE + "EncryptedPackage".encode("utf-16-le"),
        "암호가 걸린 파일",
    ),
    "옛 형식": ("a.xlsx", lambda: OLE, "암호가 걸렸거나 옛 형식"),
}


@pytest.mark.parametrize("case", UNREADABLE)
def test_unreadable_files_explain_themselves(case: str, caplog: pytest.LogCaptureFixture) -> None:
    filename, build, message = UNREADABLE[case]
    with (
        caplog.at_level(logging.WARNING, logger="tve.documents"),
        pytest.raises(ValueError, match=message) as info,
    ):
        ingest(build(), filename)
    assert "다시" in str(info.value) or "올려" in str(info.value)
    if message == "손상":
        (record,) = caplog.records
        assert record.name == "tve.documents" and record.exc_info is None
        assert vars(record)["error_type"]


def test_entity_declaration_message_is_korean() -> None:
    with pytest.raises(UnsafeDocumentError, match="엔티티"):
        ingest(make_hwpx(["x"], extra_xml_prolog='<!DOCTYPE x [<!ENTITY a "b">]>'), "a.hwpx")


def test_upload_shows_the_reason_instead_of_a_server_error(
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.create_user("kim", "김평가", PASSWORD, [Role.EVALUATOR])
    pid = service.create_project(kim, "가상 과제", date(2026, 12, 31))
    client = TestClient(create_app(service), follow_redirects=False, raise_server_exceptions=False)
    _login(client, "kim")
    page = client.get(f"/projects/{pid}").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page)
    assert csrf
    for filename, build, message in UNREADABLE.values():
        r = client.post(
            f"/projects/{pid}/documents",
            data={"csrf": csrf.group(1)},
            files={"file": (filename, build())},
        )
        assert r.status_code == 303, filename
        assert message in client.get(r.headers["location"]).text
    assert service.documents(kim, pid) == []

    # 정상 파일은 새 위치 표기까지 그대로 저장되고 화면에 나온다
    csv = '과목,2025,2024\n매출액,,"1,200"\n'.encode("cp949")
    doc = service.upload(kim, pid, "손익.csv", csv)
    saved = service.documents(kim, pid)[0]
    assert saved.blocks == doc.blocks
    assert saved.blocks[1].cells == ("매출액", "", "1,200")
    assert client.get(f"/projects/{pid}/documents/{doc.id}?at=line:2").status_code == 200
