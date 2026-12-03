"""Alembic 환경. 실행은 ``tve_core.migrate``가 맡는다 (alembic.ini 없음)."""

from __future__ import annotations

from alembic import context

from tve_core.storage import Base

config = context.config
target_metadata = Base.metadata


def run() -> None:
    connection = config.attributes.get("connection")
    if connection is None:
        raise RuntimeError("tve_core.migrate를 통해 실행하세요")
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


run()
