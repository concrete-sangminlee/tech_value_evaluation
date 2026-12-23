"""Phase X 운영: 환경 변수 전달, 업로드 중 응답, 백업 복원, 계정 잠금 해제."""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from tve_core import logs, migrate
from tve_core.connectors.base import EgressPolicy, EgressProxy
from tve_core.connectors.public_data import KIPRIS_DEFAULT_BASE, KiprisConnector
from tve_core.service import NotFoundError, ProjectService, Settings
from tve_core.service import documents as documents_layer
from tve_core.web.app import create_app

from .test_e1_security import _users
from .test_workbench import PASSWORD, _csrf, _database_url, _login, service  # noqa: F401

ROOT = Path(__file__).parents[2]
COMPOSE = ROOT / "deploy" / "docker-compose.yml"
ENV_EXAMPLE = ROOT / "deploy" / ".env.example"

# ---- 환경 변수 (ops-07) ----

NAME = re.compile(r"(?:env:)?((?:TVE_[A-Z_]+|ANTHROPIC_API_KEY))")
# 명령 한 번에만 쓰는 비밀값: 컨테이너에 늘 넣어 두지 않는다
ONE_SHOT = {"TVE_ADMIN_PASSWORD", "TVE_BLOB_KEY_NEW", "TVE_REFPACK_PRIVATE_KEY"}
# compose·이미지가 값을 정한다 (.env로 바꾸지 않는다)
FIXED = {"TVE_DATABASE_URL", "TVE_INLINE_JOBS", "TVE_BLOB_DIR"}


def _names_in_code() -> set[str]:
    """코드의 문자열 상수와 LLM 예시 설정 파일에 나오는 환경 변수 이름."""
    found: set[str] = set()
    for path in (ROOT / "core" / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                match = NAME.fullmatch(node.value)
                if match:
                    found.add(match.group(1))
    for path in (ROOT / "core" / "config").glob("*.yaml"):
        found |= set(re.findall(r"env:([A-Z_]+)", path.read_text(encoding="utf-8")))
        found |= set(re.findall(r"api_key_env: ([A-Z_]+)", path.read_text(encoding="utf-8")))
    return found


def _compose_env() -> dict[str, str]:
    env = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    assert env["app"]["environment"] == env["worker"]["environment"]
    return dict(env["app"]["environment"])


def _example_names() -> set[str]:
    return set(re.findall(r"^([A-Z_]+)=", ENV_EXAMPLE.read_text(encoding="utf-8"), re.M))


def test_every_setting_reaches_the_containers() -> None:
    names = _names_in_code()
    assert {"TVE_PASSWORD_MAX_DAYS", "TVE_MODEL_LIGHT", "TVE_DART_API_KEY"} <= names
    env = _compose_env()
    assert names - ONE_SHOT - FIXED - set(env) == set()
    assert not ONE_SHOT & set(env)
    for name in names - ONE_SHOT - FIXED:
        assert env[name].startswith("${" + name), f"{name}이 .env 값을 받지 않습니다"


def test_env_example_lists_what_compose_reads() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")
    body = "\n".join(line for line in compose.splitlines() if not line.lstrip().startswith("#"))
    assert set(re.findall(r"\$\{([A-Z_]+)", body)) == _example_names()


def test_ops_documents_name_real_settings() -> None:
    known = set(_compose_env()) | _example_names() | ONE_SHOT | FIXED
    for path in (ROOT / "docs" / "ops").glob("*.md"):
        body = path.read_text(encoding="utf-8")
        used = set(re.findall(r"`(?:\w+ )?([A-Z][A-Z_]+_(?:KEY|URL|DAYS|HOURS|MODEL))`", body))
        used |= set(re.findall(r"\bTVE_[A-Z_]*[A-Z]\b", body))
        assert used <= known, path.name


def test_empty_values_mean_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """compose는 비워 둔 변수를 빈 문자열로 넘긴다. 설정하지 않은 것과 같아야 한다."""
    names = (_names_in_code() | set(_compose_env())) - {"TVE_MFA_REQUIRED_ROLES"}
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TVE_MFA_REQUIRED_ROLES", raising=False)
    monkeypatch.setenv("TVE_OIDC_ISSUER", "https://idp.example")
    monkeypatch.setenv("TVE_OIDC_CLIENT_ID", "tve")
    monkeypatch.setenv("TVE_OIDC_REDIRECT_URI", "https://tve.example/login/sso/callback")
    given = {"TVE_OIDC_ISSUER", "TVE_OIDC_CLIENT_ID", "TVE_OIDC_REDIRECT_URI"}
    unset = Settings.from_env()
    for name in names - given:
        monkeypatch.setenv(name, "")
    empty = Settings.from_env()
    assert empty.model_dump(exclude={"secret_key"}) == unset.model_dump(exclude={"secret_key"})
    assert empty.oidc is not None and empty.oidc.username_claim == "preferred_username"
    assert empty.secret_key and any("TVE_SECRET_KEY" in w for w in empty.production_warnings())

    logger = logs.logging.getLogger("tve")
    before = (logger.handlers[:], logger.level, logger.propagate)
    try:
        logs.setup_logging()
        assert isinstance(logger.handlers[0].formatter, logs.JsonFormatter)
        assert logger.level == logs.logging.INFO
    finally:
        logger.handlers[:], logger.propagate = before[0], before[2]
        logger.setLevel(before[1])
    assert KiprisConnector(EgressProxy(EgressPolicy())).base == KIPRIS_DEFAULT_BASE


# ---- 업로드 (docs-08) ----


def _project(svc: ProjectService) -> str:
    return svc.create_project(_users(svc)["kim"], "가상 업로드", date(2026, 12, 31))


def _send(client: TestClient, pid: str, token: str, name: str, data: bytes) -> Any:
    return client.post(
        f"/projects/{pid}/documents", data={"csrf": token}, files={"file": (name, data)}
    )


def test_other_pages_answer_while_a_document_is_parsed(
    service: ProjectService,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = _project(service)
    started, release = threading.Event(), threading.Event()
    real = documents_layer.ingest

    def slow(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert release.wait(5), "해석하는 동안 다른 요청이 처리되지 않았습니다"
        return real(*args, **kwargs)

    monkeypatch.setattr(documents_layer, "ingest", slow)
    # with: 모든 요청이 실제 서버처럼 이벤트 루프 하나를 함께 쓴다
    with (
        TestClient(create_app(service), follow_redirects=False) as client,
        ThreadPoolExecutor(1) as pool,
    ):
        token = _login(client, "kim")
        sent = pool.submit(_send, client, pid, token, "가상.txt", "가상 기술 설명".encode())
        assert started.wait(5)
        assert client.get("/healthz").status_code == 200
        assert not sent.done()
        release.set()
        assert sent.result(10).status_code == 303
        assert "가상.txt" in client.get(f"/projects/{pid}").text


def test_uploads_are_parsed_one_at_a_time(
    service: ProjectService,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """동시에 올린 같은 자료는 하나만 남고, 처음 만든 데이터 키가 덮어써지지 않는다."""
    pid = _project(service)
    real = documents_layer.ingest
    lock, running, most = threading.Lock(), 0, 0

    def watched(*args: Any, **kwargs: Any) -> Any:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        try:
            threading.Event().wait(0.05)
            return real(*args, **kwargs)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(documents_layer, "ingest", watched)
    with (
        TestClient(create_app(service), follow_redirects=False) as client,
        ThreadPoolExecutor(4) as pool,
    ):
        token = _login(client, "kim")
        bodies = [b"fiction one", b"fiction two", b"fiction one", b"fiction three"]
        sent = [pool.submit(_send, client, pid, token, f"{i}.txt", b) for i, b in enumerate(bodies)]
        assert [r.result(20).status_code for r in sent] == [303] * 4
    kim = service.get_user("kim")
    docs = service.documents(kim, pid)
    assert most == 1 and len(docs) == 3
    from sqlalchemy import select

    from tve_core.storage import DocumentRow

    with service.db.session() as s:
        keys = list(s.scalars(select(DocumentRow.blob_key)))
    assert {service.blobs.get(k) for k in keys} == set(bodies)


def test_upload_keeps_csrf_and_messages(
    service: ProjectService,  # noqa: F811
) -> None:
    pid = _project(service)
    client = TestClient(create_app(service), follow_redirects=False)
    token = _login(client, "kim")
    assert _send(client, pid, "wrong", "a.txt", b"fiction").status_code == 403
    assert _send(client, pid, token, "a.txt", b"fiction").status_code == 303
    assert "a.txt: " in client.get(f"/projects/{pid}").text
    _send(client, pid, token, "b.txt", b"fiction")
    assert "같은 내용의 자료를 이미 올렸습니다: a.txt" in client.get(f"/projects/{pid}").text


def test_project_deleted_during_parsing_leaves_no_file(
    service: ProjectService,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = _project(service)
    real = documents_layer.ingest

    def delete_first(*args: Any, **kwargs: Any) -> Any:
        service.delete_project(service.get_user("admin"), pid, "가상 삭제 요청")
        return real(*args, **kwargs)

    monkeypatch.setattr(documents_layer, "ingest", delete_first)
    with pytest.raises(NotFoundError):
        service.upload(service.get_user("kim"), pid, "a.txt", b"fiction")
    folder = service.blobs.root / pid
    assert not folder.exists() or not list(folder.iterdir())


# ---- 계정 잠금 (ops-17) ----


def test_admin_reset_unlocks_login_only(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    for name in ("kim", "choi"):
        for _ in range(5):
            service.login(name, "wrong-password")
    service._record_failure(service._failure_key("mfa", "kim"))
    # 재시작(새 서비스 객체)으로는 풀리지 않는다
    assert ProjectService(service.settings).login("kim", PASSWORD) == (None, "locked")
    with pytest.raises(ValueError, match="비밀번호 규칙"):
        service.reset_password(u["admin"], "kim", "short")
    assert service.is_locked("kim")

    service.reset_password(u["admin"], "kim", "another-horse-2")
    user, status = service.login("kim", "another-horse-2")
    assert user is not None and status == "ok"
    assert service.is_locked("choi")  # 다른 계정은 그대로
    assert service._recent_failures(service._failure_key("mfa", "kim")) == 1


# ---- 복원 (ops-16) ----

# docker 대신 앱 컨테이너 명령은 이 가상 환경에서, DB 명령은 시험용 PostgreSQL에서 실행한다
FAKE_DOCKER = """#!{python}
import os, subprocess, sys

args = sys.argv[1:]
args = args[args.index(".env") + 1 :]
with open("{log}", "a") as f:
    f.write(" ".join(args).splitlines()[0] + "\\n")
if args[0] in ("stop", "start"):
    sys.exit(0)
if "db" in args[:3]:
    cmd = args[args.index("db") + 1 :]
    if "-U" in cmd:
        i = cmd.index("-U")
        del cmd[i : i + 2]
    if "-d" in cmd:
        cmd[cmd.index("-d") + 1] = os.environ["PGDATABASE"]
elif "--entrypoint" in args:
    cmd = ["sh", *args[args.index("app") + 1 :]]
    cmd = [c.replace("/data", "{data}") for c in cmd]
else:
    cmd = args[args.index("app") + 1 :]
    assert cmd[0] == "tve-admin"
    cmd = [sys.executable, "-m", "tve_core.admin", *cmd[1:]]
sys.exit(subprocess.run(cmd).returncode)
"""


class Installation:
    """restore.sh를 돌려 볼 가상 설치: 스크립트 사본, 데이터 폴더, 백업 폴더, 명령 기록."""

    def __init__(self, tmp_path: Path) -> None:
        self.root, self.backup, self.data = tmp_path, tmp_path / "backup", tmp_path / "data"
        self.log = tmp_path / "commands.log"
        for d in (self.root / "deploy", self.root / "bin", self.backup, self.data / "blobs" / "p0"):
            d.mkdir(parents=True)
        shutil.copy(ROOT / "deploy" / "restore.sh", self.root / "deploy" / "restore.sh")
        docker = self.root / "bin" / "docker"
        docker.write_text(FAKE_DOCKER.format(python=sys.executable, log=self.log, data=self.data))
        docker.chmod(0o755)
        (self.data / "blobs" / "p0" / "before").write_text("기존 파일")
        source = tmp_path / "source" / "blobs"
        (source / "p1").mkdir(parents=True)
        (source / "p1" / ".dek").write_text("가상 키")
        (source / "p1" / "file").write_text("백업 파일")
        with tarfile.open(self.backup / "blobs.tar", "w") as tar:
            tar.add(source, "blobs")

    def restore(self, dump: bytes, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        (self.backup / "db.dump").write_bytes(dump)
        sums = "".join(
            f"{sha256((self.backup / n).read_bytes()).hexdigest()}  {n}\n"
            for n in ("db.dump", "blobs.tar")
        )
        (self.backup / "SHA256SUMS").write_text(sums)
        self.log.write_text("")
        return subprocess.run(
            ["bash", str(self.root / "deploy" / "restore.sh"), str(self.backup)],
            capture_output=True,
            text=True,
            env={**os.environ, **env, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"},
        )

    def started(self) -> bool:
        return "start app worker" in self.log.read_text().splitlines()

    def files(self) -> set[str]:
        blobs = self.data / "blobs"
        return {str(p.relative_to(blobs)) for p in blobs.rglob("*") if p.is_file()}


needs_pg_tools = pytest.mark.skipif(
    any(shutil.which(t) is None for t in ("bash", "pg_dump", "pg_restore", "psql")),
    reason="PostgreSQL 클라이언트 필요",
)


@needs_pg_tools
def test_restore_checks_the_dump_before_stopping_the_app(tmp_path: Path) -> None:
    site = Installation(tmp_path)
    r = site.restore(b"not a dump", {})
    assert r.returncode != 0
    assert "DB 덤프를 읽을 수 없습니다" in r.stderr and "아무것도 바꾸지 않았습니다" in r.stderr
    assert "stop" not in site.log.read_text() and site.files() == {"p0/before"}


@pytest.fixture
def pg(tmp_path: Path) -> Iterator[tuple[Engine, dict[str, str]]]:
    url = os.environ.get("TVE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL 필요 (TVE_TEST_DATABASE_URL)")
    _database_url(tmp_path)  # 비운다
    u = make_url(url)
    env = {
        "TVE_DATABASE_URL": url,
        "TVE_BLOB_DIR": str(tmp_path / "cli-blobs"),
        "PGHOST": str(u.query.get("host") or u.host),
        "PGPORT": str(u.query.get("port") or u.port or 5432),
        "PGUSER": u.username or "",
        "PGPASSWORD": u.password or "",
        "PGDATABASE": u.database or "",
    }
    engine = create_engine(url)
    tool = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True).stdout
    with engine.connect() as c:
        server = int(c.execute(text("show server_version_num")).scalar_one()) // 10000
    match = re.search(r"(\d+)", tool)
    if match is None or int(match.group(1)) != server:
        # 실제 복원은 DB 컨테이너의 도구를 써서 버전이 늘 같다 (CI도 그 도구를 쓴다)
        pytest.skip(f"pg_dump와 서버({server})의 버전이 다름")
    yield engine, env
    _reset(engine)
    engine.dispose()


def _dump(engine: Engine, env: dict[str, str], revision: str, marker: str) -> bytes:
    """``revision`` 스키마의 백업을 만들고 DB를 다시 비운다."""
    migrate.upgrade(engine, revision)
    _mark(engine, marker)
    out = subprocess.run(
        ["pg_dump", "--format=custom"], capture_output=True, check=True, env={**os.environ, **env}
    ).stdout
    _reset(engine)
    return out


def _reset(engine: Engine) -> None:
    with engine.begin() as c:
        c.execute(text("drop schema public cascade"))
        c.execute(text("create schema public"))


def _mark(engine: Engine, marker: str) -> None:
    with engine.begin() as c:
        c.execute(
            text("insert into settings (key, value, updated_at) values (:m, '{}', now())"),
            {"m": marker},
        )


def _marks(engine: Engine) -> list[str]:
    with engine.connect() as c:
        return list(c.execute(text("select key from settings")).scalars())


@needs_pg_tools
def test_restore_of_an_older_backup_upgrades_before_start(
    tmp_path: Path, pg: tuple[Engine, dict[str, str]]
) -> None:
    engine, env = pg
    dump = _dump(engine, env, "0006", "from-backup")  # auth_failures 테이블이 생기기 전
    migrate.upgrade(engine)  # 새 설치는 시작할 때 최신 스키마를 만든다
    _mark(engine, "current")
    site = Installation(tmp_path)
    for _ in range(2):  # 복원한 설치에 다시 복원해도 같다
        r = site.restore(dump, env)
        assert r.returncode == 0, r.stderr
        assert migrate.current(engine) == migrate.head()
        assert _marks(engine) == ["from-backup"]
        assert site.files() == {"p1/.dek", "p1/file"}
        commands = site.log.read_text().splitlines()
        upgraded = commands.index("run --rm -T app tve-admin migrate")
        assert commands.index("stop app worker") < upgraded < commands.index("start app worker")
    # 복원한 DB를 다시 백업해도 되살릴 수 있다
    again = subprocess.run(
        ["pg_dump", "--format=custom"], capture_output=True, check=True, env={**os.environ, **env}
    ).stdout
    r = site.restore(again, env)
    assert r.returncode == 0 and _marks(engine) == ["from-backup"], r.stderr


@needs_pg_tools
def test_failed_restore_keeps_current_data_and_app_stopped(
    tmp_path: Path, pg: tuple[Engine, dict[str, str]]
) -> None:
    engine, env = pg
    dump = _dump(engine, env, "head", "from-backup")
    migrate.upgrade(engine)
    _mark(engine, "current")
    site = Installation(tmp_path)
    r = site.restore(dump[:-40], env)  # 목차는 읽히지만 뒤가 잘린 덤프
    assert r.returncode != 0 and not site.started()
    assert "기존 DB와 원문 파일은 그대로입니다" in r.stderr
    assert _marks(engine) == ["current"] and site.files() == {"p0/before"}


@needs_pg_tools
def test_backup_from_a_newer_version_does_not_start_the_app(
    tmp_path: Path, pg: tuple[Engine, dict[str, str]]
) -> None:
    engine, env = pg
    migrate.upgrade(engine)
    with engine.begin() as c:
        c.execute(text("update alembic_version set version_num = '9999'"))
    dump = subprocess.run(
        ["pg_dump", "--format=custom"], capture_output=True, check=True, env={**os.environ, **env}
    ).stdout
    site = Installation(tmp_path)
    r = site.restore(dump, env)
    assert r.returncode != 0 and not site.started()
    assert "스키마를 올리지 못했습니다" in r.stderr
