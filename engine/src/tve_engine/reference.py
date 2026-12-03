"""기준 데이터(기준표) 저장소.

기준표는 코드와 분리된 YAML 파일이며, 각 파일에 출처·버전·검증 상태를 적는다. 엔진은 기본
제공 기준표(``reference_data/``)를 읽고, 공식 기준표를 확보하면 ``--reference-dir``로 같은
ID의 표를 덮어쓸 수 있다.
"""

from __future__ import annotations

from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field

from .models import ReferenceUsage, StrictModel, VerificationStatus


class ReferenceTable(StrictModel):
    id: str
    title: str
    version: str
    status: VerificationStatus
    source: str
    effective_from: date | None = None
    effective_to: date | None = None
    notes: str | None = None

    def covers(self, year: int) -> bool:
        """그 연도(1/1~12/31 사업연도 가정)에 적용되는 표인가."""
        if self.effective_from is not None and year < self.effective_from.year:
            return False
        return not (self.effective_to is not None and year > self.effective_to.year)

    data: dict[str, Any] = Field(default_factory=dict)

    def usage(self) -> ReferenceUsage:
        return ReferenceUsage(
            id=self.id,
            title=self.title,
            version=self.version,
            status=self.status,
            source=self.source,
        )


class ReferenceError(LookupError):
    pass


class ReferenceStore:
    def __init__(self, tables: dict[str, ReferenceTable] | None = None) -> None:
        self._tables: dict[str, ReferenceTable] = dict(tables or {})

    @classmethod
    def builtin(cls) -> ReferenceStore:
        store = cls()
        package = resources.files("tve_engine") / "reference_data"
        for entry in package.iterdir():
            if entry.name.endswith((".yaml", ".yml")):
                store.add(_parse(entry.read_text(encoding="utf-8"), entry.name))
        return store

    @classmethod
    def with_overrides(cls, directory: Path | None) -> ReferenceStore:
        store = cls.builtin()
        if directory is not None:
            for path in sorted(directory.glob("*.y*ml")):
                store.add(_parse(path.read_text(encoding="utf-8"), str(path)))
        return store

    def add(self, table: ReferenceTable) -> None:
        self._tables[table.id] = table

    def get(self, table_id: str) -> ReferenceTable:
        try:
            return self._tables[table_id]
        except KeyError:
            known = ", ".join(sorted(self._tables)) or "(없음)"
            raise ReferenceError(
                f"기준표 '{table_id}'를 찾을 수 없습니다. 사용 가능: {known}"
            ) from None

    def ids(self) -> list[str]:
        return sorted(self._tables)


def _parse(text: str, origin: str) -> ReferenceTable:
    raw = yaml.safe_load(text)
    if not isinstance(raw, dict):
        raise ReferenceError(f"기준표 형식 오류: {origin}")
    return ReferenceTable.model_validate(raw)
