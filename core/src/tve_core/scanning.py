"""업로드 파일 보안 검사: 백신(clamd) 연동과 개인정보 탐지·마스킹 (보안 설계서 §3.8).

백신: TVE_AV_URL=clamd://호스트:3310 (기관 백신이 ICAP만 지원하면 clamd 호환 게이트웨이를 둔다).
     기본은 실패 시 차단(fail closed). TVE_AV_FAIL_OPEN=1이면 검사 불가 시 경고만 남긴다.
개인정보: 주민등록번호·외국인등록번호(생년월일 검사), 휴대전화, 이메일. TVE_PII_MASK=1이면
     추출 텍스트에서 가린다 (원본 파일은 암호화 저장소에 그대로 남는다).
"""

from __future__ import annotations

import re
import socket
import struct
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Protocol
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# 백신
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScanResult:
    clean: bool
    signature: str | None = None
    error: str | None = None


class Scanner(Protocol):
    def scan(self, data: bytes) -> ScanResult: ...


class ClamdScanner:
    """clamd INSTREAM 프로토콜 (TCP)."""

    CHUNK = 64 * 1024

    def __init__(self, host: str, port: int = 3310, timeout: float = 30.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    @classmethod
    def from_url(cls, url: str) -> ClamdScanner:
        u = urlparse(url)
        if u.scheme != "clamd" or not u.hostname:
            raise ValueError(f"백신 주소 형식이 맞지 않습니다: {url} (예: clamd://clamav:3310)")
        return cls(u.hostname, u.port or 3310)

    def scan(self, data: bytes) -> ScanResult:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.sendall(b"zINSTREAM\0")
                for i in range(0, len(data), self.CHUNK):
                    chunk = data[i : i + self.CHUNK]
                    sock.sendall(struct.pack(">I", len(chunk)) + chunk)
                sock.sendall(struct.pack(">I", 0))
                reply = b""
                while not reply.endswith(b"\0"):
                    part = sock.recv(4096)
                    if not part:
                        break
                    reply += part
        except OSError as exc:
            return ScanResult(clean=False, error=f"백신 연결 실패: {exc}")
        text = reply.rstrip(b"\0").decode(errors="replace")
        if text.endswith("OK"):
            return ScanResult(clean=True)
        if text.endswith("FOUND"):
            return ScanResult(
                clean=False, signature=text.split(":", 1)[-1].removesuffix("FOUND").strip()
            )
        return ScanResult(clean=False, error=f"백신 응답을 해석할 수 없습니다: {text[:100]}")


# ---------------------------------------------------------------------------
# 개인정보
# ---------------------------------------------------------------------------

_RRN = re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})-?([1-8])\d{6}(?!\d)")
_PHONE = re.compile(r"(?<!\d)01[016789][-. ]?\d{3,4}[-. ]?\d{4}(?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

PII_LABELS = {"rrn": "주민·외국인등록번호", "phone": "휴대전화", "email": "이메일"}


def _valid_birth(yy: str, mm: str, dd: str, g: str) -> bool:
    century = {
        "1": 1900,
        "2": 1900,
        "5": 1900,
        "6": 1900,
        "3": 2000,
        "4": 2000,
        "7": 2000,
        "8": 2000,
    }[g]
    try:
        date(century + int(yy), int(mm), int(dd))
    except ValueError:
        return False
    return True


def find_pii(text: str) -> Counter[str]:
    found: Counter[str] = Counter()
    for m in _RRN.finditer(text):
        if _valid_birth(*m.groups()):
            found["rrn"] += 1
    found["phone"] += len(_PHONE.findall(text))
    found["email"] += len(_EMAIL.findall(text))
    return +found


def mask_pii(text: str) -> str:
    def rrn(m: re.Match[str]) -> str:
        return (
            m.group(0)[:6] + ("-" if "-" in m.group(0) else "") + m.group(4) + "******"
            if _valid_birth(*m.groups())
            else m.group(0)
        )

    text = _RRN.sub(rrn, text)
    text = _PHONE.sub(lambda m: re.sub(r"\d(?=[\d]{0,3}$)", "*", m.group(0)), text)
    return _EMAIL.sub(lambda m: m.group(0)[0] + "***@" + m.group(0).split("@", 1)[1], text)


def describe(found: Counter[str]) -> str:
    return ", ".join(f"{PII_LABELS[k]} {n}건" for k, n in found.items())
