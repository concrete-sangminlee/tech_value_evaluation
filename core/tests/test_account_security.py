"""C3 계정 보안: 비밀번호 정책, 2단계 인증(TOTP), 복구 코드, 강제 조치, 관리자 초기화."""

from __future__ import annotations

import base64
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tve_core import policy
from tve_core.auth import Role, hash_password
from tve_core.service import ProjectService, Settings
from tve_core.storage import UserRow
from tve_core.web.app import create_app

from .test_workbench import PASSWORD, _csrf, _database_url


def test_totp_rfc6238_vector() -> None:
    # RFC 6238 부록 B: 비밀값 "12345678901234567890", T=59 → 94287082 (6자리: 287082)
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert policy.totp(secret, at=59) == "287082"
    assert policy.totp(secret, at=1111111109) == "081804"
    assert policy.verify_totp(secret, "287082", at=59) == 1
    assert policy.verify_totp(secret, "287082", at=59 + 30) == 1  # 앞뒤 1단계 허용
    assert policy.verify_totp(secret, "287082", at=59 + 90) is None
    assert policy.verify_totp(secret, "abc", at=59) is None


def test_password_policy() -> None:
    assert policy.password_problems("correct-horse-1", "kim") == []
    assert any("10자" in p for p in policy.password_problems("short1", "kim"))
    assert any("숫자" in p for p in policy.password_problems("onlyletters!!", "kim"))
    assert any("아이디" in p for p in policy.password_problems("kimpassword1", "kim"))
    assert any("흔한" in p for p in policy.password_problems("password123", "x"))
    old = hash_password("previous-pass-1")
    assert any("최근" in p for p in policy.password_problems("previous-pass-1", "x", [old]))


def test_mfa_secret_is_sealed() -> None:
    sealed = policy.seal("ABCDEF", b"k" * 32)
    assert "ABCDEF" not in sealed and policy.unseal(sealed, b"k" * 32) == "ABCDEF"
    with pytest.raises(Exception):  # noqa: B017 - 다른 키로는 풀 수 없다
        policy.unseal(sealed, b"x" * 32)


@pytest.fixture
def strict(tmp_path: Path) -> ProjectService:
    """운영 기본값: 관리자 2단계 인증 필수, 관리자가 만든 계정은 첫 로그인 때 비밀번호 변경."""
    return ProjectService(
        Settings(
            database_url=_database_url(tmp_path),
            blob_dir=str(tmp_path / "blobs"),
            secret_key="test",
            profile="A",
        )
    )


def _login(client: TestClient, username: str, password: str = PASSWORD) -> str:
    r = client.post(
        "/login", data={"csrf": _csrf(client, "/login"), "username": username, "password": password}
    )
    assert r.status_code == 303
    return str(r.headers["location"])


def _secret_from(page: str) -> str:
    match = re.search(r'<pre class="codes">([A-Z2-7]+)</pre>', page)
    assert match, page[:500]
    return match.group(1)


def test_forced_password_change_and_mfa_enrollment(strict: ProjectService) -> None:
    admin = strict.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    strict.create_user("kim", "김평가", "temporary-pass-1", [Role.EVALUATOR], by=admin)

    # 1) 관리자가 만든 계정은 첫 로그인 때 비밀번호부터 바꾼다
    kim = TestClient(create_app(strict), follow_redirects=False)
    assert _login(kim, "kim", "temporary-pass-1") == "/"
    assert kim.get("/").headers["location"] == "/account"
    assert kim.get("/api/projects").status_code == 403
    token = _csrf(kim, "/account")
    bad = kim.post(
        "/account/password",
        data={
            "csrf": token,
            "current": "temporary-pass-1",
            "new": "kim-new-pass-1",
            "confirm": "kim-new-pass-1",
        },
    )
    assert bad.status_code == 303  # 아이디 포함 → 거부
    assert "아이디를 포함" in kim.get("/account").text
    token = _csrf(kim, "/account")
    kim.post(
        "/account/password",
        data={
            "csrf": token,
            "current": "temporary-pass-1",
            "new": "fresh-start-42",
            "confirm": "fresh-start-42",
        },
    )
    assert kim.get("/").status_code == 200

    # 2) 관리자는 2단계 인증 등록 전에는 다른 화면에 갈 수 없다
    boss = TestClient(create_app(strict), follow_redirects=False)
    _login(boss, "admin")
    assert boss.get("/admin/users").headers["location"] == "/account"
    boss.post("/account/mfa/start", data={"csrf": _csrf(boss, "/account")})
    secret = _secret_from(boss.get("/account").text)
    token = _csrf(boss, "/account")
    boss.post("/account/mfa/confirm", data={"csrf": token, "code": "000000"})
    assert "코드가 맞지 않습니다" in boss.get("/account").text
    token = _csrf(boss, "/account")
    page = boss.post("/account/mfa/confirm", data={"csrf": token, "code": policy.totp(secret)}).text
    codes = re.findall(r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}", page)
    assert len(codes) == 8
    # 복구 코드는 확인 응답에서 한 번만 보이고 쿠키에 싣지 않는다
    assert not re.findall(r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}", boss.get("/account").text)
    assert boss.get("/admin/users").status_code == 200
    later = boss.get("/account").text  # 복구 코드는 한 번만 표시
    assert not re.findall(r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}", later)

    # 3) 다음 로그인부터 2단계 인증
    again = TestClient(create_app(strict), follow_redirects=False)
    assert _login(again, "admin") == "/login/mfa"
    assert again.get("/").headers["location"] == "/login"  # 코드 전에는 세션 없음
    token = _csrf(again, "/login/mfa")
    with strict.db.session() as s:
        row = s.query(UserRow).filter_by(username="admin").one()
        last = row.mfa_last_step
    # 등록 때 쓴 코드(같은 시간 단계)는 재사용할 수 없다
    r = again.post("/login/mfa", data={"csrf": token, "code": policy.totp(secret)})
    if last is not None and int(time.time() // 30) <= last:
        assert r.headers["location"] == "/login/mfa"
        token = _csrf(again, "/login/mfa")
        r = again.post("/login/mfa", data={"csrf": token, "code": codes[0]})  # 복구 코드
    assert r.headers["location"] == "/"
    assert again.get("/admin/users").status_code == 200

    # 4) 복구 코드는 한 번만
    third = TestClient(create_app(strict), follow_redirects=False)
    _login(third, "admin")
    assert strict.verify_second_factor("admin", codes[1])
    assert not strict.verify_second_factor("admin", codes[1])

    # 5) 관리자 초기화: 2단계 인증 끄고 세션 끊기, 비밀번호 초기화 → 다시 변경 강제
    token = _csrf(again, "/admin/users")
    again.post(
        "/admin/users/kim/reset-password", data={"csrf": token, "temporary": "reset-temp-77"}
    )
    assert kim.get("/").status_code == 303  # 세션 끊김
    assert _login(kim, "kim", "reset-temp-77") == "/"
    assert kim.get("/").headers["location"] == "/account"
    strict.mfa_reset(strict.get_user("admin"), "admin")
    assert strict.account_actions(strict.get_user("admin")) == ["enroll_mfa"]
    actions = {e.action for e in strict.audit.events}
    assert {"mfa.enable", "auth.mfa", "password.change", "mfa.reset", "session.revoke"} <= actions


def test_mfa_brute_force_lockout(strict: ProjectService) -> None:
    strict.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    admin = strict.get_user("admin")
    secret, _ = strict.mfa_begin(admin)
    strict.mfa_confirm(admin, policy.totp(secret))
    for _ in range(strict.settings.login_max_failures):
        assert not strict.verify_second_factor("admin", "123456")
    # 잠긴 뒤에는 맞는 코드도 거부
    assert not strict.verify_second_factor("admin", policy.totp(secret, at=time.time() + 30))
    assert any(e.action == "auth.mfa_locked" for e in strict.audit.events)
