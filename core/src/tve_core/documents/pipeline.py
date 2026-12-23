"""문서 수집 파이프라인: 안전 점검 → 형식 판별 → 파싱 → 블록 번호 → 유형 분류."""

from __future__ import annotations

import hashlib
import logging
import traceback
from collections.abc import Callable
from pathlib import Path, PurePath
from typing import ParamSpec, TypeVar

from defusedxml.common import EntitiesForbidden
from pdfminer.pdfdocument import PDFPasswordIncorrect

from ..security import DataClass
from .classify import classify
from .detect import OLE_MAGIC, detect_format
from .models import Block, Document, FileFormat, ParsedContent
from .parsers import HwpConverter, parse_csv, parse_hwpx, parse_pdf, parse_text, parse_xlsx
from .safety import UnreadableDocumentError, UnsafeDocumentError, check_size, check_zip
from .word import parse_docx

log = logging.getLogger("tve.documents")


class UnsupportedFormatError(ValueError):
    pass


_PARSERS: dict[FileFormat, Callable[[bytes], ParsedContent]] = {
    FileFormat.PDF: parse_pdf,
    FileFormat.DOCX: parse_docx,
    FileFormat.XLSX: parse_xlsx,
    FileFormat.HWPX: parse_hwpx,
    FileFormat.TXT: parse_text,
}
P = ParamSpec("P")
T = TypeVar("T")
_PASSWORD = "암호가 걸린 파일이라 읽을 수 없습니다. 암호를 푼 파일을 다시 올려 주세요"


def _readable(step: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """파일을 읽는 단계를 실행하고, 라이브러리 오류를 평가자가 알 수 있는 안내로 바꾼다."""
    try:
        return step(*args, **kwargs)
    except (UnsafeDocumentError, UnreadableDocumentError):
        raise
    except EntitiesForbidden as exc:
        raise UnsafeDocumentError(
            "XML 엔티티(entity) 선언이 든 파일은 안전을 위해 읽지 않습니다. "
            "원래 프로그램에서 다시 저장해 올려 주세요"
        ) from exc
    except Exception as exc:
        # pdfplumber는 암호 오류를 자기 예외의 인자로 감싸 올린다
        if any(isinstance(e, PDFPasswordIncorrect) for e in (exc, *exc.args)):
            raise UnreadableDocumentError(_PASSWORD) from exc
        # 오류 문구에는 문서 원문이 섞일 수 있어 종류와 난 자리만 남긴다
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        log.warning(
            "document unreadable",
            extra={
                "step": step.__name__,
                "error_type": f"{type(exc).__module__}.{type(exc).__qualname__}",
                "error_at": f"{PurePath(frame.filename).name}:{frame.lineno}",
            },
        )
        raise UnreadableDocumentError(
            "파일이 손상되었거나 암호가 걸려 있어 읽을 수 없습니다. 원래 프로그램에서 열리는지 "
            "확인하고, 암호를 풀거나 다시 저장한 파일을 올려 주세요"
        ) from exc


def ingest(
    data: bytes,
    filename: str,
    *,
    data_class: DataClass = DataClass.C3,
    hwp_converter: HwpConverter | None = None,
) -> Document:
    check_size(data)
    warnings: list[str] = []
    fmt = _readable(detect_format, data, filename)
    if fmt == FileFormat.HWP:
        if hwp_converter is None:
            raise UnsupportedFormatError(
                "HWP(바이너리) 파일은 변환기가 설정되어 있어야 합니다. HWPX로 저장해 올려 주세요"
            )
        parsed = _readable(parse_pdf, hwp_converter.to_pdf(data))
        warnings.append("HWP를 PDF로 변환해 읽었습니다. 표·서식이 일부 달라질 수 있습니다")
    elif fmt == FileFormat.UNKNOWN:
        if data.startswith(OLE_MAGIC):
            # 암호를 건 오피스 파일은 확장자와 달리 OLE 상자 안에 암호화된 본문이 들어 있다
            if "EncryptedPackage".encode("utf-16-le") in data:
                raise UnreadableDocumentError(_PASSWORD)
            if PurePath(filename).suffix.lower() in (".docx", ".xlsx"):
                raise UnreadableDocumentError(
                    "암호가 걸렸거나 옛 형식(DOC·XLS)인 파일이라 읽을 수 없습니다. 암호를 풀고 "
                    "DOCX·XLSX 형식으로 저장해 다시 올려 주세요"
                )
        raise UnsupportedFormatError(f"지원하지 않는 파일 형식입니다: {filename}")
    else:
        if fmt in (FileFormat.DOCX, FileFormat.XLSX, FileFormat.HWPX):
            _readable(check_zip, data)
        is_csv = fmt == FileFormat.TXT and PurePath(filename).suffix.lower() == ".csv"
        parsed = _readable(parse_csv if is_csv else _PARSERS[fmt], data)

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
