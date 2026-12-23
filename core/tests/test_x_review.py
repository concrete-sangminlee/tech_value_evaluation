"""Phase X 재점검에서 찾은 결함의 회귀 시험. 모든 자료와 사람은 가상이다."""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.agents.proposals import Proposal
from tve_core.approval import ApprovalPolicy
from tve_core.auth import AuthorizationError, Role, User
from tve_core.quality import all_ok
from tve_core.reports import ReportDraft
from tve_core.service import ProjectService, StateError
from tve_core.storage import RecordRow
from tve_core.web.app import create_app

from .html_util import visible
from .test_e1_security import _ready, _users
from .test_inputs import _new_project, client  # noqa: F401
from .test_workbench import _csrf, _login, service  # noqa: F401
from .test_x_calc import EXAMPLES, SCORES, TABLE_17, _life, _save_life
from .test_x_reports import (
    QUOTES,
    _approve,
    _draft,
    _evidence,
    _report,
    _revalue,
    _status,
    _store_draft,
    _table,
    _valued,
)

# ---- r-ai-01 수용한 제안을 모두 거절하면 처음 값으로 돌아온다 ----

DEBT = "discount_rate.buildup.debt_ratio"
ORIGINAL = 0.3


class Desk:
    """제안을 넣고 수용(+)·거절(-)한다."""

    def __init__(self, svc: ProjectService, key: str = DEBT) -> None:
        self.svc, self.key = svc, key
        self.kim = svc.create_user("kim", "김평가", "demo-password-1", [Role.EVALUATOR])
        self.pid = _valued(svc, self.kim)
        self.set(ORIGINAL)

    def draft(self) -> dict[str, Any]:
        return self.svc.input_draft(self.kim, self.pid)[0]

    def set(self, value: float) -> None:
        d = copy.deepcopy(self.draft())
        d["discount_rate"]["buildup"]["debt_ratio"] = value
        self.svc.set_input(self.kim, self.pid, d)

    def value(self) -> float:
        out: float = self.draft()["discount_rate"]["buildup"]["debt_ratio"]
        return out

    def add(self, **values: Any) -> None:
        for name, value in values.items():
            _propose(self.svc, self.pid, name, self.key, value)

    def do(self, steps: str) -> str:
        """'+A +B -A'처럼 적은 순서대로 결정한다. 마지막 안내를 돌려준다."""
        notice = ""
        for step in steps.split():
            accept = step[0] == "+"
            notice = self.svc.decide(self.kim, self.pid, step[1:], accept=accept).notice
        return notice


def _propose(
    svc: ProjectService,
    pid: str,
    name: str,
    key: str,
    value: Any,
    unit: str | None = None,
    status: str = "proposed",
) -> None:
    p = Proposal(
        id=name,
        key=key,
        label=key,
        value=value,
        unit=unit,
        rationale="가상 근거",
        agent="finance",
        evidence=[],
        status=status,  # type: ignore[arg-type]
    )
    with svc.db.session() as s, s.begin():
        data = p.model_dump(mode="json")
        s.add(RecordRow(project_id=pid, kind="proposal", record_id=name, data=data))


@pytest.fixture
def desk(service: ProjectService) -> Desk:  # noqa: F811
    return Desk(service)


@pytest.mark.parametrize("b", [0.3, 0.25, 0.2], ids=["원래 값과 같음", "다른 값", "A와 같음"])
@pytest.mark.parametrize(
    "steps",
    [
        "+A +B -B -A",
        "+A +B -A -B",
        "+A +B +A -A -B",
        "+A +B +A -B -A",
        "+A +B +A +B -A -B",
        "+A +B +A +B -B -A",
        "+A +A +B +B -B -A",
        "+A +B -A +A -B -A",
        "+A +B -A +A -A -B",
    ],
)
def test_rejecting_all_accepted_proposals_restores_the_original(
    desk: Desk, steps: str, b: float
) -> None:
    before = desk.draft()
    desk.add(A=0.2, B=b)
    desk.do(steps)
    assert desk.draft() == before


@pytest.mark.parametrize("order", ["-A -B -C", "-C -B -A", "-B -A -C", "-B -C -A", "-C -A -B"])
def test_three_proposals_reject_in_any_order(desk: Desk, order: str) -> None:
    before = desk.draft()
    desk.add(A=0.2, B=0.25, C=0.2)  # A와 C는 같은 값이다
    desk.do("+A +B +C")
    desk.do(order)
    assert desk.draft() == before


def test_rejection_goes_back_to_the_value_it_replaced(desk: Desk) -> None:
    desk.add(A=0.2, B=0.25, C=0.2)
    desk.do("+A +B +C")
    desk.do("-C")
    assert desk.value() == 0.25  # A와 값이 같아도 C가 갈아 끼운 것은 B다
    desk.do("-B")
    assert desk.value() == 0.2


@pytest.mark.parametrize(("steps", "left"), [("-A -B", 0.27), ("-B -A", 0.27)])
@pytest.mark.parametrize("b", [0.25, 0.2, 0.3])
def test_a_manual_edit_between_acceptances_is_kept(
    desk: Desk, steps: str, left: float, b: float
) -> None:
    desk.add(A=0.2, B=b)
    desk.do("+A")
    desk.set(0.27)
    desk.do("+B")
    desk.do(steps)
    assert desk.value() == left


def test_same_value_proposals_say_why_the_input_stays(desk: Desk) -> None:
    desk.add(A=0.2, B=0.2)
    desk.do("+A +B")
    assert "같은 값의 다른 제안" in desk.do("-B")
    assert desk.value() == 0.2
    assert f"({ORIGINAL})로 되돌렸습니다" in desk.do("-A")


def test_unknown_state_of_an_old_record_is_not_reported_as_restored(desk: Desk) -> None:
    """수용 전 값을 남기지 않던 때 수용한 A의 값을 '수용 전 값'이라고 하지 않는다."""
    desk.set(0.2)
    _propose(desk.svc, desk.pid, "A", DEBT, 0.2, status="accepted")
    desk.add(B=0.25)
    desk.do("+B -A")
    assert "남아 있습니다" in desk.do("-B")


# ---- r-ai-02 띄어 쓴 단위, 모르는 단위 ----


@pytest.mark.parametrize(
    ("unit", "refused", "notice"),
    [
        ("억 원", "억원.*다릅니다", None),
        ("억\u00a0원", "억원.*다릅니다", None),
        ("십억원", "십억원.*알 수 없습니다", None),
        ("백만 원", None, ""),
        ("백만원", None, ""),
        (None, None, "단위가 없습니다"),
        (" ", None, "단위가 없습니다"),
    ],
)
def test_stored_units_are_read_as_written(
    desk: Desk, unit: str | None, refused: str | None, notice: str | None
) -> None:
    _propose(desk.svc, desk.pid, "p", "revenue.base_year_revenue", 100.0, unit=unit)
    notes = desk.svc.proposal_notes(desk.kim, desk.pid).get("p", [])
    before = desk.draft()
    if refused is not None:
        assert any(re.search(refused, n) for n in notes)
        with pytest.raises(StateError, match=refused):
            desk.do("+p")
        assert desk.draft() == before
        return
    assert not any("단위" in n for n in notes)
    got = desk.do("+p")
    assert notice in got if notice else "단위" not in got


# ---- r-calc-1 영향요인 점수: 수용한 값과 직접 적은 값이 같은 결과를 낸다 ----


def _unscored(
    client: TestClient,  # noqa: F811
    svc: ProjectService,
    **life: Any,
) -> tuple[User, str]:
    kim = svc.get_user("kim")
    pid = _new_project(client, "ip_collateral")
    d = copy.deepcopy(read_document(EXAMPLES / "ip_collateral_example.yaml"))
    d["economic_life"] = {"method": "tct_adjusted", "tct": {"q1": 3, "median": 6, "q3": 12}, **life}
    svc.set_input(kim, pid, d)
    return kim, pid


def _tech_value(svc: ProjectService, kim: User, pid: str) -> float:
    svc.confirm_parameters(kim, pid)
    return svc.run_valuation(kim, pid).tech_value


SCORE_KEY = "economic_life.factor_scores"


@pytest.mark.parametrize("life", [{}, {"factor_scores": [], "factor_weights": []}])
def test_accepted_scores_give_the_value_of_typed_scores(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
    life: dict[str, Any],
) -> None:
    scores = [1, 4, 1, 4, 4, 5, 1, 4, 3, 2]
    kim, typed = _unscored(client, service, **life)
    _save_life(client, typed, {f"sheet.life.{i}": [str(s)] for i, s in enumerate(scores)})
    _, taken = _unscored(client, service, **life)
    before = service.input_draft(kim, taken)[0]
    _propose(service, taken, "p", SCORE_KEY, scores)
    notice = service.decide(kim, taken, "p", accept=True).notice
    assert "표 17의 가중치(7, 4, 5, 3, 3, 4, 4, 4, 3, 4)" in notice
    assert _life(service, kim, taken)["factor_weights"] == TABLE_17
    assert _tech_value(service, kim, taken) == _tech_value(service, kim, typed)

    service.decide(kim, taken, "p", accept=False)
    assert service.input_draft(kim, taken)[0] == before


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_two_score_proposals_restore_the_empty_weights(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
    order: tuple[str, str],
) -> None:
    kim, pid = _unscored(client, service)
    before = service.input_draft(kim, pid)[0]
    _propose(service, pid, "a", SCORE_KEY, SCORES)
    _propose(service, pid, "b", SCORE_KEY, SCORES[::-1])
    for name in ("a", "b"):
        service.decide(kim, pid, name, accept=True)
    assert _life(service, kim, pid)["factor_weights"] == TABLE_17
    for name in order:
        service.decide(kim, pid, name, accept=False)
    assert service.input_draft(kim, pid)[0] == before


def test_stored_weights_are_not_replaced(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim, pid = _unscored(client, service, factor_weights=[2, 1] * 5)
    _propose(service, pid, "p", SCORE_KEY, SCORES)
    assert service.decide(kim, pid, "p", accept=True).notice == ""
    assert _life(service, kim, pid)["factor_weights"] == [2, 1] * 5

    # 점수가 이미 있고 가중치가 비어 있으면 동일 가중 그대로 두고 알린다
    kim, pid = _unscored(client, service, factor_scores=SCORES[::-1])
    _propose(service, pid, "p", SCORE_KEY, SCORES)
    assert "같은 비중" in service.decide(kim, pid, "p", accept=True).notice
    assert not _life(service, kim, pid).get("factor_weights")


def test_model_1_notice_says_weights_are_not_used(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim, pid = _unscored(client, service, method="tct_model1")
    _propose(service, pid, "p", SCORE_KEY, [1, 0] * 5)
    assert "모델 Ⅰ은 가중치를 쓰지 않습니다" in service.decide(kim, pid, "p", accept=True).notice


def test_weights_edited_after_acceptance_survive_rejection(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim, pid = _unscored(client, service)
    _propose(service, pid, "p", SCORE_KEY, SCORES)
    service.decide(kim, pid, "p", accept=True)
    d = copy.deepcopy(service.input_draft(kim, pid)[0])
    d["economic_life"]["factor_weights"] = [2, 1] * 5
    service.set_input(kim, pid, d)
    service.decide(kim, pid, "p", accept=False)
    life = _life(service, kim, pid)
    assert life["factor_weights"] == [2, 1] * 5 and not life.get("factor_scores")


# ---- 보고서 ----


def _web(svc: ProjectService, username: str) -> tuple[TestClient, str]:
    web = TestClient(create_app(svc), follow_redirects=False)
    return web, _login(web, username)


def test_evidence_boxes_are_not_restored_by_the_browser(
    service: ProjectService,  # noqa: F811
) -> None:
    """r-report-1: 뒤로 가면 브라우저가 고른 상태를 칸 순서로 되살려 다른 근거에 붙인다."""
    kim = _users(service)["kim"]
    pid = _valued(service, kim, QUOTES)
    ev = _evidence(service, kim, pid)
    _report(service, kim, pid)
    service.add_sentence(kim, pid, "rights", QUOTES[0], [ev[QUOTES[0]].id])
    (doc,) = service.documents(kim, pid)
    service.delete_document(kim, pid, doc.id)  # 자료함에서 지운 근거의 칸도 본다
    service.upload(kim, pid, "다른자료.txt", "\n".join(QUOTES).encode())
    _evidence(service, kim, pid)
    web, _ = _web(service, "kim")
    page = web.get(f"/projects/{pid}/report").text
    assert "자료함에서 지운 근거" in page and 'id="evidence-list"' in page
    boxes = re.findall(r'<input type="checkbox" name="evidence"[^>]*>', page)
    assert len(boxes) >= 4
    assert all('autocomplete="off"' in b for b in boxes)


def test_written_sections_are_not_called_empty(service: ProjectService) -> None:  # noqa: F811
    """r-report-2"""
    u = _users(service)
    pid = _ready(service, u["kim"])
    web, _ = _web(service, "lee")
    stored = _draft(service, u["kim"], pid).warnings
    assert any("비어 있습니다" in w for w in stored)
    assert "비어 있습니다 (평가자 작성 필요)" not in web.get(f"/projects/{pid}/report").text

    def model_failure(data: dict[str, Any]) -> None:
        data["warnings"].append("AI 모델을 쓰지 못해(시간 초과) 그대로 넣었습니다")

    _store_draft(service, pid, model_failure)
    page = web.get(f"/projects/{pid}/report").text
    assert "AI 모델을 쓰지 못해" in page and "초안을 만들 때 생긴 알림" in page
    # 저장된 알림은 그대로다 (검토 서명이 가리키는 내용이다)
    assert _draft(service, u["kim"], pid).warnings[:-1] == stored


def test_messages_say_when_a_draft_changed(service: ProjectService) -> None:  # noqa: F811
    """r-report-3"""
    u = _users(service)
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)
    web, _ = _web(service, "kim")

    def qualify(text: str) -> str:
        data = {"csrf": _csrf(web, "/account"), "qualification": text}
        assert web.post("/account/qualification", data=data).status_code == 303
        return visible(web.get("/account").text)

    page = qualify("기술가치평가사 (가상)")
    assert "초안 1건에 바로 반영했습니다" in page and "다시 받아야 합니다" in page
    assert _status(service, u["kim"], pid)["approval"] == "stale"
    page = qualify("기술가치평가사 (가상)")  # 바뀐 것이 없으면 말하지 않는다
    assert "저장했습니다" in page and "바로 반영했습니다" not in page
    assert "다음 보고서 초안부터" not in page

    def add(target: str, username: str) -> str:
        url = f"/projects/{target}"
        data = {"csrf": _csrf(web, url), "username": username, "action": "add"}
        assert web.post(f"{url}/members", data=data).status_code == 303
        return visible(web.get(url).text)

    page = add(pid, "choi")
    assert "참여자를 추가했습니다: choi" in page and "평가자 표에도 바로 반영했습니다" in page
    page = add(_valued(service, u["kim"]), "choi")  # 초안이 없는 평가
    assert "참여자를 추가했습니다: choi" in page and "바로 반영했습니다" not in page


def test_removing_a_sentence_counts_as_authorship(service: ProjectService) -> None:  # noqa: F811
    """r-report-4: 산정이 바뀐 초안에서 문장을 지운 사람도 검토할 수 없다."""
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_member(u["kim"], pid, "dual", True)
    service.add_sentence(u["kim"], pid, "rights", "지울 문장이다.")
    _revalue(service, u["kim"], pid)
    draft = _draft(service, u["kim"], pid)
    target = next(x.id for _, x in draft.sentences() if x.text == "지울 문장이다.")
    service.remove_sentence(u["dual"], pid, target)
    service.set_member(u["kim"], pid, "dual", False)
    _report(service, u["kim"], pid)
    with pytest.raises(AuthorizationError, match="직무 분리"):
        service.pass_gate(u["dual"], pid, "review", all_ok())


def _interleave(
    svc: ProjectService, monkeypatch: pytest.MonkeyPatch, other: Callable[[], Any]
) -> None:
    """다음 저장이 초안을 읽은 뒤, 잠그기 전에 다른 사람의 저장이 끝나게 한다."""
    original, pending = svc._sync_evidence, [other]

    def sync(pid: str, draft: ReportDraft) -> bool:
        if pending:
            pending.pop()()
        return original(pid, draft)

    monkeypatch.setattr(svc, "_sync_evidence", sync)


@pytest.mark.parametrize("kind", ["add", "edit", "remove", "approve"])
def test_simultaneous_edit_is_refused_not_lost(
    service: ProjectService,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """r-report-5: 두 웹 프로세스가 동시에 고치면 뒤에 저장하는 쪽을 거절한다."""
    u = _users(service)
    kim, choi = u["kim"], u["choi"]
    pid = _ready(service, kim)
    service.set_member(kim, pid, "choi", True)
    service.add_sentence(kim, pid, "rights", "고칠 문장이다.")
    sid = _draft(service, kim, pid).section("rights").sentences[-1].id
    act: dict[str, tuple[str, Callable[[], Any]]] = {
        "add": (
            "report.add_sentence",
            lambda: service.add_sentence(kim, pid, "market", "김의 문장"),
        ),
        "edit": ("report.edit", lambda: service.edit_sentence(kim, pid, sid, "고친 문장")),
        "remove": ("report.remove_sentence", lambda: service.remove_sentence(kim, pid, sid)),
        "approve": ("report.approve_section", lambda: service.approve_section(kim, pid, "opinion")),
    }
    action, edit = act[kind]

    def mine() -> int:
        return sum(e.action == action and e.actor == kim.actor for e in service.audit.query(pid))

    before = mine()
    _interleave(
        service, monkeypatch, lambda: service.add_sentence(choi, pid, "business", "최의 문장")
    )
    with pytest.raises(StateError, match="다른 사람이 이 보고서를 고쳐"):
        edit()
    texts = [x.text for _, x in _draft(service, kim, pid).sentences()]
    assert "최의 문장" in texts and "고칠 문장이다." in texts and "김의 문장" not in texts
    assert mine() == before  # 저장하지 않은 수정은 기록하지 않는다
    edit()  # 다시 하면 된다
    assert "최의 문장" in [x.text for _, x in _draft(service, kim, pid).sentences()]
    assert mine() == before + 1


def test_automatic_table_updates_retry_after_an_edit(
    service: ProjectService,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """이미 저장한 자격·평가 기본사항은 동시 수정이 있어도 초안에 들어간다."""
    u = _users(service)
    kim = u["kim"]
    pid = _ready(service, kim)
    _interleave(service, monkeypatch, lambda: service.add_sentence(kim, pid, "rights", "하나"))
    assert service.set_qualification(kim, "공학박사 (가상)") == 1
    _interleave(service, monkeypatch, lambda: service.add_sentence(kim, pid, "rights", "둘"))
    data = service.engagement(kim, pid).model_dump()
    service.save_engagement(kim, pid, {**data, "client": "바뀐 가상기업"})
    draft = _draft(service, kim, pid)
    assert {"하나", "둘"} <= {x.text for _, x in draft.sentences()}
    assert _table(draft, "assessors")[0][2] == "공학박사 (가상)"
    assert any("바뀐 가상기업" in r for r in _table(draft, "engagement"))


def test_old_draft_shows_the_error_that_blocks_review(
    service: ProjectService,  # noqa: F811
) -> None:
    """r-report-6: 예전에 만든 초안의 근거 목록 오류를 검토 전에 평가자가 본다."""
    u = _users(service)
    kim = u["kim"]
    pid = _valued(service, kim, QUOTES)
    ev = _evidence(service, kim, pid)
    _report(service, kim, pid)
    service.add_sentence(kim, pid, "rights", QUOTES[0], [ev[QUOTES[0]].id])
    assert [i.step.key for i in service.worklist(u["lee"], only=pid)] == ["review"]

    def forget(data: dict[str, Any]) -> None:
        for sec in data["sections"]:
            for t in sec["tables"]:
                if t["id"] == "evidence":
                    t["rows"] = []

    _store_draft(service, pid, forget)
    message = "부록 근거 목록이 본문의 근거 번호와 다릅니다"
    web, _ = _web(service, "kim")
    page = visible(web.get(f"/projects/{pid}/report").text)
    assert "QA 결과: 오류 1" in page and message in page
    page = web.get(f"/projects/{pid}").text
    assert re.search(r'QA 오류 <strong class="issue-error">1</strong>', page)
    assert [i.step.key for i in service.project_todo(kim, pid).items] == ["qa"]
    assert service.worklist(u["lee"], only=pid) == []
    assert service.next_steps(kim)[pid] == "QA 오류 해결"

    _report(service, kim, pid)
    assert "QA 결과: 오류 0" in visible(web.get(f"/projects/{pid}/report").text)
    assert [i.step.key for i in service.worklist(u["lee"], only=pid)] == ["review"]
    # 발행본에는 이 검사를 더하지 않는다
    _approve(service, u, pid)
    service.issue(u["park"], pid)
    _store_draft(service, pid, forget)
    assert service.report_view(kim, pid).qa.errors == []


def test_todo_counts_signatures_on_old_drafts(service: ProjectService) -> None:  # noqa: F811
    """r-report-7: 문장 id가 겹친 예전 초안에서도 할 일 목록이 검토 서명을 센다."""
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_approval_policy(u["admin"], ApprovalPolicy(reviews_required=2))

    def collide(data: dict[str, Any]) -> None:
        for sec in data["sections"]:
            if sec["id"] in ("rights", "market"):
                sec["sentences"][0]["id"] = "s8"

    _store_draft(service, pid, collide)
    assert service.pass_gate(u["lee"], pid, "review", all_ok()) == (1, 2)
    todo = service.project_todo(u["lee"], pid)
    assert todo.items == [] and "검토 승인 1/2" in todo.waiting[0]
    assert "(1/2)" in service.worklist(u["both"], only=pid)[0].step.label
