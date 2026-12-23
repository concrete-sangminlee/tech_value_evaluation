"""C1 운영 기반: 마이그레이션, 서버 세션, 작업 복구, 보존 기간, 구조화 로그."""

from __future__ import annotations

import io
import json
import logging
from datetime import date, timedelta
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from tve_core import migrate
from tve_core.auth import Role
from tve_core.clock import today
from tve_core.logs import JsonFormatter
from tve_core.service import ProjectService, Settings
from tve_core.storage import Base, Database, JobRow, SessionRow, now
from tve_core.web.app import create_app

from .test_workbench import PASSWORD, _csrf, _database_url, _login


def _settings(tmp_path: Path, **kw: object) -> Settings:
    return Settings(
        database_url=_database_url(tmp_path),
        blob_dir=str(tmp_path / "blobs"),
        secret_key="test",
        profile="A",
        mfa_required_roles=[],
        force_password_change=False,
        **kw,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------- 마이그레이션


def test_fresh_database_matches_models(tmp_path: Path) -> None:
    db = Database(_database_url(tmp_path))
    assert migrate.current(db.engine) == migrate.head()
    with db.engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"모델과 마이그레이션이 다릅니다. 새 마이그레이션이 필요합니다: {diff}"


def test_upgrade_from_baseline_keeps_data(tmp_path: Path) -> None:
    url = _database_url(tmp_path)
    engine = create_engine(url)
    assert migrate.upgrade(engine, "0001")["after"] == "0001"
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into users (username, display_name, password_hash, roles, active, "
                "created_at) values ('kim', '김', 'x', '[\"evaluator\"]', true, :t)"
            ),
            {"t": now()},
        )
        conn.execute(
            text(
                "insert into jobs (project_id, kind, payload, status, requested_by, created_at) "
                "values ('p1', 'analysis', '{}', 'queued', 'kim', :t)"
            ),
            {"t": now()},
        )
    engine.dispose()
    db = Database(url)  # 시작 시 자동 업그레이드
    assert db.migration == {"before": "0001", "after": migrate.head(), "stamped": False}
    with db.session() as s:
        job = s.get(JobRow, 1)
        assert job is not None and job.attempts == 0 and job.started_at is None
    assert "sessions" in inspect(db.engine).get_table_names()


def test_legacy_database_is_stamped(tmp_path: Path) -> None:
    """마이그레이션 도입 전(create_all로 만든) DB: 기준 버전으로 표시한 뒤 올린다."""
    url = _database_url(tmp_path)
    engine = create_engine(url)
    migrate.upgrade(engine, "0001")
    with engine.begin() as conn:
        conn.execute(text("drop table alembic_version"))
    engine.dispose()
    db = Database(url)
    assert db.migration["stamped"] and db.migration["after"] == migrate.head()


# ---------------------------------------------------------------- 세션


@pytest.fixture
def svc(tmp_path: Path) -> ProjectService:
    return ProjectService(_settings(tmp_path))


def test_server_sessions_expire_and_revoke(svc: ProjectService) -> None:
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    svc.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    token = svc.create_session("kim", "pytest")
    assert svc.resolve_session(token).username == "kim"  # type: ignore[union-attr]
    assert svc.resolve_session("forged") is None and svc.resolve_session(None) is None

    # 유휴 시간 초과
    with svc.db.session() as s, s.begin():
        row = s.scalars(__import__("sqlalchemy").select(SessionRow)).first()
        assert row is not None
        assert row.id != token  # DB에는 해시만
        row.last_seen_at = now() - timedelta(minutes=svc.settings.session_idle_minutes + 1)
    assert svc.resolve_session(token) is None

    # 관리자 강제 종료
    t1, t2 = svc.create_session("kim"), svc.create_session("kim")
    assert [s["username"] for s in svc.active_sessions(admin)] == ["kim", "kim"]
    assert svc.revoke_sessions(admin, "kim", "테스트") == 2
    assert svc.resolve_session(t1) is None and svc.resolve_session(t2) is None
    assert any(e.action == "session.revoke" for e in svc.audit.events)


def test_web_login_uses_server_session(svc: ProjectService) -> None:
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    svc.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    kim = TestClient(create_app(svc), follow_redirects=False)
    _login(kim, "kim")
    assert kim.get("/").status_code == 200
    assert kim.get("/").headers["x-request-id"]

    boss = TestClient(create_app(svc), follow_redirects=False)
    token = _login(boss, "admin")
    assert "kim" in boss.get("/admin/users").text
    assert boss.post("/admin/users/kim/revoke", data={"csrf": token}).status_code == 303
    # 끊긴 세션으로는 들어갈 수 없다
    assert kim.get("/").status_code in (303, 307)

    _login(kim, "kim")
    logout = kim.post("/logout", data={"csrf": _csrf(kim, "/")})
    assert logout.status_code == 303 and kim.get("/").status_code in (303, 307)


# ---------------------------------------------------------------- 작업 복구


def test_stale_running_jobs_are_requeued_then_failed(tmp_path: Path) -> None:
    svc = ProjectService(_settings(tmp_path, job_stale_seconds=60, job_max_attempts=2))
    with svc.db.session() as s, s.begin():
        old = now() - timedelta(minutes=5)
        s.add(
            JobRow(
                project_id="p",
                kind="analysis",
                payload={},
                status="running",
                requested_by="kim",
                attempts=1,
                heartbeat_at=old,
                started_at=old,
            )
        )
        s.add(
            JobRow(
                project_id="p",
                kind="analysis",
                payload={},
                status="running",
                requested_by="kim",
                attempts=2,
                heartbeat_at=old,
                started_at=old,
            )
        )
        s.add(
            JobRow(
                project_id="p",
                kind="analysis",
                payload={},
                status="running",
                requested_by="kim",
                attempts=1,
                heartbeat_at=now(),
                started_at=now(),
            )
        )
    result = svc.recover_stale_jobs()
    assert result == {"requeued": [1], "failed": [2]}
    with svc.db.session() as s:
        statuses = [s.get(JobRow, i).status for i in (1, 2, 3)]  # type: ignore[union-attr]
    assert statuses == ["queued", "failed", "running"]


def test_heartbeat_updates_running_job(tmp_path: Path) -> None:
    from tve_core.service import _Heartbeat

    svc = ProjectService(_settings(tmp_path))
    with svc.db.session() as s, s.begin():
        s.add(
            JobRow(
                project_id="p",
                kind="analysis",
                payload={},
                status="running",
                requested_by="kim",
                heartbeat_at=now() - timedelta(hours=1),
            )
        )
    import time

    with _Heartbeat(svc, 1, interval=0.05):
        time.sleep(0.3)
    with svc.db.session() as s:
        job = s.get(JobRow, 1)
        assert job is not None and job.heartbeat_at is not None
        hb = (
            job.heartbeat_at
            if job.heartbeat_at.tzinfo
            else job.heartbeat_at.replace(tzinfo=now().tzinfo)
        )
        assert now() - hb < timedelta(seconds=30)


# ---------------------------------------------------------------- 보존 기간


def _expire(svc: ProjectService, pid: str) -> None:
    """보존 기한이 지난 상태를 만든다 (화면·서비스는 지난 날짜를 받지 않는다)."""
    from tve_core.storage import ProjectRow

    with svc.db.session() as s, s.begin():
        s.get(ProjectRow, pid).retain_until = today() - timedelta(days=1)


def test_retention_and_purge(tmp_path: Path) -> None:
    svc = ProjectService(_settings(tmp_path, retention_days=30))
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = svc.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    pid = svc.create_project(kim, "보존", date(2026, 12, 31))
    assert svc.project(kim, pid).retain_until == today() + timedelta(days=30)
    assert svc.expired_projects() == []
    with pytest.raises(Exception, match="관리자"):
        svc.set_retention(kim, pid, date(2020, 1, 1))
    with pytest.raises(ValueError, match="오늘 이후"):
        svc.set_retention(admin, pid, today() - timedelta(days=1))
    svc.set_retention(admin, pid, today() + timedelta(days=1))
    _expire(svc, pid)
    assert [p["id"] for p in svc.expired_projects()] == [pid]
    assert svc.purge_expired(admin) == [pid]
    assert svc.list_projects(admin) == []
    deleted = [e for e in svc.audit.events if e.action == "project.delete"]
    assert deleted and "보존 기간 만료" in deleted[0].data["reason"]


def test_admin_cli_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tve_core import admin as cli

    monkeypatch.setenv("TVE_DATABASE_URL", _database_url(tmp_path))
    monkeypatch.setenv("TVE_BLOB_DIR", str(tmp_path / "blobs"))
    assert cli.main(["migrate"]) == 0
    assert f"→ {migrate.head()}" in capsys.readouterr().out
    svc = ProjectService(Settings.from_env())
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = svc.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    pid = svc.create_project(kim, "만료", date(2026, 12, 31))
    _expire(svc, pid)
    assert cli.main(["purge-expired"]) == 0 and "--apply" in capsys.readouterr().out
    assert svc.list_projects(admin)
    assert cli.main(["purge-expired", "--apply"]) == 0
    assert svc.list_projects(admin) == []
    svc.create_session("kim")
    assert cli.main(["revoke-sessions", "kim"]) == 0 and "1개" in capsys.readouterr().out


# ---------------------------------------------------------------- 로그


def test_json_log_has_no_raw_content() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("tve.test")
    logger.handlers[:] = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.info("job finished", extra={"job_id": 3, "seconds": 1.5})
    data = json.loads(stream.getvalue())
    assert data["msg"] == "job finished" and data["job_id"] == 3 and data["level"] == "info"
