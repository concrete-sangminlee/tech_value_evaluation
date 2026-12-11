"""파일럿 지표 (Phase H3, 파일럿 제안서 §4 성공 기준).

감사 기록·보고서 초안·근거·작업 시간 기록에서 지표를 계산하는 순수 함수만 둔다.
DB는 모른다: 서비스가 행을 읽어 넘긴다.

- 단계 시각: 감사 기록에서 각 단계에 처음 도달한 시각.
- 감사 추정 작업 시간: 같은 사람의 기록이 ``IDLE_GAP`` 안에 이어지면 그 사이를 작업으로 본다.
  화면을 읽기만 한 시간은 기록이 없어 빠지므로 **하한**이다.
- 초안 활용도: 초안(AI·분석 결과)에서 온 문장 중 그대로 둔 것·고친 것·지운 것.
  필수 문구와 양식 문구는 평가자가 고칠 수 없으므로 세지 않는다.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta, timezone
from itertools import pairwise
from statistics import median
from typing import Any

from pydantic import BaseModel, Field

from .audit import AuditEvent
from .benchmark import Comparison
from .evidence.models import CitationStatus, Evidence, SourceType
from .reports.models import ReportDraft
from .timelog import TimeLog

KST = timezone(timedelta(hours=9), "KST")  # 기간·날짜는 한국 시각으로 본다
IDLE_GAP = timedelta(minutes=30)
DRAFT_SOURCES = ("ai", "finding")

STAGES: list[tuple[str, str]] = [
    ("created", "생성"),
    ("documents", "첫 자료"),
    ("parameters", "파라미터 확정"),
    ("valuation", "첫 산정"),
    ("report", "초안"),
    ("review", "검토 통과"),
    ("approval", "최종 승인"),
    ("issued", "발행"),
]
# 감사 기록 → 단계: (action, graph 노드, 상태)
_GRAPH_STAGES = {
    ("documents", "done"): "documents",  # 개정판은 이전 판 자료를 복사한다
    ("parameters", "confirmed"): "parameters",
    ("valuation", "done"): "valuation",
    ("report", "done"): "report",
    ("review", "confirmed"): "review",
    ("approval", "confirmed"): "approval",
}
SECURITY_ACTIONS: dict[str, str] = {
    "egress.blocked": "외부 전송 차단",
    "llm.blocked": "LLM 전송 차단",
    "upload.infected": "악성 파일 차단",
    "auth.failed": "로그인 실패",
    "auth.locked": "계정 잠금",
    "auth.mfa_failed": "2단계 인증 실패",
}


def stage_times(events: Iterable[AuditEvent]) -> dict[str, datetime | None]:
    """프로젝트 한 건의 감사 기록에서 단계별 처음 도달 시각."""
    out: dict[str, datetime | None] = {key: None for key, _ in STAGES}

    def first(key: str, at: datetime) -> None:
        if out[key] is None:
            out[key] = at

    for e in events:
        if e.action in ("project.create", "project.revision"):
            first("created", e.at)
        elif e.action == "document.upload":
            first("documents", e.at)
        elif e.action == "graph.update":
            key = _GRAPH_STAGES.get((str(e.data.get("node")), str(e.data.get("status"))))
            if key:
                first(key, e.at)
        elif e.action == "report.issue":
            first("issued", e.at)
    return out


def active_minutes(events: Iterable[AuditEvent], idle: timedelta = IDLE_GAP) -> dict[str, int]:
    """사람별 감사 추정 작업 시간(분). 시스템·워커 기록은 뺀다."""
    times: dict[str, list[datetime]] = {}
    for e in events:
        if e.actor.startswith("user:"):
            times.setdefault(e.actor.removeprefix("user:"), []).append(e.at)
    out: dict[str, int] = {}
    for who, ats in times.items():
        ats.sort()
        seconds = sum((b - a).total_seconds() for a, b in pairwise(ats) if b - a <= idle)
        out[who] = round(seconds / 60)
    return dict(sorted(out.items()))


class DraftUsage(BaseModel):
    """초안 활용도. ``kept``·``edited``·``removed``는 초안에서 온 문장만 센다."""

    kept: int = 0
    edited: int = 0
    removed: int = 0
    added: int = Field(default=0, description="평가자가 더한 문장 (지운 것 제외)")

    @property
    def drafted(self) -> int:
        return self.kept + self.edited + self.removed

    def rate(self, part: int) -> float | None:
        return part / self.drafted if self.drafted else None


def draft_usage(draft: ReportDraft | None) -> DraftUsage:
    usage = DraftUsage()
    if draft is None:
        return usage
    for _, x in draft.sentences():
        if x.clause or x.origin == "template":
            continue
        if x.source in DRAFT_SOURCES:
            if x.origin == "evaluator":
                usage.edited += 1
            else:
                usage.kept += 1
        elif x.source == "evaluator":
            usage.added += 1
    usage.removed = sum(1 for r in draft.removed if r.source in DRAFT_SOURCES)
    return usage


class EvidenceCheck(BaseModel):
    total: int = 0
    checked: int = Field(default=0, description="원문 인용 검증 대상 (문서 근거)")
    passed: int = 0
    number_mismatch: int = 0
    not_found: int = 0

    @property
    def pass_rate(self) -> float | None:
        return self.passed / self.checked if self.checked else None


def evidence_check(evidence: Iterable[Evidence]) -> EvidenceCheck:
    out = EvidenceCheck()
    for e in evidence:
        out.total += 1
        if e.source_type != SourceType.DOCUMENT or e.check is None:
            continue
        if e.check.status == CitationStatus.NOT_APPLICABLE:
            continue
        out.checked += 1
        if e.verified:
            out.passed += 1
        elif e.check.status == CitationStatus.NUMBER_MISMATCH:
            out.number_mismatch += 1
        elif e.check.status == CitationStatus.NOT_FOUND:
            out.not_found += 1
    return out


class ProjectMetrics(BaseModel):
    id: str
    name: str
    purpose: str
    revision: int = 1
    created_by: str
    stages: dict[str, datetime | None]
    returns: int = 0
    valuation_runs: int = 0
    qa_errors: int | None = None
    qa_warnings: int | None = None
    quality_outcome: str | None = None
    quality_fixes: int = 0
    time: TimeLog = Field(default_factory=TimeLog)
    audit_minutes: dict[str, int] = Field(default_factory=dict)
    usage: DraftUsage = Field(default_factory=DraftUsage)
    evidence: EvidenceCheck = Field(default_factory=EvidenceCheck)
    llm_calls: int = 0
    llm_cost_usd: float = 0.0
    benchmark_status: str | None = Field(
        default=None, description="과거 보고서 대조: match·differ·none (적지 않았으면 None)"
    )
    benchmark_max_diff_pct: float | None = None

    @property
    def lead_days(self) -> float | None:
        """생성 → 발행 (일). 발행 전이면 None."""
        start, end = self.stages.get("created"), self.stages.get("issued")
        if start is None or end is None:
            return None
        return (end - start).total_seconds() / 86400

    @property
    def audit_total(self) -> int:
        return sum(self.audit_minutes.values())


def project_metrics(
    *,
    project: dict[str, Any],
    events: Sequence[AuditEvent],
    draft: ReportDraft | None,
    qa: dict[str, Any] | None,
    evidence: Iterable[Evidence],
    valuation_runs: int,
    time: TimeLog,
    benchmark: Comparison | None = None,
) -> ProjectMetrics:
    """프로젝트 한 건의 지표. ``project``는 id·name·purpose·revision·created_by·quality_review."""
    issues = (qa or {}).get("issues", [])
    review = project.get("quality_review") or {}
    items = review.get("items") or {}
    fixes = [i for i in items.values() if isinstance(i, dict) and i.get("verdict") == "fix"]
    llm = [e for e in events if e.action == "llm.call"]
    return ProjectMetrics(
        id=project["id"],
        name=project["name"],
        purpose=project["purpose"],
        revision=project.get("revision", 1),
        created_by=project["created_by"],
        stages=stage_times(events),
        returns=sum(1 for e in events if e.action == "gate.return"),
        valuation_runs=valuation_runs,
        qa_errors=sum(1 for i in issues if i.get("severity") == "error") if qa else None,
        qa_warnings=sum(1 for i in issues if i.get("severity") == "warning") if qa else None,
        quality_outcome=review.get("outcome"),
        quality_fixes=len(fixes),
        time=time,
        audit_minutes=active_minutes(events),
        usage=draft_usage(draft),
        evidence=evidence_check(evidence),
        llm_calls=len(llm),
        llm_cost_usd=round(sum(float(e.data.get("cost_usd") or 0.0) for e in llm), 4),
        benchmark_status=benchmark.status if benchmark is not None else None,
        benchmark_max_diff_pct=benchmark.max_diff_pct if benchmark is not None else None,
    )


class PilotReport(BaseModel):
    since: date | None = None
    until: date | None = None
    generated_at: datetime
    anonymous: bool = False
    projects: list[ProjectMetrics] = Field(default_factory=list)
    security: dict[str, int] = Field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        ps = self.projects
        issued = [p.lead_days for p in ps if p.lead_days is not None]
        logged = [p for p in ps if p.time.entries]
        compared = [p for p in ps if p.time.saving is not None]
        usage = DraftUsage(
            kept=sum(p.usage.kept for p in ps),
            edited=sum(p.usage.edited for p in ps),
            removed=sum(p.usage.removed for p in ps),
            added=sum(p.usage.added for p in ps),
        )
        checked = sum(p.evidence.checked for p in ps)
        passed = sum(p.evidence.passed for p in ps)
        logged_total = sum(p.time.total_minutes for p in compared)
        baseline_total = sum(p.time.baseline_minutes or 0 for p in compared)
        return {
            "projects": len(ps),
            "issued": len(issued),
            "lead_days_median": round(median(issued), 1) if issued else None,
            "returns": sum(p.returns for p in ps),
            "logged_projects": len(logged),
            "logged_minutes": sum(p.time.total_minutes for p in ps),
            "audit_minutes": sum(p.audit_total for p in ps),
            "compared_projects": len(compared),
            "saving": (1 - logged_total / baseline_total) if baseline_total else None,
            "usage": usage,
            "evidence_checked": checked,
            "evidence_passed": passed,
            "evidence_number_mismatch": sum(p.evidence.number_mismatch for p in ps),
            "evidence_rate": passed / checked if checked else None,
            "benchmarked": sum(1 for p in ps if p.benchmark_status in ("match", "differ")),
            "benchmark_matched": sum(1 for p in ps if p.benchmark_status == "match"),
            "llm_calls": sum(p.llm_calls for p in ps),
            "llm_cost_usd": round(sum(p.llm_cost_usd for p in ps), 4),
        }


BENCHMARK_LABELS = {"match": "일치", "differ": "차이", "none": "산정 전"}

CSV_COLUMNS: list[tuple[str, str]] = [
    ("id", "프로젝트 ID"),
    ("name", "이름"),
    ("purpose", "목적"),
    ("revision", "판"),
    *[(f"stage_{key}", f"{label} 시각") for key, label in STAGES],
    ("lead_days", "생성→발행(일)"),
    ("returns", "반려"),
    ("valuation_runs", "산정 실행"),
    ("logged_minutes", "작업 시간 기록(분)"),
    ("baseline_minutes", "기존 방식 예상(분)"),
    ("saving", "절감률"),
    ("audit_minutes", "감사 추정(분, 하한)"),
    ("kept", "초안 문장 그대로"),
    ("edited", "초안 문장 고침"),
    ("removed", "초안 문장 지움"),
    ("added", "평가자 추가 문장"),
    ("kept_rate", "그대로 비율"),
    ("removed_rate", "지움 비율"),
    ("evidence_checked", "인용 검증 대상"),
    ("evidence_passed", "인용 검증 통과"),
    ("evidence_number_mismatch", "숫자 불일치"),
    ("qa_errors", "QA 오류"),
    ("qa_warnings", "QA 경고"),
    ("quality_outcome", "품질관리 결과"),
    ("quality_fixes", "보완 항목"),
    ("benchmark", "과거 보고서 대조"),
    ("benchmark_max_diff_pct", "대조 최대 차이(%)"),
    ("llm_calls", "AI 호출"),
    ("llm_cost_usd", "AI 비용(USD)"),
]


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.astimezone(KST).isoformat(timespec="minutes")
    if isinstance(value, float):
        return f"{value:.4f}".rstrip("0").rstrip(".")
    text = str(value)
    # 엑셀 수식 주입 방지 (=, +, -, @로 시작하는 글)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def csv_row(p: ProjectMetrics, *, anonymous: bool = False) -> dict[str, Any]:
    return {
        "id": p.id,
        "name": "" if anonymous else p.name,
        "purpose": p.purpose,
        "revision": p.revision,
        **{f"stage_{key}": p.stages.get(key) for key, _ in STAGES},
        "lead_days": round(p.lead_days, 2) if p.lead_days is not None else None,
        "returns": p.returns,
        "valuation_runs": p.valuation_runs,
        "logged_minutes": p.time.total_minutes,
        "baseline_minutes": p.time.baseline_minutes,
        "saving": p.time.saving,
        "audit_minutes": p.audit_total,
        "kept": p.usage.kept,
        "edited": p.usage.edited,
        "removed": p.usage.removed,
        "added": p.usage.added,
        "kept_rate": p.usage.rate(p.usage.kept),
        "removed_rate": p.usage.rate(p.usage.removed),
        "evidence_checked": p.evidence.checked,
        "evidence_passed": p.evidence.passed,
        "evidence_number_mismatch": p.evidence.number_mismatch,
        "qa_errors": p.qa_errors,
        "qa_warnings": p.qa_warnings,
        "quality_outcome": p.quality_outcome,
        "quality_fixes": p.quality_fixes,
        "benchmark": BENCHMARK_LABELS.get(p.benchmark_status or "", ""),
        "benchmark_max_diff_pct": p.benchmark_max_diff_pct,
        "llm_calls": p.llm_calls,
        "llm_cost_usd": p.llm_cost_usd,
    }


def to_csv(report: PilotReport) -> str:
    """엑셀에서 바로 열리도록 UTF-8 BOM을 붙인 CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in CSV_COLUMNS])
    for p in report.projects:
        row = csv_row(p, anonymous=report.anonymous)
        writer.writerow([_cell(row[key]) for key, _ in CSV_COLUMNS])
    return "﻿" + buf.getvalue()


def to_json(report: PilotReport) -> dict[str, Any]:
    summary = report.summary()
    summary["usage"] = summary["usage"].model_dump()
    return {
        "since": report.since.isoformat() if report.since else None,
        "until": report.until.isoformat() if report.until else None,
        "generated_at": report.generated_at.isoformat(),
        "summary": summary,
        "security": report.security,
        "projects": [
            {
                k: _cell(v) if isinstance(v, datetime) else v
                for k, v in csv_row(p, anonymous=report.anonymous).items()
            }
            for p in report.projects
        ],
    }
