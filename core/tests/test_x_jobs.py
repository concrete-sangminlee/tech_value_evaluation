"""감사 시정: 분석 작업의 저장·복구, 제안 결정, 단계 잠금, 개정판, 유사 평가. 모두 가상 자료."""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine import evaluate_full
from tve_engine.io import read_document
from tve_engine.models import ValuationInput

from tve_core import worker
from tve_core.agents.proposals import Proposal
from tve_core.archive import ArchiveQuery
from tve_core.auth import Role, User
from tve_core.clock import today
from tve_core.evidence.models import Evidence, Reliability, SourceType
from tve_core.graph import NodeStatus, ValuationGraph
from tve_core.llm import (
    BackendConfig,
    FakeBackend,
    Gateway,
    GatewayConfig,
    LlmRequest,
    LlmResponse,
    RoutingConfig,
    Tier,
)
from tve_core.security import DataClass
from tve_core.service import ProjectService, Settings, StateError
from tve_core.storage import JobRow, ProjectRow, RecordRow, ValuationRow, now
from tve_core.web.app import create_app

from .conftest_engine import EXAMPLE
from .test_workbench import BLOB_KEY, PASSWORD, _database_url, _login

ALL = ["extraction", "patent", "market", "finance"]
QUOTE = "국내 고체전해질 시장 규모는 2025년 1,250억 원으로 추정된다."


class Desk:
    """평가자 한 명과 자료가 있는 프로젝트, 가짜 모델."""

    def __init__(self, tmp_path: Path, **settings: Any) -> None:
        cfg = BackendConfig(
            name="fake",
            kind="fake",
            max_data_class=DataClass.C3,
            models={Tier.LIGHT: "l", Tier.STANDARD: "s", Tier.HEAVY: "h"},
        )
        self.fake = FakeBackend(cfg)
        gateway = Gateway(
            GatewayConfig(backends=[cfg], routing=RoutingConfig(preference=["fake"])),
            backends={"fake": self.fake},
        )
        values: dict[str, Any] = {
            "database_url": _database_url(tmp_path),
            "blob_dir": str(tmp_path / "blobs"),
            "secret_key": "test-secret",
            "profile": "A",
            "mfa_required_roles": [],
            "force_password_change": False,
            "blob_key": BLOB_KEY,
            "inline_jobs": False,
        }
        self.svc = ProjectService(Settings(**(values | settings)), gateway=gateway)
        self.admin = self.svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
        self.kim = self.user("kim", Role.EVALUATOR)
        self.pid = self.project("가상 전해질")

    def user(self, name: str, role: Role) -> User:
        return self.svc.create_user(name, name, PASSWORD, [role], by=self.admin)

    def project(self, name: str, unit: str = "백만원") -> str:
        pid = self.svc.create_project(self.kim, name, date(2026, 12, 31), currency_unit=unit)
        doc = self.svc.upload(self.kim, pid, "시장.txt", QUOTE.encode())
        self.doc_id = doc.id
        return pid

    def propose(self, key: str, value: Any) -> LlmResponse:
        return self.fake.tool(
            "propose_parameter",
            {
                "key": key,
                "value": value,
                "unit": "백만원",
                "rationale": "가상 근거입니다",
                "citations": [{"document_id": self.doc_id, "quote": QUOTE}],
            },
        )

    def add_proposal(self, pid: str, prop_id: str, key: str, value: Any, **extra: Any) -> str:
        fields: dict[str, Any] = {
            "evidence": [
                Evidence(
                    id="e1",
                    source_type=SourceType.EVALUATOR,
                    reliability=Reliability.C,
                    note="가상",
                )
            ]
        }
        p = Proposal(id=prop_id, key=key, value=value, rationale="r", agent="a", **fields | extra)
        with self.svc.db.session() as s, s.begin():
            s.add(
                RecordRow(
                    project_id=pid,
                    kind="proposal",
                    record_id=prop_id,
                    data=p.model_dump(mode="json"),
                )
            )
        return prop_id

    def run(self, agents: list[str]) -> dict[str, Any]:
        job_id = self.svc.run_analysis(self.kim, self.pid, agents)
        assert self.svc.process_next() == job_id
        return self.svc.job(self.kim, job_id)

    def steps(self, pid: str | None = None) -> dict[str, tuple[str, str]]:
        view = self.svc.project(self.kim, pid or self.pid)
        return {n["id"]: (n["status"], n["note"] or "") for n in view.graph}

    def proposals(self) -> dict[str, str]:
        return {f"{p.key}={p.value}": p.status for p in self.svc.proposals(self.kim, self.pid)}

    def draft(self, pid: str | None = None) -> dict[str, Any]:
        return self.svc.input_draft(self.kim, pid or self.pid)[0]

    def complete(self, pid: str, change: Callable[[dict[str, Any]], None] | None = None) -> None:
        data = read_document(EXAMPLE)
        if change is not None:
            change(data)
        assert self.svc.set_input(self.kim, pid, data) == []


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


def _boom(_: LlmRequest) -> LlmResponse:
    raise RuntimeError("HTTP 503")


# ------------------------------------------------------------ 에이전트마다 저장 (ai-03)


def test_finished_agents_are_kept_when_a_later_one_fails(desk: Desk) -> None:
    desk.fake.push(desk.propose("operating.cogs_ratio", 0.6), "추출을 마쳤습니다")
    desk.fake.push("권리성 자료가 없습니다")
    desk.fake.push(desk.propose("revenue.market_size", [10.0]), _boom)  # 제안한 뒤 실패
    job = desk.run(ALL)
    assert job["status"] == "failed" and "HTTP 503" in job["error"]
    assert "실행하지 않은 분석: 재무·사업성 분석" in job["error"]
    assert [r["agent"] for r in job["result"]["runs"]] == ["extraction", "patent"]
    # 실패한 에이전트가 근거와 함께 만들어 둔 제안도 남는다
    assert desk.proposals() == {
        "operating.cogs_ratio=0.6": "proposed",
        "revenue.market_size=[10.0]": "proposed",
    }
    steps = desk.steps()
    assert steps["extraction"][0] == steps["tech_analysis"][0] == "done"
    assert steps["market_research"][0] == "failed" and "503" in steps["market_research"][1]
    assert steps["business_analysis"][0] == "pending"


def test_requeued_job_skips_agents_it_already_finished(desk: Desk) -> None:
    class Killed(BaseException):
        """워커가 강제로 죽은 상황."""

    def kill(_: LlmRequest) -> LlmResponse:
        raise Killed

    desk.fake.push(desk.propose("operating.cogs_ratio", 0.6), "첫 분석", kill)
    job_id = desk.svc.run_analysis(desk.kim, desk.pid, ["extraction", "market"])
    with pytest.raises(Killed):
        desk.svc.process_next()
    assert desk.steps()["market_research"][0] == "running"
    _silence(desk, job_id)
    assert desk.svc.recover_stale_jobs() == {"requeued": [job_id], "failed": []}
    calls = len(desk.fake.requests)
    desk.fake.push("시장 분석")
    desk.svc.process_next()
    job = desk.svc.job(desk.kim, job_id)
    assert job["status"] == "done" and len(desk.fake.requests) == calls + 1  # 다시 부르지 않는다
    assert [r["final_text"] for r in job["result"]["runs"]] == ["첫 분석", "시장 분석"]


# ------------------------------------------------------------ 분석 중의 결정 (ai-04, ops-02)


def test_decisions_made_during_a_run_are_kept(desk: Desk) -> None:
    pid = desk.pid
    desk.add_proposal(pid, "old_a", "operating.cogs_ratio", 0.6)
    desk.add_proposal(pid, "old_r", "operating.sga_ratio", 0.2)
    desk.add_proposal(pid, "old_s", "operating.nwc_ratio", 0.1)

    def decide(_: LlmRequest) -> LlmResponse:
        desk.svc.decide(desk.kim, pid, "old_a", accept=True)
        desk.svc.decide(desk.kim, pid, "old_r", accept=False)
        return desk.propose("operating.cogs_ratio", 0.7)

    desk.fake.push(decide, desk.propose("operating.nwc_ratio", 0.15), "끝")
    assert desk.run(["extraction"])["status"] == "done"
    assert desk.proposals() == {
        "operating.cogs_ratio=0.6": "accepted",  # 분석 시작 때의 사본으로 되돌리지 않는다
        "operating.sga_ratio=0.2": "rejected",
        "operating.nwc_ratio=0.1": "superseded",  # 결정하지 않은 것만 새 제안으로 바뀐다
        "operating.cogs_ratio=0.7": "proposed",
        "operating.nwc_ratio=0.15": "proposed",
    }
    assert desk.draft()["operating"]["cogs_ratio"] == 0.6


def test_second_analysis_with_existing_proposals(desk: Desk) -> None:
    """SQLite: 저장 거래 안에서 감사 기록을 쓰면 잠긴다 (ops-14)."""
    keys = ["operating.cogs_ratio", "operating.sga_ratio", "operating.nwc_ratio"]
    for value in (0.1, 0.2):
        desk.fake.push(*(desk.propose(k, value) for k in keys), "끝")
        job = desk.run(["extraction"])
        assert job["status"] == "done", job["error"]
    assert sorted(desk.proposals().values()) == ["proposed"] * 3 + ["superseded"] * 3
    assert desk.svc.audit.verify().ok


# ------------------------------------------------------------ 워커 중단 복구 (ai-10, ops-05)


def _silence(desk: Desk, job_id: int) -> None:
    with desk.svc.db.session() as s, s.begin():
        job = s.get(JobRow, job_id)
        assert job is not None
        job.heartbeat_at = now() - timedelta(hours=1)


def _dead_job(desk: Desk, agents: list[str], attempts: int = 3) -> int:
    """재시도 한도까지 워커가 죽은 작업과 '실행 중'으로 남은 단계."""
    with desk.svc.db.session() as s, s.begin():
        row = s.get(ProjectRow, desk.pid)
        assert row is not None
        graph = ValuationGraph.for_purpose(row.purpose, row.graph)
        for a in agents:
            node = {"market": "market_research", "patent": "tech_analysis"}[a]
            graph.mark(node, NodeStatus.RUNNING, by="kim")
        row.graph = graph.dump()
        job = JobRow(
            project_id=desk.pid,
            kind="analysis",
            payload={"agents": agents},
            status="running",
            requested_by="kim",
            attempts=attempts,
            heartbeat_at=now() - timedelta(hours=1),
        )
        s.add(job)
        s.flush()
        return job.id


def test_giving_up_on_a_dead_job_releases_its_steps(desk: Desk) -> None:
    desk.complete(desk.pid)
    job_id = _dead_job(desk, ["patent", "market"])
    assert desk.svc.recover_stale_jobs() == {"requeued": [], "failed": [job_id]}
    steps = desk.steps()
    assert steps["tech_analysis"][0] == steps["market_research"][0] == "failed"
    assert "워커 응답 없음" in steps["market_research"][1]
    desk.svc.confirm_parameters(desk.kim, desk.pid)  # AI 분석 없이도 확정할 수 있다


def test_recovery_leaves_steps_of_other_active_jobs(desk: Desk) -> None:
    _dead_job(desk, ["patent", "market"])
    desk.svc.run_analysis(desk.kim, desk.pid, ["market"])  # 대기 중인 다른 작업
    desk.svc.recover_stale_jobs()
    steps = desk.steps()
    assert steps["tech_analysis"][0] == "failed" and steps["market_research"][0] == "running"


# ------------------------------------------------------------ 워커가 멈추지 않는다 (ops-15)


def test_deactivated_requester_fails_the_job(desk: Desk) -> None:
    job_id = desk.svc.run_analysis(desk.kim, desk.pid, ["market"])
    desk.svc.set_user_active(desk.admin, "kim", False)
    assert desk.svc.process_next() == job_id
    with desk.svc.db.session() as s:
        job = s.get(JobRow, job_id)
        assert job is not None and job.status == "failed" and "kim" in (job.error or "")
    assert desk.svc.process_next() is None  # 다시 집지 않는다


def test_project_deleted_during_the_run(desk: Desk) -> None:
    def delete(_: LlmRequest) -> LlmResponse:
        desk.svc.delete_project(desk.admin, desk.pid, "가상 삭제 요청")
        return desk.fake.text("끝")

    desk.fake.push(delete)
    job_id = desk.svc.run_analysis(desk.kim, desk.pid, ["market"])
    assert desk.svc.process_next() == job_id
    with desk.svc.db.session() as s:
        assert s.get(JobRow, job_id) is None


def test_worker_survives_unexpected_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    stop: list[worker._Stop] = []
    calls: list[str] = []

    class Broken:
        settings = Settings()

        def __init__(self, _: Settings) -> None: ...

        def recover_stale_jobs(self) -> dict[str, list[int]]:
            raise RuntimeError("DB 연결 끊김")

        def process_next(self) -> int | None:
            calls.append("next")
            if len(calls) == 2:
                stop[0].requested = True
                return None
            raise RuntimeError("DB 연결 끊김")

    monkeypatch.setattr(worker, "ProjectService", Broken)
    monkeypatch.setattr(worker.signal, "signal", lambda _, handler: stop.append(handler))
    monkeypatch.setattr(worker, "setup_logging", lambda: None)
    assert worker.main(poll_seconds=0) == 0 and len(calls) == 2


# ------------------------------------------------------------ 단계 잠금 (ops-10)


def test_concurrent_step_changes_do_not_overwrite_each_other(desk: Desk) -> None:
    if desk.svc.db.engine.dialect.name != "postgresql":
        pytest.skip("행 잠금은 PostgreSQL에서만 동작한다")
    svc, kim, pid = desk.svc, desk.kim, desk.pid
    with svc.db.session() as s, s.begin():
        row = svc._row(s, kim, pid, write=True)
        other = threading.Thread(
            target=lambda: svc.upload(kim, pid, "추가.txt", "추가 자료입니다".encode())
        )
        other.start()
        time.sleep(0.8)  # 잠그지 않으면 이 사이에 올리기가 끝난다
        svc._graph_mark(row, "market_research", NodeStatus.RUNNING, kim)
    other.join(timeout=10)
    steps = desk.steps()
    assert steps["documents"][1] == "추가.txt" and steps["market_research"][0] == "running"


# ------------------------------------------------------------ 끝난 단계가 실패로 (ops-01)


def test_failed_qa_invalidates_review_and_approval() -> None:
    g = ValuationGraph.for_purpose("ip_collateral")
    for node in ("documents", "parameters", "valuation", "report", "qa", "review", "approval"):
        gate = node in ("parameters", "review", "approval")
        g.mark(node, NodeStatus.CONFIRMED if gate else NodeStatus.DONE)
    # 끝난 적 없는 AI 분석이 실패해도 다른 단계는 그대로다
    g.mark("market_research", NodeStatus.RUNNING)
    assert g.mark("market_research", NodeStatus.FAILED) == []
    assert g.status("approval") == NodeStatus.CONFIRMED
    assert g.mark("qa", NodeStatus.FAILED) == ["review", "approval"]
    assert g.status("review") == g.status("approval") == NodeStatus.STALE


# ------------------------------------------------------------ 에이전트가 아는 사실 (ai-02)


def test_agents_get_project_facts(desk: Desk) -> None:
    pid = desk.project("비밀 평가명", unit="천원")
    ctx = desk.svc._context(desk.kim, pid)
    assert ctx.currency_unit == "천원"
    for fact in ("천원", "2026-12-31", "IP 담보", "기술요소법", "매출 추정 방식: explicit"):
        assert fact in ctx.project_facts
    assert "비밀 평가명" not in ctx.project_facts


def test_money_proposal_in_another_unit_is_refused(desk: Desk) -> None:
    pid = desk.project("천원 평가", unit="천원")
    desk.add_proposal(pid, "p1", "revenue.base_year_revenue", 1500.0, unit="백만원")
    with pytest.raises(StateError, match=r"백만원.*천원.*자릿수"):
        desk.svc.decide(desk.kim, pid, "p1", accept=True)
    assert desk.draft(pid)["revenue"]["base_year_revenue"] is None
    assert "천원" in desk.svc.proposal_notes(desk.kim, pid)["p1"][0]
    desk.add_proposal(pid, "p2", "revenue.base_year_revenue", 1_500_000.0, unit="천원")
    assert desk.svc.decide(desk.kim, pid, "p2", accept=True).notice == ""
    desk.add_proposal(pid, "p3", "revenue.base_year_revenue", 1_600_000.0)
    assert "단위가 없습니다" in desk.svc.decide(desk.kim, pid, "p3", accept=True).notice


# ------------------------------------------------------------ 쓰이지 않는 값 (ai-09, 추가 2·4)


def _direct_life(d: dict[str, Any]) -> None:
    d["economic_life"] = {"method": "direct", "years": 5}


def test_accepting_a_value_the_method_ignores_says_so(desk: Desk) -> None:
    client = TestClient(create_app(desk.svc), follow_redirects=False)
    token = _login(client, "kim")
    desk.add_proposal(desk.pid, "p1", "revenue.growth_rates", [0.1, 0.1])
    assert "직전 연도 × 성장률" in client.get(f"/projects/{desk.pid}").text  # 결정하기 전에도
    client.post(f"/projects/{desk.pid}/proposals/p1/accept", data={"csrf": token})
    page = client.get(f"/projects/{desk.pid}").text
    assert "계산에 쓰이지 않습니다" in page
    draft = desk.draft()
    assert draft["revenue"]["growth_rates"] == [0.1, 0.1]
    assert draft["revenue"]["method"] == "explicit"  # 방식은 평가자가 고른다
    desk.add_proposal(desk.pid, "p2", "operating.cogs_ratio", 0.6)
    assert desk.svc.decide(desk.kim, desk.pid, "p2", accept=True).notice == ""


@pytest.mark.parametrize(
    ("key", "value", "change", "match"),
    [
        ("economic_life.tct.ipc", "H01M", _direct_life, "TCT"),
        (
            "discount_rate.buildup.beta",
            1.1,
            lambda d: d.update(discount_rate={"method": "direct", "rate": 0.2}),
            "WACC",
        ),
        (
            "royalty.adjustment2.scores",
            [3] * 10,
            lambda d: d.update(
                royalty={
                    "base_rate": {"method": "rule_of_thumb", "operating_margin": 0.1},
                    "adjustment": {"scores": [0] * 15},
                }
            ),
            "모델 Ⅱ",
        ),
    ],
)
def test_proposal_that_would_break_a_complete_input_is_refused(
    desk: Desk, key: str, value: Any, change: Callable[[dict[str, Any]], None], match: str
) -> None:
    desk.complete(desk.pid, change)
    before = desk.draft()
    desk.add_proposal(desk.pid, "p1", key, value)
    with pytest.raises(StateError, match=match):
        desk.svc.decide(desk.kim, desk.pid, "p1", accept=True)
    assert desk.draft() == before
    assert desk.proposals()[f"{key}={value}"] == "proposed"
    desk.svc.confirm_parameters(desk.kim, desk.pid)


def test_industry_factor_replaces_the_component_form_and_comes_back(desk: Desk) -> None:
    desk.complete(desk.pid)
    before = desk.draft()
    desk.add_proposal(desk.pid, "p1", "contribution.industry_factor.value", 0.5)
    notice = desk.svc.decide(desk.kim, desk.pid, "p1", accept=True).notice
    assert "max_intangible_ratio = 0.62" in notice and "avg_tech_asset_ratio = 0.71" in notice
    assert desk.svc.input_draft(desk.kim, desk.pid)[1] == []
    desk.svc.decide(desk.kim, desk.pid, "p1", accept=False)
    assert desk.draft() == before


# ------------------------------------------------------------ 수용한 뒤 거절 (추가 3)


def test_rejecting_an_accepted_proposal_restores_the_input(desk: Desk) -> None:
    desk.complete(desk.pid)
    before = desk.draft()
    desk.add_proposal(desk.pid, "p1", "operating.cogs_ratio", 0.5)
    desk.svc.decide(desk.kim, desk.pid, "p1", accept=True)
    desk.svc.decide(desk.kim, desk.pid, "p1", accept=True)  # 두 번 눌러도 처음 값을 기억한다
    desk.svc.confirm_parameters(desk.kim, desk.pid)
    p = desk.svc.decide(desk.kim, desk.pid, "p1", accept=False)
    assert p.status == "rejected" and "0.62" in p.notice
    assert desk.draft() == before
    assert desk.steps()["parameters"][0] == "stale"  # 입력이 바뀌었으니 다시 확정한다


def test_rejection_does_not_touch_later_edits(desk: Desk) -> None:
    desk.complete(desk.pid)
    desk.add_proposal(desk.pid, "p1", "operating.cogs_ratio", 0.5)
    desk.svc.decide(desk.kim, desk.pid, "p1", accept=True)
    draft = copy.deepcopy(desk.draft())
    draft["operating"]["cogs_ratio"] = 0.55
    desk.svc.set_input(desk.kim, desk.pid, draft)
    p = desk.svc.decide(desk.kim, desk.pid, "p1", accept=False)
    assert "그대로 두었습니다" in p.notice and desk.draft()["operating"]["cogs_ratio"] == 0.55


def test_rejecting_two_accepted_proposals_for_one_value(desk: Desk) -> None:
    desk.complete(desk.pid)
    for pid_, value in (("p1", 0.5), ("p2", 0.4)):
        desk.add_proposal(desk.pid, pid_, "operating.cogs_ratio", value)
        desk.svc.decide(desk.kim, desk.pid, pid_, accept=True)
    desk.svc.decide(desk.kim, desk.pid, "p1", accept=False)
    assert desk.draft()["operating"]["cogs_ratio"] == 0.4
    desk.svc.decide(desk.kim, desk.pid, "p2", accept=False)
    assert desk.draft()["operating"]["cogs_ratio"] == 0.62  # 거절한 p1의 값으로 가지 않는다


def test_rejecting_an_old_record_warns_that_the_value_remains(desk: Desk) -> None:
    """예전에 수용한 제안에는 수용 전 값이 없다."""
    desk.complete(desk.pid)
    desk.add_proposal(desk.pid, "p1", "operating.cogs_ratio", 0.62, status="accepted")
    p = desk.svc.decide(desk.kim, desk.pid, "p1", accept=False)
    assert "남아 있습니다" in p.notice and desk.draft()["operating"]["cogs_ratio"] == 0.62


# ------------------------------------------------------------ 화면 (ai-19, ai-20)


def test_page_shows_the_agents_summary_and_why_it_stopped(desk: Desk) -> None:
    desk.fake.push("재무제표가 없어 <b>원가율</b>을 제안하지 못했습니다")
    desk.fake.push(*(desk.fake.tool("list_documents", {}) for _ in range(15)))
    desk.fake.push(desk.fake.tool("no_such_tool", {}))
    desk.fake.push(desk.fake.text("도중").model_copy(update={"stop_reason": "max_tokens"}))
    assert desk.run(["extraction", "market", "finance"])["status"] == "done"
    steps = desk.steps()
    assert steps["extraction"] == ("done", "제안 0건")
    assert steps["market_research"] == ("done", "제안 0건 · 중간에 멈춤 (횟수 한도)")
    assert steps["business_analysis"] == ("failed", "제안 0건 · 중간에 멈춤 (출력 길이 한도)")
    client = TestClient(create_app(desk.svc), follow_redirects=False)
    _login(client, "kim")
    page = client.get(f"/projects/{desk.pid}").text
    assert "재무제표가 없어 &lt;b&gt;원가율&lt;/b&gt;을 제안하지 못했습니다" in page
    assert "AI가 남긴 마지막 요약" in page and "거부되거나 실패한 도구 호출 1건" in page


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_web_evidence_links_to_its_source(desk: Desk, scheme: str) -> None:
    url = f"{scheme}://stat.example/report"
    web = Evidence(
        id="w1",
        source_type=SourceType.WEB,
        reliability=Reliability.B,
        document_id="web_0123456789ab",
        url=url,
        title="가상 통계",
        quote="가상 문장",
        retrieved_at=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
    )
    desk.add_proposal(desk.pid, "p1", "operating.cogs_ratio", 0.5, evidence=[web])
    client = TestClient(create_app(desk.svc), follow_redirects=False)
    _login(client, "kim")
    page = client.get(f"/projects/{desk.pid}").text
    assert "documents/web_" not in page and url in page and "조회 2026-12-01 09:00" in page
    assert (f'<a href="{url}" rel="noopener noreferrer">' in page) == (scheme == "https")


# ------------------------------------------------------------ 개정판 보존 기한 (ops-08)


def _issued(desk: Desk, retain: date | None) -> None:
    with desk.svc.db.session() as s, s.begin():
        row = s.get(ProjectRow, desk.pid)
        assert row is not None
        graph = ValuationGraph.for_purpose(row.purpose, row.graph)
        graph.state["issued"].status = NodeStatus.DONE
        row.graph, row.retain_until = graph.dump(), retain


@pytest.mark.parametrize(
    ("default", "original", "expected"),
    [(30, -1, 30), (30, 90, 90), (30, None, None), (None, -1, None), (None, 10, 10)],
)
def test_revision_retention(
    tmp_path: Path, default: int | None, original: int | None, expected: int | None
) -> None:
    desk = Desk(tmp_path, retention_days=default)

    def day(offset: int | None) -> date | None:
        return None if offset is None else today() + timedelta(days=offset)

    _issued(desk, day(original))
    new = desk.svc.create_revision(desk.kim, desk.pid, "가상 정정")
    assert desk.svc.project(desk.kim, new).retain_until == day(expected)
    assert desk.svc.purge_expired(desk.admin) == []  # 원본도 함께 남는다


# ------------------------------------------------------------ 유사 평가 (docs-17)


def test_similar_cases_count_one_edition_per_valuation(desk: Desk) -> None:
    data = read_document(EXAMPLE)
    result = evaluate_full(ValuationInput.model_validate(data), desk.svc.reference_store()).result
    desk.complete(desk.pid)
    draft = desk.draft()
    editions: list[str] = []
    with desk.svc.db.session() as s, s.begin():
        for n in (1, 2, 3, 4):
            s.add(
                ProjectRow(
                    id=f"other{n}",
                    name="다른 전해질",
                    purpose="ip_collateral",
                    valuation_date=date(2026, 12, 31),
                    created_by="kim",
                    members=["kim"],
                    graph={},
                    input_draft=draft,
                    revision=n,
                    revision_of=editions[-1] if editions else None,
                )
            )
            s.flush()
            editions.append(f"other{n}")
            if n < 4:  # 4판은 아직 산정 전
                s.add(
                    ValuationRow(
                        project_id=f"other{n}",
                        input={},
                        result=result.model_dump(mode="json"),
                        created_by="kim",
                    )
                )
    view = desk.svc.similar_cases(desk.kim, desk.pid)
    assert [c.entry.project_id for c in view.cases] == ["other3"]
    assert {r.cases for r in view.ranges} <= {0, 1}


# ------------------------------------------------------------ 평가명·평가기준일 (gap-5)


def test_project_follows_name_and_date_in_the_input(desk: Desk) -> None:
    def rename(d: dict[str, Any]) -> None:
        d["meta"] |= {"name": "새 이름", "valuation_date": "2025-12-31"}

    desk.complete(desk.pid, rename)
    view = desk.svc.project(desk.kim, desk.pid)
    assert (view.name, view.valuation_date) == ("새 이름", date(2025, 12, 31))
    hit = desk.svc.search_archive(desk.kim, ArchiveQuery(date_to=date(2025, 12, 31)))
    assert [h.entry.name for h in hit] == ["새 이름"]
    # 비었거나 잘못된 값은 반영하지 않는다
    draft = desk.draft()
    draft["meta"] |= {"name": " ", "valuation_date": "내일"}
    desk.svc.save_input_section(desk.kim, desk.pid, draft, {}, "기본 정보")
    assert desk.svc.project(desk.kim, desk.pid).name == "새 이름"


def test_revision_keeps_its_edition_mark(desk: Desk) -> None:
    desk.complete(desk.pid)
    _issued(desk, None)
    new = desk.svc.create_revision(desk.kim, desk.pid, "가상 정정")
    draft = desk.draft(new)
    draft["meta"]["name"] = "고친 이름"
    desk.svc.set_input(desk.kim, new, draft)
    assert desk.svc.project(desk.kim, new).name == "고친 이름 (개정 2)"
