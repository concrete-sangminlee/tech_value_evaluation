"""분석 작업 큐: 요청·처리·하트비트·멈춘 작업 복구."""

from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from typing import Any

from sqlalchemy import select

from ..auth import User
from ..graph import NodeStatus
from ..storage import JobRow, ProjectRow, now
from ._common import AGENT_NODES, WORKER_ID, NotFoundError, log
from .analysis import AnalysisLayer, finished_agents
from .projects import ROW_LOCK


class _Heartbeat:
    """작업을 처리하는 동안 주기적으로 하트비트를 남긴다 (워커 비정상 종료 탐지용)."""

    def __init__(self, service: JobsLayer, job_id: int, interval: float | None = None) -> None:
        self.service, self.job_id = service, job_id
        self.interval = interval or max(1.0, service.settings.job_stale_seconds / 5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.service.heartbeat(self.job_id)
            except Exception:  # 하트비트 실패가 작업을 멈추지는 않는다
                log.warning("heartbeat failed", extra={"job_id": self.job_id})

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


class JobsLayer(AnalysisLayer):
    def enqueue(self, user: User, pid: str, kind: str, payload: dict[str, Any]) -> int:
        with self.db.session() as s, s.begin():
            self._row(s, user, pid, write=True)
            job = JobRow(project_id=pid, kind=kind, payload=payload, requested_by=user.username)
            s.add(job)
            s.flush()
            job_id = job.id
        self.audit.append(user.actor, "job.enqueue", pid, {"job_id": job_id, "kind": kind})
        if self.settings.inline_jobs:
            self.process(job_id)
        return job_id

    def process_next(self) -> int | None:
        with self.db.session() as s:
            job = s.scalars(
                select(JobRow).where(JobRow.status == "queued").order_by(JobRow.id).limit(1)
            ).first()
            job_id = job.id if job else None
        if job_id is not None:
            self.process(job_id)
        return job_id

    def process(self, job_id: int) -> None:
        with self.db.session() as s, s.begin():
            # 워커가 여러 개여도 한 작업은 한 번만 잡는다 (PostgreSQL 행 잠금)
            job = s.get(JobRow, job_id, with_for_update=True)
            if job is None or job.status != "queued":
                return
            job.status = "running"
            job.started_at = job.heartbeat_at = now()
            job.attempts = (job.attempts or 0) + 1
            job.worker = WORKER_ID
            kind, pid, payload, username = (
                job.kind,
                job.project_id,
                dict(job.payload),
                job.requested_by,
            )
        started = time.monotonic()
        status, error = "done", None
        try:
            if kind != "analysis":
                raise ValueError(f"알 수 없는 작업: {kind}")
            user = self.get_user(username)  # 요청한 뒤 비활성화된 계정이면 여기서 실패한다
            with _Heartbeat(self, job_id):
                self._do_analysis(user, pid, payload["agents"], job_id)
        except Exception as exc:  # 작업 실패는 기록하고 그래프에 반영한다
            status, error = "failed", f"{type(exc).__name__}: {exc}"
        with self.db.session() as s, s.begin():
            row = s.get(ProjectRow, pid, with_for_update=ROW_LOCK)
            job = s.get(JobRow, job_id)
            if job is None:  # 처리하는 동안 프로젝트가 삭제됐다: 남길 곳이 없다
                log.warning("job dropped", extra={"job_id": job_id, "kind": kind})
                return
            if error is not None:
                skipped = self._fail_agents(s, row, job, error)
                if skipped:
                    error += f" (실행하지 않은 분석: {', '.join(skipped)})"
            job.status, job.error, job.finished_at = status, error, now()
        elapsed = time.monotonic() - started
        log.info(
            "job finished",
            extra={"job_id": job_id, "kind": kind, "status": status, "seconds": round(elapsed, 3)},
        )
        self.audit.append("system:worker", f"job.{status}", pid, {"job_id": job_id, "kind": kind})

    def _fail_agents(self, s: Any, row: ProjectRow | None, job: JobRow, error: str) -> list[str]:
        """실패한 작업이 멈춘 단계를 '실패'로 표시하고, 실행하지 못한 나머지 분석 이름을 돌려준다.

        에이전트는 차례로 실행하므로 끝나지 않은 첫 에이전트가 멈춘 곳이다. '실행 중'으로 남은
        단계는 파라미터 확정을 막으므로 함께 푼다. 다른 작업이 맡은 단계는 건드리지 않는다.
        """
        done = finished_agents(job)
        left = [a for a in (job.payload or {}).get("agents", []) if a in AGENT_NODES]
        left = [a for a in left if a not in done]
        if row is None or not left:
            return []
        busy: set[str] = set()
        for other in s.scalars(
            select(JobRow).where(
                JobRow.project_id == job.project_id,
                JobRow.id != job.id,
                JobRow.status.in_(("queued", "running")),
            )
        ):
            busy |= set((other.payload or {}).get("agents", [])) - finished_agents(other)
        graph = self._graph(row)
        for i, agent in enumerate(left):
            node = AGENT_NODES[agent]
            now_status = graph.status(node)
            stopped_here = i == 0 and now_status not in (NodeStatus.DONE, NodeStatus.CONFIRMED)
            if agent not in busy and (stopped_here or now_status == NodeStatus.RUNNING):
                graph.state[node].status = NodeStatus.FAILED
                graph.state[node].note = error[:200]
        row.graph = graph.dump()
        return [graph.specs[AGENT_NODES[a]].label for a in left[1:]]

    def heartbeat(self, job_id: int) -> None:
        with self.db.session() as s, s.begin():
            job = s.get(JobRow, job_id)
            if job is not None and job.status == "running":
                job.heartbeat_at = now()

    def recover_stale_jobs(self) -> dict[str, list[int]]:
        """하트비트가 끊긴 작업(워커 비정상 종료)을 다시 대기시킨다.

        재시도 한도를 넘은 작업은 실패로 처리한다.
        """
        cutoff = now() - timedelta(seconds=self.settings.job_stale_seconds)
        requeued: list[int] = []
        failed: list[int] = []
        with self.db.session() as s:
            found = s.execute(
                select(JobRow.id, JobRow.project_id)
                .where(JobRow.status == "running", JobRow.heartbeat_at < cutoff)
                .order_by(JobRow.id)
            ).all()
        for job_id, pid in found:
            with self.db.session() as s, s.begin():
                # 저장하는 워커와 같은 순서(프로젝트 → 작업)로 잠그고, 그 사이 끝났는지 다시 본다
                row = s.get(ProjectRow, pid, with_for_update=ROW_LOCK)
                job = s.scalars(
                    select(JobRow)
                    .where(
                        JobRow.id == job_id,
                        JobRow.status == "running",
                        JobRow.heartbeat_at < cutoff,
                    )
                    .with_for_update(skip_locked=True)
                ).first()
                if job is None:
                    continue
                if (job.attempts or 0) >= self.settings.job_max_attempts:
                    job.status, job.finished_at = "failed", now()
                    job.error = f"워커 응답 없음: 재시도 {job.attempts}회 초과"
                    self._fail_agents(s, row, job, job.error)
                    failed.append(job.id)
                else:
                    job.status, job.worker = "queued", None
                    requeued.append(job.id)
        for jid in requeued:
            self.audit.append("system:worker", "job.requeued", None, {"job_id": jid})
        for jid in failed:
            self.audit.append("system:worker", "job.failed", None, {"job_id": jid, "stale": True})
        return {"requeued": requeued, "failed": failed}

    def job(self, user: User, job_id: int) -> dict[str, Any]:
        with self.db.session() as s:
            job = s.get(JobRow, job_id)
            if job is None:
                raise NotFoundError(f"작업을 찾을 수 없습니다: {job_id}")
            self._row(s, user, job.project_id)
            return {
                "id": job.id,
                "kind": job.kind,
                "status": job.status,
                "error": job.error,
                "result": json.loads(json.dumps(job.result)) if job.result else None,
            }
