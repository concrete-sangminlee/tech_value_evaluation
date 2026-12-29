"""이전 판의 코드가 저장한 데이터를 시험 자료로 만든다 (모두 가상).

새 판이 이전 판의 진행 중인 평가를 그대로 열고 발행하는지 확인하려고(test_aa_upgrade.py),
**이전 판의 코드로 한 번 실행한 결과**(release_z.zip)를 저장소에 넣어 둔다. 새 판의 코드로 다시
만들면 시험의 뜻이 없어지므로, 다음 판의 자료는 다른 이름으로 더한다.

    git worktree add /tmp/prev <이전 판>
    PYTHONPATH=/tmp/prev/core/src:/tmp/prev/engine/src \
        python tests/fixtures/make_release_data.py /tmp/prev/engine/examples release_z.zip
"""

from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from tve_core.auth import User
from tve_core.demo import seed
from tve_core.quality import all_ok
from tve_core.service import ProjectService, Settings

EXAMPLES = {
    "ip_collateral": "ip_collateral_example.yaml",
    "tech_transfer": "tech_transfer_example.yaml",
    "in_kind_contribution": "in_kind_example.yaml",
}
STAGES = ("draft", "written", "reviewed", "approved", "issued")
CLAIMED = "2025년 국내 시장 규모는 1,250억 원이다."


def build(service: ProjectService, purpose: str, stage: str, inp: dict[str, Any]) -> str:
    ev, rv, ap = (service.get_user(n) for n in ("evaluator", "reviewer", "approver"))
    pid = service.create_project(ev, f"이전 판 {purpose} {stage}", date(2026, 12, 31), purpose)
    engagement = service.engagement(ev, pid).model_dump()
    engagement.update(
        client="가상 의뢰기업",
        client_request="이전 판 자료로 발행까지 되는지 확인",
        scope="가상 특허 제10-0000000호와 관련 노하우",
        method_rationale="거래사례가 부족하여 수익접근법을 주된 방법으로 적용함",
    )
    service.save_engagement(ev, pid, engagement)
    doc = service.upload(ev, pid, "시장자료.txt", f"시장 자료\n{CLAIMED}\n".encode())
    block = next(b for b in doc.blocks if CLAIMED in b.text)
    evidence = service.add_document_evidence(ev, pid, doc.id, block.index)
    service.set_input(ev, pid, inp)
    service.confirm_parameters(ev, pid)
    service.run_valuation(ev, pid)
    _, qa = service.build_report(ev, pid)
    if stage == "draft":
        return pid
    write(service, ev, pid, qa, evidence.id)
    if stage == "written":
        return pid
    service.pass_gate(rv, pid, "review", all_ok())
    if stage == "reviewed":
        return pid
    service.pass_gate(ap, pid, "approval")
    if stage == "issued":
        service.issue(ap, pid)
    return pid


def write(service: ProjectService, ev: User, pid: str, qa: Any, evidence: str) -> None:
    for issue in qa.errors:
        if issue.code == "EMPTY_SECTION" and issue.section_id:
            service.add_sentence(ev, pid, issue.section_id, "평가자가 검토하여 작성한 문장이다.")
    found = service.latest_report(ev, pid)
    assert found is not None
    sections = [s.id for s in found[1].sections if s.requires_evaluator]
    service.add_sentence(ev, pid, sections[0], CLAIMED, [evidence])
    for section in sections:
        service.approve_section(ev, pid, section)


def main(examples: str, out: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        service = ProjectService(
            Settings(
                database_url=f"sqlite:///{root / 'tve.db'}",
                blob_dir=str(root / "blobs"),
                secret_key="release-data",
                profile="A",
                mfa_required_roles=[],
            )
        )
        seed(service)
        index: dict[str, Any] = {}
        for purpose, name in EXAMPLES.items():
            inp = yaml.safe_load((Path(examples) / name).read_text(encoding="utf-8"))
            for stage in STAGES:
                pid = build(service, purpose, stage, inp)
                user = service.get_user("evaluator")
                latest = service.latest_valuation(user, pid)
                report = service.latest_report(user, pid)
                assert latest is not None and report is not None
                index[f"{purpose}/{stage}"] = {
                    "pid": pid,
                    "value": latest[2].concluded_value,
                    "input_hash": report[1].input_hash,
                    "qa_errors": len(service.report_view(user, pid).qa.errors),
                }
        (root / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1))
        service.db.engine.dispose()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for path in sorted(p for p in root.rglob("*") if p.is_file()):
                z.write(path, path.relative_to(root))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
