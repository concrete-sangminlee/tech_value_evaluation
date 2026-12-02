from __future__ import annotations

import io
import zipfile

import pytest

from tve_core.documents import (
    DocumentType,
    FileFormat,
    UnsafeDocumentError,
    UnsupportedFormatError,
    ingest,
)
from tve_core.documents.detect import detect_format
from tve_core.documents.parsers import HwpConverter
from tve_core.documents.safety import MAX_FILE_BYTES
from tve_core.security import DataClass

from .builders import (
    INCOME_STATEMENT_ROWS,
    make_docx,
    make_hwpx,
    make_pdf,
    make_xlsx,
)


def test_detect_formats() -> None:
    assert detect_format(make_pdf([["a"]]), "x.bin") == FileFormat.PDF
    assert detect_format(make_docx("h", ["p"]), "x.zip") == FileFormat.DOCX
    assert detect_format(make_xlsx({"s": [["a"]]}), "x") == FileFormat.XLSX
    assert detect_format(make_hwpx(["가"]), "x.zip") == FileFormat.HWPX
    assert detect_format("가나다".encode("cp949"), "memo.txt") == FileFormat.TXT
    assert (
        detect_format(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 10, "a.hwp") == FileFormat.HWP
    )
    assert detect_format(b"\x89PNG....", "a.png") == FileFormat.UNKNOWN


def test_pdf_pages_lines_and_scanned_page_warning() -> None:
    data = make_pdf([["기술설명서", "핵심 기술은 고체전해질 합성 공정이다."], [], ["3쪽 내용"]])
    doc = ingest(data, "기술설명서.pdf")
    assert doc.format == FileFormat.PDF
    assert doc.pages == 3
    assert doc.data_class == DataClass.C3  # 업로드 기본 등급
    assert [b.anchor.locator for b in doc.blocks] == ["p.1:l1", "p.1:l2", "p.3:l1"]
    assert doc.blocks[1].text == "핵심 기술은 고체전해질 합성 공정이다."
    assert any("2쪽" in w and "OCR" in w for w in doc.warnings)
    assert doc.id == ingest(data, "다른이름.pdf").id  # 내용 해시 기반 ID


def test_docx_headings_paragraphs_tables_in_order() -> None:
    data = make_docx(
        "사업계획서",
        ["1. 추진 배경", "매출 계획은 아래와 같다."],
        [["연도", "매출"], ["2027", "1,400"]],
    )
    doc = ingest(data, "plan.docx")
    kinds = [(b.kind, b.anchor.locator) for b in doc.blocks]
    assert kinds[0] == ("heading", "para:1")
    assert ("table_row", "table:1/r2") in kinds
    assert doc.blocks[-1].cells == ("2027", "1,400")
    assert doc.doc_type == DocumentType.BUSINESS_PLAN


def test_xlsx_rows_with_sheet_anchors() -> None:
    doc = ingest(make_xlsx({"손익계산서": INCOME_STATEMENT_ROWS}), "fs.xlsx")
    row = next(b for b in doc.blocks if b.text.startswith("Ⅰ. 매출액"))
    assert row.anchor.locator == "sheet:손익계산서!A4:D4"
    assert row.cells == ("Ⅰ. 매출액", "", "1500000", "1200000")
    assert doc.doc_type == DocumentType.FINANCIAL_STATEMENT


def test_xlsx_warns_about_uncached_formulas() -> None:
    doc = ingest(make_xlsx({"s": [["a", 1, 2], ["합계", "=B1+C1"]]}), "calc.xlsx")
    assert any("수식 1개" in w for w in doc.warnings)


def test_hwpx_paragraphs_and_table() -> None:
    data = make_hwpx(
        ["발명의 명칭: 고체전해질 제조방법", "청구항 1. 리튬 함유 전구체를 ..."],
        [["항목", "내용"], ["출원번호", "10-2024-0000000"]],
    )
    doc = ingest(data, "공보.hwpx")
    assert doc.format == FileFormat.HWPX
    texts = [(b.kind, b.text, b.anchor.locator) for b in doc.blocks]
    assert texts[0] == ("text", "발명의 명칭: 고체전해질 제조방법", "sec:0/para:1")
    assert ("table_row", "출원번호 10-2024-0000000", "sec:0/table:1/r2") in texts
    assert doc.doc_type == DocumentType.PATENT


def test_hwpx_rejects_entity_expansion() -> None:
    bomb = '<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
    with pytest.raises(Exception, match=r"(?i)entit|forbidden"):
        ingest(make_hwpx(["x"], extra_xml_prolog=bomb), "bomb.hwpx")


def test_text_cp949() -> None:
    doc = ingest("첫 줄\n\n둘째 줄".encode("cp949"), "memo.txt")
    assert [(b.text, b.anchor.locator) for b in doc.blocks] == [
        ("첫 줄", "line:1"),
        ("둘째 줄", "line:3"),
    ]


def test_size_limit() -> None:
    with pytest.raises(UnsafeDocumentError, match="너무 큽니다"):
        ingest(b"%PDF" + b"0" * MAX_FILE_BYTES, "big.pdf")


def test_zip_bomb_rejected() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", "<w/>")
        zf.writestr("huge.bin", b"\0" * (60 * 1024 * 1024))
    with pytest.raises(UnsafeDocumentError):
        ingest(buf.getvalue(), "bomb.docx")


def test_unknown_and_hwp_without_converter() -> None:
    with pytest.raises(UnsupportedFormatError, match="지원하지 않는"):
        ingest(b"\x89PNG....", "a.png")
    with pytest.raises(UnsupportedFormatError, match="HWPX"):
        ingest(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 10, "a.hwp")


def test_hwp_uses_converter() -> None:
    class FakeConverter(HwpConverter):
        def to_pdf(self, data: bytes) -> bytes:
            return make_pdf([["변환된 HWP 문서"]])

    doc = ingest(
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 10, "a.hwp", hwp_converter=FakeConverter()
    )
    assert doc.blocks[0].text == "변환된 HWP 문서"
    assert any("HWP를 PDF로 변환" in w for w in doc.warnings)


def test_classification_other_when_no_signal() -> None:
    doc = ingest("회의 메모\n점심 메뉴".encode(), "memo.txt")
    assert doc.doc_type == DocumentType.OTHER
    assert doc.type_confidence == 0.0
