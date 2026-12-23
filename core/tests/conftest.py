"""모든 시험에 함께 쓰는 준비와 정리."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine

from tve_core import storage


@pytest.fixture(autouse=True)
def _close_database_connections(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """시험이 연 PostgreSQL 연결을 시험이 끝날 때 닫는다.

    서비스마다 연결을 몇 개씩 쥐고 있다. 닫지 않으면 가비지 수집 때까지 쌓여,
    시험이 많아지면 서버의 연결 한도(기본 100개)를 넘는다.
    SQLite는 연결을 닫으면 메모리 DB가 사라지므로 그대로 둔다.
    """
    engines: list[Engine] = []
    create = storage.create_engine

    def tracked(*args: Any, **kwargs: Any) -> Engine:
        engine = create(*args, **kwargs)
        engines.append(engine)
        return engine

    monkeypatch.setattr(storage, "create_engine", tracked)
    yield
    for engine in engines:
        if engine.dialect.name != "sqlite":
            engine.dispose()
