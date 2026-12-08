"""기관 통합 로그인 (OIDC): 가짜 IdP로 인가 코드 + PKCE 흐름과 id_token 검증을 시험한다."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from tve_core.auth import AuthorizationError, Role
from tve_core.service import ProjectService, Settings
from tve_core.sso import OidcConfig
from tve_core.web.app import create_app

from .test_workbench import PASSWORD, _database_url

ISSUER = "https://idp.example.org/realms/agency"
CLIENT = "tve-workbench"


class FakeIdp:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.codes: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, Any] = {"sub": "u-123", "preferred_username": "kim"}
        self.overrides: dict[str, Any] = {}
        self.alg = "RS256"

    def jwks(self) -> dict[str, Any]:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return {"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]}

    def token(self, nonce: str) -> str:
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": CLIENT,
            "iat": now,
            "exp": now + 300,
            "nonce": nonce,
            **self.claims,
            **self.overrides,
        }
        if self.alg == "none":
            return jwt.encode(claims, None, algorithm="none")
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "k1"})

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/auth",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/certs",
                },
            )
        if url.endswith("/certs"):
            return httpx.Response(200, json=self.jwks())
        if url.endswith("/token"):
            form = parse_qs(request.content.decode())
            pending = self.codes.pop(form["code"][0], None)
            verifier = form["code_verifier"][0]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(
                b"="
            )
            if pending is None or pending["challenge"] != challenge.decode():
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"id_token": self.token(pending["nonce"])})
        return httpx.Response(404)

    def authorize(self, url: str) -> str:
        """사용자가 IdP에서 로그인했다고 치고 콜백 주소를 돌려준다."""
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        assert q["code_challenge_method"] == "S256" and q["client_id"] == CLIENT
        code = f"code-{len(self.codes)}"
        self.codes[code] = {"nonce": q["nonce"], "challenge": q["code_challenge"]}
        return f"/login/sso/callback?code={code}&state={q['state']}"


@pytest.fixture
def idp() -> FakeIdp:
    return FakeIdp()


@pytest.fixture
def svc(tmp_path: Path, idp: FakeIdp) -> ProjectService:
    settings = Settings(
        database_url=_database_url(tmp_path),
        blob_dir=str(tmp_path / "blobs"),
        secret_key="test",
        profile="A",
        oidc=OidcConfig(
            issuer=ISSUER,
            client_id=CLIENT,
            client_secret="s3cret",
            redirect_uri="https://tve.example/login/sso/callback",
        ),
    )
    return ProjectService(settings, transport=httpx.MockTransport(idp.handler))


def _sso(client: TestClient, idp: FakeIdp) -> httpx.Response:
    start = client.get("/login/sso")
    assert start.status_code == 303 and start.headers["location"].startswith(f"{ISSUER}/auth?")
    return client.get(idp.authorize(start.headers["location"]))


def test_sso_login_requires_admin_link_and_blocks_local_password(
    svc: ProjectService, idp: FakeIdp
) -> None:
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    svc.create_user("kim", "김평가", "temporary-pass-1", [Role.EVALUATOR, Role.ADMIN], by=admin)
    client = TestClient(create_app(svc), follow_redirects=False)
    assert "기관 통합 로그인" in client.get("/login").text

    # 연결 전: preferred_username이 같아도 자동 연결하지 않는다 (기본값)
    r = _sso(client, idp)
    assert r.headers["location"] == "/login"
    assert "연결되지 않은 통합 로그인" in client.get("/login").text
    assert not svc.account(svc.get_user("kim"))["sso"]

    # 관리자가 IdP 식별자로 연결한 뒤에는 들어온다
    svc.link_sso(admin, "kim", f"{ISSUER}|u-123")
    r = _sso(client, idp)
    assert r.headers["location"] == "/"
    # 통합 로그인 계정은 임시 비밀번호 변경·자체 2단계 인증 강제 대상이 아니다
    assert client.get("/").status_code == 200
    assert svc.account(svc.get_user("kim"))["sso"]

    # 연결된 계정은 로컬 비밀번호로 로그인할 수 없다 (2단계 인증 우회 방지)
    assert svc.login("kim", "temporary-pass-1") == (None, "invalid")
    assert "auth.local_blocked" in {e.action for e in svc.audit.events}

    # 같은 사용자명이라도 다른 IdP 식별자로는 들어올 수 없다
    idp.claims = {"sub": "attacker", "preferred_username": "kim"}
    other = TestClient(create_app(svc), follow_redirects=False)
    assert _sso(other, idp).headers["location"] == "/login"
    actions = {e.action for e in svc.audit.events}
    assert {"auth.sso", "auth.sso_failed", "user.sso_link"} <= actions

    # 연결을 풀면 로컬 비밀번호가 다시 된다
    svc.link_sso(admin, "kim", None)
    assert svc.login("kim", "temporary-pass-1")[1] in ("ok", "mfa")


def test_sso_auto_link_never_binds_privileged_accounts(svc: ProjectService, idp: FakeIdp) -> None:
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    svc.create_user("kim", "김평가", "temporary-pass-1", [Role.EVALUATOR], by=admin)
    svc.create_user("lee", "이검토", "temporary-pass-2", [Role.REVIEWER], by=admin)
    claims_kim = {"iss": ISSUER, "sub": "u-1", "preferred_username": "kim"}
    user = svc.sso_login(claims_kim, "preferred_username", auto_link=True)
    assert user.username == "kim"
    with pytest.raises(AuthorizationError):
        svc.sso_login(
            {"iss": ISSUER, "sub": "u-2", "preferred_username": "lee"},
            "preferred_username",
            auto_link=True,
        )
    with pytest.raises(AuthorizationError):
        svc.sso_login(
            {"iss": ISSUER, "sub": "u-3", "preferred_username": "admin"},
            "preferred_username",
            auto_link=True,
        )
    with pytest.raises(ValueError):
        svc.link_sso(admin, "lee", f"{ISSUER}|u-1")  # 이미 kim에 연결된 식별자


def test_sso_rejects_unknown_user_and_bad_tokens(svc: ProjectService, idp: FakeIdp) -> None:
    svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    client = TestClient(create_app(svc), follow_redirects=False)
    idp.claims = {"sub": "u-9", "preferred_username": "nobody"}
    assert _sso(client, idp).headers["location"] == "/login"
    assert "연결되지 않은 통합 로그인" in client.get("/login").text

    idp.claims = {"sub": "u-1", "preferred_username": "admin"}
    for override, message in [
        ({"aud": "someone-else"}, "검증 실패"),
        ({"exp": int(time.time()) - 3600}, "검증 실패"),
        ({"nonce": "replayed"}, "nonce"),
        ({"iss": "https://evil.example"}, "검증 실패"),
    ]:
        idp.overrides = override
        assert _sso(client, idp).headers["location"] == "/login"
        assert message in client.get("/login").text, override
    idp.overrides = {}
    idp.alg = "none"
    assert _sso(client, idp).headers["location"] == "/login"
    assert "허용하지 않는 서명" in client.get("/login").text

    # state가 다르면 거부 (CSRF)
    idp.alg = "RS256"
    start = client.get("/login/sso")
    callback = idp.authorize(start.headers["location"]).replace("state=", "state=x")
    assert client.get(callback).headers["location"] == "/login"
    assert "state" in client.get("/login").text


def test_sso_disabled_returns_404(tmp_path: Path) -> None:
    svc = ProjectService(
        Settings(
            database_url=_database_url(tmp_path),
            blob_dir=str(tmp_path / "b"),
            secret_key="t",
            profile="A",
        )
    )
    client = TestClient(create_app(svc), follow_redirects=False)
    assert client.get("/login/sso").status_code == 404
