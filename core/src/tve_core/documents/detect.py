"""파일 형식 판별. 확장자보다 내용(매직 바이트, 압축 내부 구조)을 우선한다."""

from __future__ import annotations

import codecs
import io
import zipfile
from pathlib import PurePath

from .models import FileFormat

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
TEXT_EXTENSIONS = {".txt", ".md", ".csv"}


def detect_format(data: bytes, filename: str) -> FileFormat:
    ext = PurePath(filename).suffix.lower()
    if data.startswith(b"%PDF"):
        return FileFormat.PDF
    if data.startswith(b"PK\x03\x04"):
        return _detect_zip(data)
    if data.startswith(OLE_MAGIC):
        return FileFormat.HWP if ext == ".hwp" else FileFormat.UNKNOWN
    if ext in TEXT_EXTENSIONS and _looks_like_text(data):
        return FileFormat.TXT
    return FileFormat.UNKNOWN


def _detect_zip(data: bytes) -> FileFormat:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:  # 손상된 압축은 ingest가 사유를 알린다
        names = set(zf.namelist())
        if "mimetype" in names and zf.read("mimetype").strip() == b"application/hwp+zip":
            return FileFormat.HWPX
        if "word/document.xml" in names:
            return FileFormat.DOCX
        if "xl/workbook.xml" in names:
            return FileFormat.XLSX
    return FileFormat.UNKNOWN


def _looks_like_text(data: bytes) -> bool:
    sample = data[:4096]
    whole = len(data) <= len(sample)  # 잘라 본 경우에는 마지막 글자가 반쪽일 수 있다
    if b"\x00" in sample:
        return False
    for encoding in ("utf-8", "cp949"):
        try:
            codecs.getincrementaldecoder(encoding)().decode(sample, final=whole)
            return True
        except UnicodeDecodeError:
            continue
    return False
