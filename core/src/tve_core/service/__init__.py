"""평가 서비스: 프로젝트 생성부터 발행까지의 모든 동작.

모든 동작은 권한 확인 → 평가 그래프 갱신 → 감사 로그 순서로 처리한다. API와 화면은
이 서비스만 호출한다.

업무별 층으로 나뉜다. 각 층은 자기보다 아래 층의 동작만 부른다.

    base → accounts → organization → projects → documents → analysis → jobs
         → valuation → reports → exports
"""

from __future__ import annotations

from ._common import (
    AUTHOR_ACTIONS,
    PURPOSES,
    NotFoundError,
    ProjectView,
    Settings,
    StateError,
    input_template,
    jsonable,
    validation_errors,
)
from .exports import ExportsLayer
from .jobs import _Heartbeat as _Heartbeat  # 테스트에서 쓴다


class ProjectService(ExportsLayer):
    """평가 서비스. API와 화면은 이 클래스만 쓴다."""


__all__ = [
    "AUTHOR_ACTIONS",
    "PURPOSES",
    "NotFoundError",
    "ProjectService",
    "ProjectView",
    "Settings",
    "StateError",
    "input_template",
    "jsonable",
    "validation_errors",
]
