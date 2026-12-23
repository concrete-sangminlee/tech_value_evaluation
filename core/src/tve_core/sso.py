"""기관 통합 로그인 (OIDC, 인가 코드 + PKCE).

- 계정은 관리자가 미리 만든다 (자동 생성 없음). IdP의 사용자명 클레임이 워크벤치 아이디와 같으면
  첫 로그인 때 IdP 식별자(iss + sub)를 그 계정에 묶고, 이후에는 식별자로만 찾는다.
- id_token은 IdP의 JWKS로 서명(RS256·ES256)과 iss·aud·exp·nonce를 검증한다.
- 2단계 인증은 IdP 정책을 따른다 (워크벤치 자체 MFA 대상에서 제외).

설정: TVE_OIDC_ISSUER, TVE_OIDC_CLIENT_ID, TVE_OIDC_CLIENT_SECRET, TVE_OIDC_REDIRECT_URI,
      TVE_OIDC_USERNAME_CLAIM(기본 preferred_username), TVE_OIDC_SCOPES(기본 "openid profile email")
      빈 값은 기본값으로 본다.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from pydantic import BaseModel

ALLOWED_ALGS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"]


class SsoError(PermissionError):
    pass


class OidcConfig(BaseModel):
    issuer: str
    client_id: str
    client_secret: str | None = None
    redirect_uri: str
    username_claim: str = "preferred_username"
    scopes: str = "openid profile email"
    label: str = "기관 통합 로그인"
    auto_link: bool = False  # 첫 로그인 때 username_claim으로 계정 자동 연결 (기본 끔)

    @classmethod
    def from_env(cls) -> OidcConfig | None:
        env = os.environ
        if not env.get("TVE_OIDC_ISSUER"):
            return None
        return cls(
            issuer=env["TVE_OIDC_ISSUER"].rstrip("/"),
            client_id=env["TVE_OIDC_CLIENT_ID"],
            client_secret=env.get("TVE_OIDC_CLIENT_SECRET") or None,
            redirect_uri=env["TVE_OIDC_REDIRECT_URI"],
            username_claim=env.get("TVE_OIDC_USERNAME_CLAIM") or "preferred_username",
            scopes=env.get("TVE_OIDC_SCOPES") or "openid profile email",
            label=env.get("TVE_OIDC_LABEL") or "기관 통합 로그인",
            auto_link=env.get("TVE_OIDC_AUTO_LINK", "").lower() in ("1", "true", "yes"),
        )


class OidcClient:
    def __init__(self, config: OidcConfig, transport: httpx.BaseTransport | None = None) -> None:
        self.config = config
        self.http = httpx.Client(transport=transport, timeout=10.0)
        self._discovery: dict[str, Any] | None = None
        self._jwks: dict[str, Any] | None = None
        self._jwks_at = 0.0

    def discovery(self) -> dict[str, Any]:
        if self._discovery is None:
            url = f"{self.config.issuer}/.well-known/openid-configuration"
            data = self.http.get(url).raise_for_status().json()
            if data.get("issuer", "").rstrip("/") != self.config.issuer:
                raise SsoError("IdP 설정의 issuer가 맞지 않습니다")
            self._discovery = data
        return self._discovery

    def start(self) -> tuple[str, dict[str, str]]:
        """인가 요청 주소와 세션에 보관할 값(state, nonce, PKCE verifier)."""
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(
            b"="
        )
        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": self.config.redirect_uri,
            "scope": self.config.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge.decode(),
            "code_challenge_method": "S256",
        }
        url = f"{self.discovery()['authorization_endpoint']}?{urlencode(params)}"
        return url, {"state": state, "nonce": nonce, "verifier": verifier, "at": str(time.time())}

    def finish(self, code: str, state: str, pending: dict[str, str]) -> dict[str, Any]:
        """콜백 처리: state 확인 → 토큰 교환 → id_token 검증. 검증된 클레임을 돌려준다."""
        if not pending or not secrets.compare_digest(state, pending.get("state", "")):
            raise SsoError("로그인 요청이 맞지 않습니다 (state)")
        if time.time() - float(pending.get("at", 0)) > 600:
            raise SsoError("로그인 요청이 만료되었습니다")
        body = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.config.redirect_uri,
            "client_id": self.config.client_id,
            "code_verifier": pending["verifier"],
        }
        if self.config.client_secret:
            body["client_secret"] = self.config.client_secret
        resp = self.http.post(self.discovery()["token_endpoint"], data=body)
        if resp.status_code != 200:
            raise SsoError(f"토큰 교환 실패 ({resp.status_code})")
        id_token = resp.json().get("id_token")
        if not id_token:
            raise SsoError("id_token이 없습니다")
        claims = self.verify(id_token)
        if not secrets.compare_digest(str(claims.get("nonce", "")), pending["nonce"]):
            raise SsoError("로그인 요청이 맞지 않습니다 (nonce)")
        return claims

    def _key(self, kid: str | None) -> jwt.PyJWK:
        if self._jwks is None or time.time() - self._jwks_at > 3600:
            self._jwks = self.http.get(self.discovery()["jwks_uri"]).raise_for_status().json()
            self._jwks_at = time.time()
        keys = self._jwks.get("keys", [])
        for k in keys:
            if kid is None or k.get("kid") == kid:
                return jwt.PyJWK(k)
        raise SsoError("서명 키를 찾을 수 없습니다")

    def verify(self, id_token: str) -> dict[str, Any]:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") not in ALLOWED_ALGS:
            raise SsoError(f"허용하지 않는 서명 방식입니다: {header.get('alg')}")
        try:
            claims: dict[str, Any] = jwt.decode(
                id_token,
                key=self._key(header.get("kid")),
                algorithms=ALLOWED_ALGS,
                audience=self.config.client_id,
                issuer=self.config.issuer,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
                leeway=60,
            )
        except jwt.PyJWTError as exc:
            raise SsoError(f"id_token 검증 실패: {exc}") from exc
        return claims
