"""실사용 전환 점검 (Phase C C4): 키를 넣은 뒤 외부 연결이 실제로 되는지 한 번씩 확인한다.

    tve-admin live-check [--out live-check.json]

- LLM: 설정 파일의 백엔드마다 공개(C1) 문장 하나로 짧게 호출한다. 고객 자료는 보내지 않는다.
- 공공 데이터: OpenDART·KIPRIS Plus·KOSIS·ECOS에 공개 정보 조회 1건씩.
- 키가 없으면 '건너뜀'으로 표시한다. 결과는 감사 로그와 JSON 보고서로 남긴다.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel

from .clock import today
from .connectors.base import ConnectorError, EgressProxy
from .connectors.public_data import (
    DART_KEY_ENV,
    ECOS_KEY_ENV,
    KIPRIS_ACCESS_KEY_ENV,
    KIPRIS_SERVICE_KEY_ENV,
    KOSIS_KEY_ENV,
    DartConnector,
    EcosConnector,
    KiprisConnector,
    KosisConnector,
)
from .llm.gateway import Gateway, GatewayConfig, RoutingConfig
from .llm.types import LlmRequest, Message
from .security import DataClass

Status = Literal["ok", "skip", "fail"]

# 공개 정보만 쓰는 점검용 질의
DART_SAMPLE_CORP = "00126380"  # 공시 대상 대기업 고유번호 (공개 정보)
KIPRIS_SAMPLE_APPLICATION = "1020200000001"
KOSIS_SAMPLE_KEYWORD = "소비자물가지수"
ECOS_BASE_RATE = ("722Y001", "M", "0101000")  # 한국은행 기준금리


class CheckResult(BaseModel):
    target: str
    status: Status
    detail: str
    ms: int = 0


class LiveCheckReport(BaseModel):
    at: datetime
    profile: str
    results: list[CheckResult]

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if r.status == "fail"]

    def to_text(self) -> str:
        mark = {"ok": "정상", "skip": "건너뜀", "fail": "실패"}
        lines = [f"실사용 점검 {self.at:%Y-%m-%d %H:%M} (프로파일 {self.profile})"]
        for r in self.results:
            lines.append(
                f"  [{mark[r.status]}] {r.target}: {r.detail}" + (f" ({r.ms}ms)" if r.ms else "")
            )
        return "\n".join(lines)


def _timed(target: str, fn: Callable[[], str]) -> CheckResult:
    started = time.monotonic()
    try:
        detail = fn()
        return CheckResult(
            target=target, status="ok", detail=detail, ms=int((time.monotonic() - started) * 1000)
        )
    except _Skip as exc:
        return CheckResult(target=target, status="skip", detail=str(exc))
    except Exception as exc:  # 점검은 실패를 기록하고 계속한다
        return CheckResult(
            target=target,
            status="fail",
            detail=f"{type(exc).__name__}: {str(exc)[:300]}",
            ms=int((time.monotonic() - started) * 1000),
        )


class _Skip(Exception):
    pass


def _need(*envs: str) -> None:
    if not any(os.environ.get(e) for e in envs):
        raise _Skip(f"키 없음 ({' 또는 '.join(envs)})")


def check_llm(config: GatewayConfig, backends: dict[str, Any] | None = None) -> list[CheckResult]:
    results = []
    for bc in config.backends:
        single = GatewayConfig(
            backends=[bc], routing=RoutingConfig(preference=[bc.name]), budgets=config.budgets
        )

        def call(bc: Any = bc, single: GatewayConfig = single) -> str:
            if bc.api_key_env and not os.environ.get(bc.api_key_env):
                raise _Skip(f"키 없음 ({bc.api_key_env})")
            gateway = Gateway(
                single,
                backends={bc.name: backends[bc.name]} if backends and bc.name in backends else None,
            )
            response = gateway.complete(
                LlmRequest(
                    purpose="classify",
                    system="점검용 요청입니다. 지시대로만 답하세요.",
                    system_data_class=DataClass.C1,
                    messages=[Message.user("'확인'이라는 한 단어로만 답하세요.", DataClass.C1)],
                    # 답하기 전에 생각하는 모델이 있어, 짧은 답이라도 넉넉히 준다
                    max_tokens=1000,
                    step="live-check",
                )
            )
            record = gateway.calls[-1]
            text = response.text().strip()[:40]
            if not text or response.stop_reason == "refusal":
                raise RuntimeError(
                    f"모델 {record.model}에 연결했지만 답을 받지 못했습니다 "
                    f"(종료 사유 {response.stop_reason}). 모델 설정을 확인하세요"
                )
            note = (
                "" if response.stop_reason == "end_turn" else f", 종료 사유 {response.stop_reason}"
            )
            return (
                f"모델 {record.model}, 등급 {record.tier}, "
                f"허용 등급 {bc.max_data_class.value}, 응답 '{text}'{note}"
            )

        results.append(_timed(f"LLM {bc.name} ({bc.kind})", call))
    return results


def check_public_data(egress: EgressProxy) -> list[CheckResult]:
    def dart() -> str:
        _need(DART_KEY_ENV)
        data, _ = DartConnector(egress).company(DART_SAMPLE_CORP)
        if data.get("status") not in (None, "000"):
            raise ConnectorError(f"응답 상태 {data.get('status')}: {data.get('message')}")
        return f"회사 개황 조회 ({data.get('corp_name', '이름 없음')})"

    def kipris() -> str:
        _need(KIPRIS_ACCESS_KEY_ENV, KIPRIS_SERVICE_KEY_ENV)
        data, _ = KiprisConnector(egress).bibliography(KIPRIS_SAMPLE_APPLICATION)
        return f"서지 조회 응답 수신 (항목 {len(data)}개)"

    def kosis() -> str:
        _need(KOSIS_KEY_ENV)
        rows, _ = KosisConnector(egress).search(KOSIS_SAMPLE_KEYWORD, count=3)
        return f"통계표 검색 {len(rows)}건"

    def ecos() -> str:
        _need(ECOS_KEY_ENV)
        stat, cycle, item = ECOS_BASE_RATE
        month = today().replace(day=1)
        start = f"{month.year - 1}{month.month:02d}"
        rows, _ = EcosConnector(egress).series(stat, cycle, start, f"{month:%Y%m}", item)
        last = rows[-1] if rows else {}
        return (
            f"기준금리 {len(rows)}개월, 최근 {last.get('TIME', '-')} {last.get('DATA_VALUE', '-')}%"
        )

    return [
        _timed("OpenDART", dart),
        _timed("KIPRIS Plus", kipris),
        _timed("KOSIS", kosis),
        _timed("한국은행 ECOS", ecos),
    ]


def run_live_check(
    *,
    profile: str,
    llm_config: GatewayConfig | None,
    egress: EgressProxy,
    llm_backends: dict[str, Any] | None = None,
) -> LiveCheckReport:
    results: list[CheckResult] = []
    if llm_config is None:
        results.append(
            CheckResult(target="LLM", status="skip", detail="LLM 설정 없음 (TVE_LLM_CONFIG)")
        )
    else:
        results += check_llm(llm_config, llm_backends)
    if profile == "A":
        results.append(
            CheckResult(
                target="공공 데이터", status="skip", detail="폐쇄망 프로파일: 외부 조회 차단"
            )
        )
    else:
        results += check_public_data(egress)
    return LiveCheckReport(at=datetime.now(UTC), profile=profile, results=results)
