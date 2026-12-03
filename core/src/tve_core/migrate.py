"""DB 스키마 마이그레이션 (Alembic).

- 새 DB: 최신 버전까지 만든다.
- 마이그레이션 도입 전 DB(테이블은 있고 버전 표가 없음): 기준 버전(0001)으로 표시한 뒤 올린다.
- 앱·워커·``tve-admin migrate``가 시작할 때 호출한다. 여러 프로세스가 동시에 불러도
  PostgreSQL에서는 잠금으로 한 번만 실행된다.
"""

from __future__ import annotations

from importlib import resources
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

BASELINE = "0001"
MIGRATE_LOCK_KEY = 7_340_002


def _config(connection: Connection | None = None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(resources.files("tve_core") / "migrations"))
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def head() -> str:
    script = ScriptDirectory.from_config(_config())
    rev = script.get_current_head()
    assert rev is not None
    return rev


def current(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def upgrade(engine: Engine, revision: str = "head") -> dict[str, Any]:
    """스키마를 revision까지 올린다. 결과: 이전·이후 버전, 기준 버전 표시 여부."""
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("select pg_advisory_xact_lock(:k)"), {"k": MIGRATE_LOCK_KEY})
        before = MigrationContext.configure(conn).get_current_revision()
        stamped = False
        if before is None and inspect(conn).has_table("users"):
            command.stamp(_config(conn), BASELINE)  # 마이그레이션 도입 전 DB
            before, stamped = BASELINE, True
        command.upgrade(_config(conn), revision)
        after = MigrationContext.configure(conn).get_current_revision()
    return {"before": before, "after": after, "stamped": stamped}
