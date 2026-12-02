"""데이터 등급 (docs/architecture/security.md §2).

C3 기밀 > C2 내부 > C1 공개. 업로드 문서의 기본 등급은 C3이며, 파생 데이터는 입력 중 가장
높은 등급을 물려받는다.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum


class DataClass(StrEnum):
    C1 = "C1"  # 공개: 공개 특허, 공시, 공공 통계
    C2 = "C2"  # 내부: 기관 템플릿, 과거 보고서
    C3 = "C3"  # 기밀: 의뢰기업 자료, 공개 전 출원, 평가 결과

    @property
    def rank(self) -> int:
        return {"C1": 1, "C2": 2, "C3": 3}[self.value]

    @property
    def label(self) -> str:
        return {"C1": "공개", "C2": "내부", "C3": "기밀"}[self.value]

    def allows(self, other: DataClass) -> bool:
        """이 등급까지 허용하는 대상이 other 등급 데이터를 받아도 되는가."""
        return other.rank <= self.rank


def highest(classes: Iterable[DataClass], default: DataClass = DataClass.C1) -> DataClass:
    result = default
    for c in classes:
        if c.rank > result.rank:
            result = c
    return result
