"""계산 추적 기록기.

모든 중간값을 이름·수식·입력과 함께 남긴다. 보고서의 계산 과정 표와 검토 화면이 이 기록을 쓴다.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from . import assumptions
from .models import AssumptionNote, ReferenceUsage, TraceStep, VerificationStatus

_REFERENCE_WARNINGS = {
    VerificationStatus.EXAMPLE: "예시 기준표 '{id}'를 사용했습니다. 실제 평가에 쓰면 안 됩니다",
    VerificationStatus.UNVERIFIED: (
        "확인되지 않은 기준표 '{id}'를 사용했습니다. 원문 확인이 필요합니다"
    ),
    VerificationStatus.SECONDARY: "2차 자료로만 확인된 기준표 '{id}'를 사용했습니다",
}


class Recorder:
    def __init__(self) -> None:
        self.steps: list[TraceStep] = []
        self._assumptions: dict[str, AssumptionNote] = {}
        self._references: dict[str, ReferenceUsage] = {}
        self.warnings: list[str] = []

    def step(
        self,
        key: str,
        label: str,
        value: float,
        unit: str,
        *,
        formula: str | None = None,
        inputs: Iterable[str] = (),
        note: str | None = None,
        source: str | None = None,
    ) -> float:
        if not math.isfinite(value):
            raise ValueError(
                f"{label} 계산 결과가 유한한 수가 아닙니다. 매출·성장률 등 입력값의 크기를 "
                "확인하세요"
            )
        self.steps.append(
            TraceStep(
                key=key,
                label=label,
                value=value,
                unit=unit,
                formula=formula,
                inputs=tuple(inputs),
                note=note,
                source=source,
            )
        )
        return value

    def assume(self, assumption_id: str) -> None:
        if assumption_id not in self._assumptions:
            self._assumptions[assumption_id] = assumptions.note(assumption_id)

    def reference(self, usage: ReferenceUsage) -> None:
        self._references[usage.id] = usage
        template = _REFERENCE_WARNINGS.get(usage.status)
        if template:
            self.warn(template.format(id=usage.id))

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    @property
    def assumptions(self) -> list[AssumptionNote]:
        return list(self._assumptions.values())

    @property
    def references(self) -> list[ReferenceUsage]:
        return list(self._references.values())


class NullRecorder(Recorder):
    """민감도 분석처럼 계산 추적이 필요 없는 재계산용. 값은 그대로 돌려주고 기록하지 않는다."""

    def step(
        self,
        key: str,
        label: str,
        value: float,
        unit: str,
        *,
        formula: str | None = None,
        inputs: Iterable[str] = (),
        note: str | None = None,
        source: str | None = None,
    ) -> float:
        return value
