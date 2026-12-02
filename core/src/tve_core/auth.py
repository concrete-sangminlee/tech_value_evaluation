"""로컬 계정과 역할 (security.md §5).

운영에서는 고객 IdP(SAML/OIDC)와 연동한다 (M7 이후). 비밀번호는 scrypt로 해시한다.
역할: evaluator(평가자), reviewer(검토자), approver(승인자), admin(관리자), auditor(감사자).
직무 분리: 프로젝트를 만든 평가자는 그 프로젝트의 검토·승인 게이트를 통과시킬 수 없다.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from enum import StrEnum

from pydantic import BaseModel


class Role(StrEnum):
    EVALUATOR = "evaluator"
    REVIEWER = "reviewer"
    APPROVER = "approver"
    ADMIN = "admin"
    AUDITOR = "auditor"

    @property
    def label(self) -> str:
        return {
            "evaluator": "평가자",
            "reviewer": "검토자",
            "approver": "승인자",
            "admin": "관리자",
            "auditor": "감사자",
        }[self.value]


class User(BaseModel):
    username: str
    display_name: str
    roles: list[Role]

    def has(self, role: Role) -> bool:
        return role in self.roles

    @property
    def actor(self) -> str:
        return f"user:{self.username}"


class AuthorizationError(PermissionError):
    pass


_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    if len(password) < 10:
        raise ValueError("비밀번호는 10자 이상이어야 합니다")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    salt, expected = base64.b64decode(salt_b64), base64.b64decode(digest_b64)
    actual = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    return hmac.compare_digest(actual, expected)


def require(user: User, role: Role) -> None:
    if not user.has(role):
        raise AuthorizationError(f"'{role.label}' 역할이 필요합니다")
