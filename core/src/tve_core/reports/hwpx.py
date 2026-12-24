"""보고서 HWPX (한글 개방형 문서, OWPML) 내보내기 — 시험용.

구조(ZIP 패키지·XML 네임스페이스·매니페스트)는 KS X 6101(OWPML)에 맞추고 `validate_hwpx`로
검사한다. 한글 프로그램에서 열리는지와 서식(글꼴·표 테두리)은 확인하지 못했다 (docs/PHASE_D.md
D4). 기관이 요청하면 한글에서 열어 보며 header.xml의 서식 정의를 보완한다. 공식 제출본은 DOCX다.
"""

from __future__ import annotations

import io
import zipfile
from xml.sax.saxutils import escape as _xml_escape

from defusedxml import ElementTree as SafeET
from tve_engine.models import ValuationInput, ValuationResult

from .builder import evidence_numbers
from .models import ReportDraft, strip_control
from .placeholders import Resolver
from .render import FONT, SIGNATURE_COLUMNS, banner, cover_lines, render_text, signature_rows
from .spec import ReportSpec

MIMETYPE = "application/hwp+zip"
NS = {
    "ha": "http://www.hancom.co.kr/hwpml/2011/app",
    "hp": "http://www.hancom.co.kr/hwpml/2011/paragraph",
    "hs": "http://www.hancom.co.kr/hwpml/2011/section",
    "hh": "http://www.hancom.co.kr/hwpml/2011/head",
    "hc": "http://www.hancom.co.kr/hwpml/2011/core",
    "hv": "http://www.hancom.co.kr/hwpml/2011/version",
    "opf": "http://www.idpf.org/2007/opf/",
    "ocf": "urn:oasis:names:tc:opendocument:xmlns:container",
    "odf": "urn:oasis:names:tc:opendocument:xmlns:manifest:1.0",
}
XMLNS = " ".join(f'xmlns:{k}="{v}"' for k, v in NS.items() if k not in ("ocf", "odf"))
DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
REQUIRED = (
    "mimetype",
    "version.xml",
    "META-INF/container.xml",
    "META-INF/manifest.xml",
    "Contents/content.hpf",
    "Contents/header.xml",
    "Contents/section0.xml",
)
# 문단·글자 모양 ID (header.xml에 정의)
CHAR_NORMAL, CHAR_BOLD, CHAR_TITLE = 0, 1, 2
PARA_NORMAL = 0


class HwpxError(ValueError):
    pass


class _Section:
    def __init__(self) -> None:
        self.parts: list[str] = []
        self._id = 0

    def _next(self) -> int:
        self._id += 1
        return self._id

    def para(self, text: str, char: int = CHAR_NORMAL) -> None:
        self.parts.append(self._para_xml(text, char))

    def _para_xml(self, text: str, char: int = CHAR_NORMAL) -> str:
        return (
            f'<hp:p id="{self._next()}" paraPrIDRef="{PARA_NORMAL}" styleIDRef="0" '
            f'pageBreak="0" columnBreak="0" merged="0">'
            f'<hp:run charPrIDRef="{char}"><hp:t>{escape(text)}</hp:t></hp:run></hp:p>'
        )

    def table(self, columns: list[str], rows: list[list[str]]) -> None:
        n_cols = len(columns)
        all_rows = [columns, *[(r + [""] * n_cols)[:n_cols] for r in rows]]
        width = 42520 // max(n_cols, 1)  # A4 본문 폭(HWPUNIT)을 열 수로 나눈다
        trs = []
        for r, row in enumerate(all_rows):
            tcs = []
            for c, cell in enumerate(row):
                char = CHAR_BOLD if r == 0 else CHAR_NORMAL
                tcs.append(
                    f'<hp:tc name="" header="{int(r == 0)}" hasMargin="0" protect="0" '
                    f'editable="0" dirty="0" borderFillIDRef="2">'
                    f'<hp:subList id="" textDirection="HORIZONTAL" lineWrap="BREAK" '
                    f'vertAlign="CENTER">{self._para_xml(cell, char)}</hp:subList>'
                    f'<hp:cellAddr colAddr="{c}" rowAddr="{r}"/>'
                    f'<hp:cellSpan colSpan="1" rowSpan="1"/>'
                    f'<hp:cellSz width="{width}" height="1000"/>'
                    f'<hp:cellMargin left="510" right="510" top="141" bottom="141"/></hp:tc>'
                )
            trs.append(f"<hp:tr>{''.join(tcs)}</hp:tr>")
        tbl = (
            f'<hp:tbl id="{self._next()}" zOrder="0" numberingType="TABLE" '
            f'textWrap="TOP_AND_BOTTOM" pageBreak="CELL" repeatHeader="1" '
            f'rowCnt="{len(all_rows)}" colCnt="{n_cols}" cellSpacing="0" borderFillIDRef="2" '
            f'noAdjust="0"><hp:sz width="{width * n_cols}" widthRelTo="ABSOLUTE" '
            f'height="{1000 * len(all_rows)}" heightRelTo="ABSOLUTE" protect="0"/>'
            f'<hp:pos treatAsChar="1" affectLSpacing="0" flowWithText="1" allowOverlap="0" '
            f'holdAnchorAndSO="0" vertRelTo="PARA" horzRelTo="COLUMN" vertAlign="TOP" '
            f'horzAlign="LEFT" vertOffset="0" horzOffset="0"/>{"".join(trs)}</hp:tbl>'
        )
        self.parts.append(
            f'<hp:p id="{self._next()}" paraPrIDRef="{PARA_NORMAL}" styleIDRef="0" '
            f'pageBreak="0" columnBreak="0" merged="0"><hp:run charPrIDRef="{CHAR_NORMAL}">'
            f"{tbl}<hp:t/></hp:run></hp:p>"
        )

    def xml(self) -> str:
        page = (
            '<hp:p id="0" paraPrIDRef="0" styleIDRef="0" pageBreak="0" columnBreak="0" '
            'merged="0"><hp:run charPrIDRef="0"><hp:secPr id="" textDirection="HORIZONTAL" '
            'spaceColumns="1134" tabStop="8000" outlineShapeIDRef="1" memoShapeIDRef="0" '
            'textVerticalWidthHead="0" masterPageCnt="0"><hp:pagePr landscape="WIDELY" '
            'width="59528" height="84186" gutterType="LEFT_ONLY"><hp:margin header="4252" '
            'footer="4252" gutter="0" left="8504" right="8504" top="5668" bottom="4252"/>'
            "</hp:pagePr></hp:secPr><hp:t/></hp:run></hp:p>"
        )
        return f"{DECL}<hs:sec {XMLNS}>{page}{''.join(self.parts)}</hs:sec>"


def _header_xml() -> str:
    fonts = "".join(
        f'<hh:fontface lang="{lang}" fontCnt="1"><hh:font id="0" face="{FONT}" type="TTF" '
        f'isEmbedded="0"/></hh:fontface>'
        for lang in ("HANGUL", "LATIN", "HANJA", "JAPANESE", "OTHER", "SYMBOL", "USER")
    )

    def char(i: int, height: int, bold: bool) -> str:
        refs = 'hangul="0" latin="0" hanja="0" japanese="0" other="0" symbol="0" user="0"'
        return (
            f'<hh:charPr id="{i}" height="{height}" textColor="#000000" shadeColor="none" '
            f'useFontSpace="0" useKerning="0" symMark="NONE" borderFillIDRef="1">'
            f"<hh:fontRef {refs}/><hh:ratio {refs.replace('0', '100')}/>"
            f"<hh:spacing {refs}/><hh:relSz {refs.replace('0', '100')}/>"
            f"<hh:offset {refs}/>{'<hh:bold/>' if bold else ''}</hh:charPr>"
        )

    border = "".join(
        f'<hh:borderFill id="{i}" threeD="0" shadow="0" centerLine="NONE" '
        'breakCellSeparateLine="0">'
        + "".join(
            f'<hh:{side} type="{kind}" width="0.12 mm" color="#000000"/>'
            for side in ("leftBorder", "rightBorder", "topBorder", "bottomBorder")
        )
        + "</hh:borderFill>"
        for i, kind in ((1, "NONE"), (2, "SOLID"))
    )
    return (
        f'{DECL}<hh:head {XMLNS} version="1.4" secCnt="1">'
        '<hh:beginNum page="1" footnote="1" endnote="1" pic="1" tbl="1" equation="1"/>'
        f'<hh:refList><hh:fontfaces itemCnt="7">{fonts}</hh:fontfaces>'
        f'<hh:borderFills itemCnt="2">{border}</hh:borderFills>'
        f'<hh:charProperties itemCnt="3">{char(CHAR_NORMAL, 1000, False)}'
        f"{char(CHAR_BOLD, 1000, True)}{char(CHAR_TITLE, 1600, True)}</hh:charProperties>"
        '<hh:paraProperties itemCnt="1"><hh:paraPr id="0" tabPrIDRef="0" condense="0" '
        'fontLineHeight="0" snapToGrid="1" suppressLineNumbers="0" checked="0">'
        '<hh:align horizontal="JUSTIFY" vertical="BASELINE"/>'
        '<hh:lineSpacing type="PERCENT" value="160" unit="HWPUNIT"/></hh:paraPr>'
        "</hh:paraProperties>"
        '<hh:styles itemCnt="1"><hh:style id="0" type="PARA" name="바탕글" engName="Normal" '
        'paraPrIDRef="0" charPrIDRef="0" nextStyleIDRef="0" langID="1042" lockForm="0"/>'
        "</hh:styles></hh:refList></hh:head>"
    )


def _package_files(section: str, title: str) -> dict[str, str]:
    return {
        "version.xml": (
            f'{DECL}<hv:HCFVersion xmlns:hv="{NS["hv"]}" tagetApplication="WORDPROCESSOR" '
            'major="5" minor="1" micro="0" buildNumber="0" os="1" xmlVersion="1.4" '
            'application="tve-workbench" appVersion="1"/>'
        ),
        "META-INF/container.xml": (
            f'{DECL}<ocf:container xmlns:ocf="{NS["ocf"]}" xmlns:hpf="http://www.hancom.co.kr/'
            'schema/2011/hpf"><ocf:rootfiles><ocf:rootfile full-path="Contents/content.hpf" '
            'media-type="application/hwpml-package+xml"/></ocf:rootfiles></ocf:container>'
        ),
        "META-INF/manifest.xml": f'{DECL}<odf:manifest xmlns:odf="{NS["odf"]}"/>',
        "Contents/content.hpf": (
            f'{DECL}<opf:package {XMLNS} version="" unique-identifier="" id="">'
            f"<opf:metadata><opf:title>{escape(title)}</opf:title><opf:language>ko"
            "</opf:language></opf:metadata><opf:manifest>"
            '<opf:item id="header" href="Contents/header.xml" media-type="application/xml"/>'
            '<opf:item id="section0" href="Contents/section0.xml" '
            'media-type="application/xml"/></opf:manifest>'
            '<opf:spine><opf:itemref idref="header" linear="yes"/>'
            '<opf:itemref idref="section0" linear="yes"/></opf:spine></opf:package>'
        ),
        "Contents/header.xml": _header_xml(),
        "Contents/section0.xml": section,
    }


def escape(text: str) -> str:
    """XML 이스케이프 + XML에 넣을 수 없는 제어 문자 제거."""
    return _xml_escape(strip_control(text))


def render_hwpx(
    draft: ReportDraft,
    spec: ReportSpec,
    inp: ValuationInput,
    result: ValuationResult,
    extra_meta: dict[str, str] | None = None,
    notice: str | None = None,
) -> bytes:
    """DOCX와 같은 내용(제목·섹션·문장·표)을 HWPX로. 숫자는 여기서 자리표시자를 채운다."""
    resolver = Resolver(inp, result, spec.clauses, spec.validity, extra_meta, draft=draft)
    numbers = evidence_numbers(draft)
    sec = _Section()
    if top := banner(draft, notice):
        sec.para(top, CHAR_BOLD)
    sec.para(draft.title, CHAR_TITLE)
    for line in cover_lines(draft, inp, extra_meta):
        sec.para(line)
    for section in draft.sections:
        sec.para(section.title, CHAR_BOLD)
        if section.requires_evaluator and not section.approved:
            sec.para("※ 평가자 검토·승인 전 초안")
        for sentence in section.sentences:
            marks = "".join(f"[{numbers[e]}]" for e in sentence.evidence_ids if e in numbers)
            sec.para(render_text(resolver, sentence.text) + (f" {marks}" if marks else ""))
        for table in section.tables:
            sec.para(table.title, CHAR_BOLD)
            if table.rows:
                sec.table(table.columns, table.rows)
            if table.note:
                sec.para(table.note)
    sec.para("평가 확인", CHAR_BOLD)
    sec.table(SIGNATURE_COLUMNS, signature_rows(draft, extra_meta))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        # mimetype은 첫 항목, 압축하지 않음 (OCF 규칙)
        z.writestr(zipfile.ZipInfo("mimetype"), MIMETYPE, compress_type=zipfile.ZIP_STORED)
        for name, content in _package_files(sec.xml(), draft.title).items():
            z.writestr(name, content.encode(), compress_type=zipfile.ZIP_DEFLATED)
    data = buf.getvalue()
    problems = validate_hwpx(data)
    if problems:
        raise HwpxError("; ".join(problems))
    return data


def validate_hwpx(data: bytes) -> list[str]:
    """패키지 구조 검사. 문제 목록(비어 있으면 통과)."""
    problems: list[str] = []
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return ["ZIP 형식이 아닙니다"]
    with z:
        infos = z.infolist()
        names = [i.filename for i in infos]
        if not infos or infos[0].filename != "mimetype":
            problems.append("mimetype이 첫 항목이 아닙니다")
        elif infos[0].compress_type != zipfile.ZIP_STORED:
            problems.append("mimetype이 압축되어 있습니다")
        elif z.read("mimetype").decode() != MIMETYPE:
            problems.append("mimetype 값이 다릅니다")
        problems += [f"필수 파일 없음: {n}" for n in REQUIRED if n not in names]
        if any(n.startswith("/") or ".." in n.split("/") for n in names):
            problems.append("허용되지 않는 경로")
        roots = {}
        for name in names:
            if name.endswith((".xml", ".hpf")):
                try:
                    roots[name] = SafeET.fromstring(z.read(name))
                except SafeET.ParseError as exc:
                    problems.append(f"XML 오류 {name}: {exc}")
        expect = {
            "Contents/section0.xml": f"{{{NS['hs']}}}sec",
            "Contents/header.xml": f"{{{NS['hh']}}}head",
            "Contents/content.hpf": f"{{{NS['opf']}}}package",
            "META-INF/container.xml": f"{{{NS['ocf']}}}container",
        }
        for name, tag in expect.items():
            if name in roots and roots[name].tag != tag:
                problems.append(f"{name} 최상위 요소가 {tag}가 아닙니다")
        container = roots.get("META-INF/container.xml")
        if container is not None:
            paths = [e.get("full-path") for e in container.iter(f"{{{NS['ocf']}}}rootfile")]
            if "Contents/content.hpf" not in paths:
                problems.append("container.xml이 content.hpf를 가리키지 않습니다")
        package = roots.get("Contents/content.hpf")
        if package is not None:
            items = {e.get("id"): e.get("href") for e in package.iter(f"{{{NS['opf']}}}item")}
            for href in items.values():
                if href not in names:
                    problems.append(f"매니페스트 항목 파일 없음: {href}")
            for ref in package.iter(f"{{{NS['opf']}}}itemref"):
                if ref.get("idref") not in items:
                    problems.append(f"spine이 없는 항목을 가리킵니다: {ref.get('idref')}")
        header = roots.get("Contents/header.xml")
        section = roots.get("Contents/section0.xml")
        if header is not None and section is not None:
            chars = {e.get("id") for e in header.iter(f"{{{NS['hh']}}}charPr")}
            for run in section.iter(f"{{{NS['hp']}}}run"):
                if run.get("charPrIDRef") not in chars:
                    problems.append(f"정의되지 않은 글자 모양: {run.get('charPrIDRef')}")
                    break
    return problems
