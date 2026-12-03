"""계정 보안 정책: 비밀번호 규칙, TOTP 2단계 인증(RFC 6238), 복구 코드, MFA 비밀값 암호화.

외부 라이브러리 없이 표준 라이브러리와 cryptography만 쓴다 (폐쇄망 설치 고려).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .auth import verify_password

# ---------------------------------------------------------------------------
# 비밀번호 정책
# ---------------------------------------------------------------------------

MIN_LENGTH = 10
HISTORY = 5
_COMMON = {
    "password12",
    "password123",
    "password1234",
    "qwerty12345",
    "qwer1234!@",
    "1q2w3e4r5t",
    "123456789a",
    "abcd1234!!",
    "admin12345",
    "p@ssw0rd123",
}


def password_problems(password: str, username: str, history: list[str] | None = None) -> list[str]:
    """비밀번호 규칙 위반 목록 (비어 있으면 통과).

    길이 10자 이상, 영문자와 숫자 포함, 아이디 미포함, 흔한 비밀번호 금지, 최근 5개 재사용 금지.
    """
    problems = []
    if len(password) < MIN_LENGTH:
        problems.append(f"{MIN_LENGTH}자 이상이어야 합니다")
    if not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        problems.append("영문자와 숫자를 모두 포함해야 합니다")
    if username and username.lower() in password.lower():
        problems.append("아이디를 포함할 수 없습니다")
    if password.lower() in _COMMON:
        problems.append("너무 흔한 비밀번호입니다")
    if history and any(verify_password(password, h) for h in history[-HISTORY:]):
        problems.append(f"최근 {HISTORY}개 비밀번호는 다시 쓸 수 없습니다")
    return problems


# ---------------------------------------------------------------------------
# TOTP (RFC 6238, SHA-1, 30초, 6자리)
# ---------------------------------------------------------------------------

STEP = 30
DIGITS = 6


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret: str, counter: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 10**DIGITS
    return f"{code:0{DIGITS}d}"


def totp(secret: str, at: float | None = None) -> str:
    return _hotp(secret, int((time.time() if at is None else at) // STEP))


def verify_totp(secret: str, code: str, at: float | None = None, window: int = 1) -> int | None:
    """맞으면 사용한 시간 단계(재사용 방지용)를, 틀리면 None. 앞뒤 1단계(±30초) 허용."""
    code = code.strip().replace(" ", "")
    if not code.isdigit() or len(code) != DIGITS:
        return None
    now_step = int((time.time() if at is None else at) // STEP)
    for step in range(now_step - window, now_step + window + 1):
        if hmac.compare_digest(_hotp(secret, step), code):
            return step
    return None


def otpauth_uri(secret: str, username: str, issuer: str = "기술가치평가 워크벤치") -> str:
    label = quote(f"{issuer}:{username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&digits={DIGITS}&period={STEP}"


# ---------------------------------------------------------------------------
# 복구 코드
# ---------------------------------------------------------------------------


def new_recovery_codes(n: int = 8) -> list[str]:
    return [
        f"{secrets.token_hex(2)}-{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(n)
    ]


def hash_recovery(code: str) -> str:
    return hashlib.sha256(code.strip().lower().encode()).hexdigest()


# ---------------------------------------------------------------------------
# MFA 비밀값 암호화 (DB 유출 시 2단계 인증 우회 방지)
# ---------------------------------------------------------------------------


def _key(master: bytes) -> bytes:
    return hashlib.sha256(b"tve-mfa-secret\x00" + master).digest()


def seal(secret: str, master: bytes) -> str:
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_key(master)).encrypt(nonce, secret.encode(), b"mfa")
    return "v1:" + base64.b64encode(nonce + ct).decode()


def unseal(sealed: str, master: bytes) -> str:
    if not sealed.startswith("v1:"):
        raise ValueError("알 수 없는 형식입니다")
    raw = base64.b64decode(sealed[3:])
    return AESGCM(_key(master)).decrypt(raw[:12], raw[12:], b"mfa").decode()
