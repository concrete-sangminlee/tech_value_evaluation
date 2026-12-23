"""LLM 게이트웨이 (ADR-0003).

모든 LLM 호출의 단일 출구다.
1. 작업 유형(purpose) → 모델 등급(tier) 라우팅
2. 요청 데이터 등급을 허용하는 백엔드만 후보로 삼는다 (허용 백엔드가 없으면 차단·기록)
3. 프로젝트·단계별 토큰 예산 확인
4. 일시적 오류면 다음 허용 백엔드로 넘어간다
5. 호출 기록(원문 대신 해시)과 감사 로그를 남긴다
"""

from __future__ import annotations

import hashlib
import os
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from ..audit import AuditEvent, AuditLog, AuditSink, canonical_json
from ..security import DataClass
from .backends import Backend, BackendConfig, BackendUnavailableError, build_backend
from .types import LlmRequest, LlmResponse, Tier

SYSTEM_ACTOR = "system:llm-gateway"

DEFAULT_PURPOSES: dict[str, Tier] = {
    "classify": Tier.LIGHT,
    "extract": Tier.LIGHT,
    "analyze": Tier.STANDARD,
    "research": Tier.STANDARD,
    "draft": Tier.HEAVY,
    "review": Tier.HEAVY,
}


class PolicyViolationError(PermissionError):
    """요청 데이터 등급을 허용하는 백엔드가 없다."""


class BudgetExceededError(RuntimeError):
    pass


class RoutingConfig(BaseModel):
    preference: list[str] = Field(description="백엔드 이름, 우선순위 순")
    purposes: dict[str, Tier] = Field(default_factory=lambda: dict(DEFAULT_PURPOSES))
    default_tier: Tier = Tier.STANDARD

    def tier_for(self, purpose: str) -> Tier:
        return self.purposes.get(purpose, self.default_tier)


class BudgetConfig(BaseModel):
    project_tokens: int | None = Field(default=None, description="프로젝트당 총 토큰 상한")
    step_tokens: dict[str, int] = Field(default_factory=dict, description="단계별 토큰 상한")


class GatewayConfig(BaseModel):
    backends: list[BackendConfig]
    routing: RoutingConfig
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)

    @classmethod
    def load(cls, path: str | Path) -> GatewayConfig:
        return cls.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def from_env(cls, variable: str = "TVE_LLM_CONFIG") -> GatewayConfig:
        path = os.environ.get(variable)
        if not path:
            raise RuntimeError(f"LLM 설정 파일 경로가 없습니다 (환경 변수 {variable})")
        return cls.load(path)


class CallRecord(BaseModel):
    at: datetime
    project_id: str | None
    step: str | None
    purpose: str
    tier: Tier
    backend: str
    model: str
    data_class: DataClass
    prompt_hash: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    stop_reason: str
    latency_ms: int


# 프로젝트 ID → 단계별로 이미 쓴 토큰
UsedTokens = Callable[[str], Mapping[str, int]]


def audited_tokens(query: Callable[[str], Iterable[AuditEvent]]) -> UsedTokens:
    """감사 기록의 llm.call을 단계별로 더한다. ``query``는 프로젝트의 감사 기록을 돌려준다."""

    def used(project_id: str) -> dict[str, int]:
        steps: dict[str, int] = defaultdict(int)
        for event in query(project_id):
            if event.action == "llm.call":
                steps[str(event.data.get("step") or "-")] += int(
                    event.data.get("input_tokens") or 0
                ) + int(event.data.get("output_tokens") or 0)
        return steps

    return used


class BudgetTracker:
    """프로젝트·단계별 토큰 예산.

    이 프로세스가 쓴 양만 세면 재시작하거나 웹과 워커가 나뉠 때 한도를 넘긴다. ``used_tokens``가
    있으면 확인할 때마다 저장된 사용량을 읽어, 이 프로세스가 센 값과 비교해 큰 쪽을 쓴다.
    """

    def __init__(self, config: BudgetConfig, used_tokens: UsedTokens | None = None) -> None:
        self.config = config
        self.used_tokens = used_tokens
        self.project_used: dict[str, int] = defaultdict(int)
        self.step_used: dict[tuple[str, str], int] = defaultdict(int)

    def check(self, request: LlmRequest, estimate: int) -> None:
        project = request.project_id or "-"
        step = request.step or "-"
        limit = self.config.project_tokens
        step_limit = self.config.step_tokens.get(step)
        stored: Mapping[str, int] = {}
        limited = limit is not None or step_limit is not None
        if self.used_tokens is not None and request.project_id and limited:
            stored = self.used_tokens(request.project_id)
        project_used = max(self.project_used[project], sum(stored.values()))
        if limit is not None and project_used + estimate > limit:
            raise BudgetExceededError(
                f"프로젝트 토큰 예산 초과: 사용 {project_used:,} + 예상 {estimate:,}"
                f" > 한도 {limit:,}. 더 쓰려면 관리자에게 LLM 설정의 한도를 올려 달라고 요청하세요"
            )
        used = max(self.step_used[(project, step)], stored.get(step, 0))
        if step_limit is not None and used + estimate > step_limit:
            raise BudgetExceededError(
                f"'{step}' 단계 토큰 예산 초과: 사용 {used:,} + 예상 {estimate:,}"
                f" > 한도 {step_limit:,}. 더 쓰려면 관리자에게 LLM 설정의 한도를 올려 달라고 "
                "요청하세요"
            )

    def add(self, request: LlmRequest, tokens: int) -> None:
        project = request.project_id or "-"
        self.project_used[project] += tokens
        self.step_used[(project, request.step or "-")] += tokens


def prompt_hash(request: LlmRequest) -> str:
    body = request.model_dump(mode="json", include={"system", "messages", "tools"})
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def estimate_tokens(request: LlmRequest) -> int:
    """대략치: 한국어는 글자당 토큰이 많으므로 보수적으로 2자당 1토큰 + 최대 출력."""
    size = len(canonical_json(request.model_dump(mode="json", include={"system", "messages"})))
    return size // 2 + request.max_tokens


class Gateway:
    def __init__(
        self,
        config: GatewayConfig,
        *,
        backends: Mapping[str, Backend] | None = None,
        audit: AuditSink | None = None,
        used_tokens: UsedTokens | None = None,
    ) -> None:
        self.config = config
        self.backends: dict[str, Backend] = dict(backends or {})
        for bc in config.backends:
            self.backends.setdefault(bc.name, build_backend(bc))
        unknown = [n for n in config.routing.preference if n not in self.backends]
        if unknown:
            raise ValueError(f"라우팅에 정의되지 않은 백엔드가 있습니다: {unknown}")
        self.audit: AuditSink = audit or AuditLog()
        self.budgets = BudgetTracker(config.budgets, used_tokens)
        self.calls: list[CallRecord] = []

    def candidates(self, request: LlmRequest) -> tuple[Tier, list[tuple[Backend, str]], list[str]]:
        tier = self.config.routing.tier_for(request.purpose)
        dc = request.data_class
        chosen: list[tuple[Backend, str]] = []
        rejected: list[str] = []
        for name in self.config.routing.preference:
            backend = self.backends[name]
            if not backend.config.max_data_class.allows(dc):
                rejected.append(f"{name}: 허용 등급 {backend.config.max_data_class} < 요청 {dc}")
                continue
            model = backend.config.model_for(tier)
            if not model:
                rejected.append(f"{name}: '{tier}' 등급 모델 미설정")
                continue
            chosen.append((backend, model))
        return tier, chosen, rejected

    def complete(self, request: LlmRequest) -> LlmResponse:
        tier, candidates, rejected = self.candidates(request)
        if not candidates:
            self.audit.append(
                SYSTEM_ACTOR,
                "llm.blocked",
                request.project_id,
                {
                    "purpose": request.purpose,
                    "step": request.step,
                    "data_class": request.data_class.value,
                    "reasons": rejected,
                },
            )
            raise PolicyViolationError(
                f"데이터 등급 {request.data_class}({request.data_class.label}) 요청을 "
                f"처리할 수 있는 백엔드가 없습니다: {'; '.join(rejected) or '백엔드 없음'}"
            )

        estimate = estimate_tokens(request)
        self.budgets.check(request, estimate)
        digest = prompt_hash(request)
        errors: list[str] = []
        for backend, model in candidates:
            started = time.monotonic()
            try:
                response = backend.complete(request, model)
            except BackendUnavailableError as exc:
                errors.append(str(exc))
                self.audit.append(
                    SYSTEM_ACTOR,
                    "llm.unavailable",
                    request.project_id,
                    {"backend": backend.name, "error": str(exc)},
                )
                continue
            latency = int((time.monotonic() - started) * 1000)
            self.budgets.add(request, response.usage.total)
            record = CallRecord(
                at=datetime.now(UTC),
                project_id=request.project_id,
                step=request.step,
                purpose=request.purpose,
                tier=tier,
                backend=backend.name,
                model=model,
                data_class=request.data_class,
                prompt_hash=digest,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                cost_usd=_cost(backend.config, tier, response),
                stop_reason=response.stop_reason,
                latency_ms=latency,
            )
            self.calls.append(record)
            self.audit.append(
                SYSTEM_ACTOR,
                "llm.call",
                request.project_id,
                record.model_dump(mode="json", exclude={"at"}),
            )
            return response
        raise BackendUnavailableError(
            "허용된 모든 백엔드가 응답하지 않습니다: " + "; ".join(errors)
        )

    def usage_summary(self, project_id: str | None = None) -> dict[str, Any]:
        calls = [c for c in self.calls if project_id is None or c.project_id == project_id]
        return {
            "calls": len(calls),
            "input_tokens": sum(c.input_tokens for c in calls),
            "output_tokens": sum(c.output_tokens for c in calls),
            "cost_usd": round(sum(c.cost_usd or 0.0 for c in calls), 6),
        }


def _cost(config: BackendConfig, tier: Tier, response: LlmResponse) -> float | None:
    price = config.price_per_mtok.get(tier)
    if price is None:
        return None
    return (response.usage.input_tokens * price[0] + response.usage.output_tokens * price[1]) / 1e6
