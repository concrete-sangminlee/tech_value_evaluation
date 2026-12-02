"""문서 수집 파이프라인: 안전 점검 → 형식 판별 → 파싱 → 블록 번호 → 유형 분류."""

from __future__ import annotations

import hashlib
from pathlib import Path

from ..security import DataClass
from .classify import classify
from .detect import detect_format
from .models import Block, Document, FileFormat, ParsedContent
from .parsers import HwpConverter, parse_docx, parse_hwpx, parse_pdf, parse_text, parse_xlsx
from .safety import check_size, check_zip


class UnsupportedFormatError(ValueError):
    pass


def ingest(
    data: bytes,
    filename: str,
    *,
    data_class: DataClass = DataClass.C3,
    hwp_converter: HwpConverter | None = None,
) -> Document:
    check_size(data)
    fmt = detect_format(data, filename)
    warnings: list[str] = []

    if fmt in (FileFormat.DOCX, FileFormat.XLSX, FileFormat.HWPX):
        check_zip(data)

    if fmt == FileFormat.PDF:
        parsed = parse_pdf(data)
    elif fmt == FileFormat.DOCX:
        parsed = parse_docx(data)
    elif fmt == FileFormat.XLSX:
        parsed = parse_xlsx(data)
    elif fmt == FileFormat.HWPX:
        parsed = parse_hwpx(data)
    elif fmt == FileFormat.TXT:
        parsed = parse_text(data)
    elif fmt == FileFormat.HWP:
        if hwp_converter is None:
            raise UnsupportedFormatError(
                "HWP(바이너리) 파일은 변환기가 설정되어 있어야 합니다. HWPX로 저장해 올려 주세요"
            )
        parsed = parse_pdf(hwp_converter.to_pdf(data))
        warnings.append("HWP를 PDF로 변환해 읽었습니다. 표·서식이 일부 달라질 수 있습니다")
    else:
        raise UnsupportedFormatError(f"지원하지 않는 파일 형식입니다: {filename}")

    sha = hashlib.sha256(data).hexdigest()
    blocks = _renumber(parsed)
    doc_type, confidence, signals = classify(filename, "\n".join(b.text for b in blocks))
    if not blocks:
        warnings.append("읽을 수 있는 텍스트가 없습니다")
    return Document(
        id=f"doc_{sha[:16]}",
        filename=filename,
        format=fmt,
        sha256=sha,
        size=len(data),
        data_class=data_class,
        doc_type=doc_type,
        type_confidence=confidence,
        type_signals=signals,
        pages=parsed.pages,
        blocks=blocks,
        warnings=[*parsed.warnings, *warnings],
    )


def ingest_path(path: str | Path, **kwargs: object) -> Document:
    p = Path(path)
    return ingest(p.read_bytes(), p.name, **kwargs)  # type: ignore[arg-type]


def _renumber(parsed: ParsedContent) -> list[Block]:
    return [b.model_copy(update={"index": i}) for i, b in enumerate(parsed.blocks)]
