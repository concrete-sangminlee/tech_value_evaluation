"""로컬 시연용 데이터: 계정 4개와 예시 평가 1건 (LLM 없이 가치 산정·보고서까지).

    export TVE_DATABASE_URL=sqlite:///./demo/tve.db TVE_BLOB_DIR=./demo/blobs
    python -m tve_core.demo
    uvicorn tve_core.web.app:create_app --factory

시연 계정의 비밀번호는 고정값이므로 시연 환경에서만 쓴다. 관리자 2단계 인증 없이 시연하려면
서버를 TVE_MFA_REQUIRED_ROLES= (빈 값)으로 띄운다.
"""

from __future__ import annotations

import io
from datetime import date, datetime
from importlib import resources
from typing import Any

import yaml

from .auth import Role
from .institution import InstitutionProfile, Qualification
from .pilot import KST
from .service import ProjectService, Settings

DEMO_PASSWORD = "demo-password-1"
USERS = [
    ("admin", "관리자", [Role.ADMIN, Role.AUDITOR]),
    ("evaluator", "김평가", [Role.EVALUATOR]),
    ("reviewer", "이검토", [Role.REVIEWER]),
    ("approver", "박승인", [Role.APPROVER]),
]


def _docx(title: str, paragraphs: list[str]) -> bytes:
    import docx

    d = docx.Document()
    d.add_heading(title, level=1)
    for p in paragraphs:
        d.add_paragraph(p)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _xlsx(rows: list[list[Any]]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "손익계산서"
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def example_input() -> dict[str, Any]:
    text = (resources.files("tve_core") / "demo_input.yaml").read_text(encoding="utf-8")
    data: dict[str, Any] = yaml.safe_load(text)
    return data


def seed(service: ProjectService) -> str:
    admin = None
    # 시연 계정은 첫 로그인 비밀번호 변경을 요구하지 않는다
    service.settings = service.settings.model_copy(update={"force_password_change": False})
    for username, name, roles in USERS:
        user = service.create_user(username, name, DEMO_PASSWORD, roles, by=admin)
        admin = admin or user
    assert admin is not None
    # 가상 기관: 세 목적을 모두 시연할 수 있게 자격을 등록한다 (실제 기관은 관리자 화면에서 등록)
    service.set_institution(
        admin,
        InstitutionProfile(
            name="가상기술평가원 (시연)",
            head="가상 원장 (시연)",
            qualifications=[Qualification.TECH_TRANSFER_ACT, Qualification.INVENTION_ACT],
            designation="시연용 가상 지정",
        ),
    )
    evaluator = service.get_user("evaluator")
    service.set_qualification(evaluator, "기술가치평가사 (시연용 가상 경력), 기술평가 경력 7년")
    pid = service.create_project(evaluator, "예시: 가상 소재 기술 IP 담보 평가", date(2026, 12, 31))
    engagement = service.engagement(evaluator, pid).model_dump()
    engagement.update(
        client="가상소재 주식회사 (시연)",
        client_request="협약은행 IP 담보대출 심사용 기술가치 산정",
        scope="황화물계 고체전해질 저온 합성 공정 특허 (시연용 가상 특허) 및 관련 공정 노하우",
        method_rationale=(
            "대상 기술의 거래사례를 찾기 어려워 시장접근법은 적용하지 않고, 사업계획과 재무 "
            "자료로 현금흐름을 추정할 수 있어 수익접근법(기술요소법)을 적용함"
        ),
    )
    service.save_engagement(evaluator, pid, engagement)
    service.upload(
        evaluator,
        pid,
        "재무제표.xlsx",
        _xlsx(
            [
                ["손익계산서"],
                ["(단위: 백만원)"],
                ["과목", "2026", "2025"],
                ["매출액", 1200, 950],
                ["매출원가", 744, 600],
                ["판매비와관리비", 240, 200],
                ["감가상각비", 48, 40],
                ["영업이익", 216, 150],
            ]
        ),
    )
    service.upload(
        evaluator,
        pid,
        "기술설명서.docx",
        _docx(
            "기술설명서",
            [
                "회사명: 가상소재",
                "본 기술은 황화물계 고체전해질을 400도 이하 저온에서 합성하는 공정이다.",
                "기존 고온 공정 대비 에너지 사용량을 30% 줄인다.",
            ],
        ),
    )
    service.set_input(evaluator, pid, example_input())
    service.confirm_parameters(evaluator, pid)
    service.run_valuation(evaluator, pid)
    service.build_report(evaluator, pid)
    # 파일럿 측정 예시 (H2): 작업 시간과 기존 방식 예상 시간 (가상 값)
    today = datetime.now(KST).date()
    service.add_time(evaluator, pid, today, 50, "documents", "제출 자료 확인 (시연용)")
    service.add_time(evaluator, pid, today, 40, "inputs", "재무 수치·가정 입력 (시연용)")
    service.set_time_baseline(evaluator, pid, 6)
    return pid


def main() -> int:
    service = ProjectService(Settings.from_env())
    if service.has_users():
        print("이미 데이터가 있습니다. 빈 데이터베이스에서 실행하세요")
        return 1
    pid = seed(service)
    print(f"시연 프로젝트: {pid}")
    print(f"계정: {', '.join(u for u, _, _ in USERS)} / 비밀번호 {DEMO_PASSWORD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
