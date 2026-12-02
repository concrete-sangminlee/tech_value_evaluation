"""테스트용 문서 생성기. 모든 픽스처는 코드로 만든다 (실제 고객 자료를 저장소에 두지 않는다)."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Sequence
from xml.sax.saxutils import escape

HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
HS = "http://www.hancom.co.kr/hwpml/2011/section"


def make_pdf(pages: Sequence[Sequence[str]]) -> bytes:
    """pages: 쪽별 줄 목록. 빈 목록이면 텍스트 없는 쪽(스캔 문서 흉내)."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    font = "HYSMyeongJo-Medium"
    if font not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont(font))
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for lines in pages:
        c.setFont(font, 10)
        y = 800
        for line in lines:
            c.drawString(50, y, line)
            y -= 16
        if not lines:
            c.rect(100, 100, 200, 200)  # 그림만 있는 쪽
        c.showPage()
    c.save()
    return buf.getvalue()


def make_docx(
    heading: str, paragraphs: Sequence[str], table: Sequence[Sequence[str]] = ()
) -> bytes:
    import docx

    d = docx.Document()
    d.add_heading(heading, level=1)
    for p in paragraphs:
        d.add_paragraph(p)
    if table:
        t = d.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                t.cell(r, c).text = value
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def make_xlsx(sheets: dict[str, Sequence[Sequence[object]]]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet()
        assert ws is not None
        ws.title = name
        first = False
        for row in rows:
            ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _hwpx_p(text: str, inner: str = "") -> str:
    t = f"<hp:t>{escape(text)}</hp:t>" if text else ""
    return f"<hp:p><hp:run>{t}{inner}</hp:run></hp:p>"


def _hwpx_table(rows: Sequence[Sequence[str]]) -> str:
    trs = "".join(
        "<hp:tr>"
        + "".join(f"<hp:tc><hp:subList>{_hwpx_p(cell)}</hp:subList></hp:tc>" for cell in row)
        + "</hp:tr>"
        for row in rows
    )
    return f"<hp:tbl>{trs}</hp:tbl>"


def make_hwpx(
    paragraphs: Sequence[str],
    table: Sequence[Sequence[str]] = (),
    *,
    extra_xml_prolog: str = "",
) -> bytes:
    body = "".join(_hwpx_p(p) for p in paragraphs)
    if table:
        body += _hwpx_p("", _hwpx_table(table))
    section = (
        f'<?xml version="1.0" encoding="UTF-8"?>{extra_xml_prolog}'
        f'<hs:sec xmlns:hs="{HS}" xmlns:hp="{HP}">{body}</hs:sec>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), "application/hwp+zip")
        zf.writestr("Contents/section0.xml", section)
        zf.writestr("version.xml", '<?xml version="1.0"?><version/>')
    return buf.getvalue()


INCOME_STATEMENT_ROWS: list[list[object]] = [
    ["손익계산서"],
    ["(단위: 천원)"],
    ["과목", "주석", "2025", "2024"],
    ["Ⅰ. 매출액", None, 1_500_000, 1_200_000],
    ["Ⅱ. 매출원가", None, 900_000, 720_000],
    ["Ⅲ. 매출총이익", None, 600_000, 480_000],
    ["Ⅳ. 판매비와관리비", "5", 300_000, 250_000],
    ["  감가상각비", None, 45_000, 40_000],
    ["Ⅴ. 영업이익(손실)", None, 300_000, 230_000],
    ["Ⅵ. 당기순손실", None, "(20,000)", "△10,000"],
    ["기타 수익", None, 1_000, 2_000],
]

BALANCE_SHEET_ROWS: list[list[object]] = [
    ["재무상태표"],
    ["(단위: 천원)"],
    ["과목", "2025", "2024"],
    ["매출채권", 210_000, 180_000],
    ["재고자산", 150_000, 140_000],
    ["매입채무", 90_000, 80_000],
    ["자산총계", 2_000_000, 1_800_000],
]
