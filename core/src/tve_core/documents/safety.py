"""업로드 파일 안전 점검: 크기 제한, 압축 폭탄, XML 엔티티 공격."""

from __future__ import annotations

import io
import zipfile

MAX_FILE_BYTES = 100 * 1024 * 1024  # 100MB
MAX_UNCOMPRESSED_BYTES = 500 * 1024 * 1024  # 압축 해제 총량 500MB
MAX_COMPRESSION_RATIO = 200


class UnsafeDocumentError(ValueError):
    pass


class UnreadableDocumentError(ValueError):
    """형식은 맞지만 암호·손상 때문에 읽을 수 없는 파일."""


def check_size(data: bytes) -> None:
    if len(data) > MAX_FILE_BYTES:
        size_mb = len(data) / 1024 / 1024
        limit_mb = MAX_FILE_BYTES // 1024 // 1024
        raise UnsafeDocumentError(f"파일이 너무 큽니다 ({size_mb:.1f}MB > {limit_mb}MB)")


def check_zip(data: bytes) -> None:
    """압축 해제 총량과 압축률을 제한해 압축 폭탄을 막는다."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        total = 0
        for info in zf.infolist():
            total += info.file_size
            ratio = info.file_size / info.compress_size if info.compress_size else 0
            if ratio > MAX_COMPRESSION_RATIO and info.file_size > 10 * 1024 * 1024:
                raise UnsafeDocumentError(f"비정상적인 압축률의 항목: {info.filename}")
            if total > MAX_UNCOMPRESSED_BYTES:
                raise UnsafeDocumentError("압축 해제 크기가 허용 한도를 넘습니다")
