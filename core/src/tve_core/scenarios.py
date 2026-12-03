"""평가용 가상 시나리오 3건 (Phase C C4): 목적별 1건, 공개 정보 형식의 가상 자료.

    python -m tve_core.scenarios eval-scenarios/          # 문서와 cases.yaml 만들기
    python -m tve_core.agents.evaluate --config llm.yaml --cases eval-scenarios/cases.yaml

모든 회사·기술·수치는 가상이다. 문서의 숫자에서 기대 정답(엔진 입력 경로 → 값)을 계산하므로
에이전트가 자료를 정확히 읽었는지 채점할 수 있다. 실제 LLM 키를 넣은 뒤 백엔드별로 돌려
기준선을 기록한다 (docs/PHASE_C.md C4).
"""

from __future__ import annotations

import argparse
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Scenario:
    id: str
    purpose: str
    company: str
    technology: str
    revenue: tuple[float, float]  # (전전년, 직전 연도) 백만원
    cogs: tuple[float, float]
    sga: tuple[float, float]
    depreciation: tuple[float, float]
    description: tuple[str, ...]
    plan: tuple[str, ...]


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        "ip-battery",
        "ip_collateral",
        "가상에너지소재",
        "황화물계 고체전해질 저온 합성 공정",
        (950.0, 1200.0),
        (600.0, 744.0),
        (200.0, 240.0),
        (40.0, 48.0),
        (
            "본 기술은 황화물계 고체전해질을 400도 이하에서 합성하는 공정이다.",
            "기존 고온 공정 대비 에너지 사용량을 30% 줄이고 수율을 92%까지 높였다.",
            "관련 특허 2건이 등록되어 있으며 존속기간은 14년 남았다.",
        ),
        (
            "2027년부터 전고체 배터리 셀 제조사 2곳에 시제품을 공급할 계획이다.",
            "목표 시장 점유율은 2027년 3.5%에서 2031년 6%로 잡았다.",
        ),
    ),
    Scenario(
        "tt-diagnostics",
        "tech_transfer",
        "가상진단기술",
        "현장형 분자진단 등온증폭 키트",
        (2100.0, 2600.0),
        (1092.0, 1300.0),
        (630.0, 754.0),
        (84.0, 104.0),
        (
            "본 기술은 등온증폭 방식으로 30분 안에 감염병을 판별하는 현장형 진단 키트다.",
            "대학 연구실이 개발했으며 전용실시권 방식의 기술이전을 협의하고 있다.",
            "민감도 95%, 특이도 98%를 임상 시험에서 확인했다.",
        ),
        (
            "기술 도입 기업은 2027년 국내 출시 후 2029년 동남아 수출을 계획한다.",
            "정액기술료와 매출 대비 경상기술료를 함께 받는 구조를 검토한다.",
        ),
    ),
    Scenario(
        "ik-robotics",
        "in_kind_contribution",
        "가상정밀로봇",
        "협동로봇 관절 토크 센서리스 제어",
        (0.0, 480.0),
        (0.0, 312.0),
        (0.0, 120.0),
        (0.0, 24.0),
        (
            "본 기술은 별도 토크 센서 없이 모터 전류로 관절 토크를 추정하는 제어 기술이다.",
            "발명자가 보유한 특허를 신설 법인에 현물출자하는 방안을 검토하고 있다.",
        ),
        (
            "출자 대상 회사는 2026년 설립되어 첫해 매출 480백만원을 기록했다.",
            "현물출자 가액은 감정 결과의 보수적 하한 이내로 정할 예정이다.",
        ),
    ),
)


def _xlsx(s: Scenario) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "손익계산서"
    ws.append(["손익계산서"])
    ws.append(["(단위: 백만원)"])
    ws.append(["과목", "2026", "2025"])
    rev, cogs, sga, dep = s.revenue, s.cogs, s.sga, s.depreciation
    ws.append(["매출액", rev[1], rev[0]])
    ws.append(["매출원가", cogs[1], cogs[0]])
    ws.append(["판매비와관리비", sga[1], sga[0]])
    ws.append(["감가상각비", dep[1], dep[0]])
    ws.append(["영업이익", rev[1] - cogs[1] - sga[1], rev[0] - cogs[0] - sga[0]])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _docx(title: str, company: str, lines: tuple[str, ...]) -> bytes:
    import docx

    d = docx.Document()
    d.add_heading(title, level=1)
    d.add_paragraph(f"회사명: {company}")
    for line in lines:
        d.add_paragraph(line)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def expected_extraction(s: Scenario) -> dict[str, Any]:
    """재무제표에서 읽어야 할 값 (직전 연도 기준 비율)."""
    rev = s.revenue[1]
    return {
        "revenue.base_year_revenue": rev,
        "operating.cogs_ratio": round(s.cogs[1] / rev, 6),
        "operating.sga_ratio": round(s.sga[1] / rev, 6),
        "operating.depreciation_ratio": round(s.depreciation[1] / rev, 6),
    }


def build(out: Path) -> Path:
    """시나리오 문서와 케이스 파일을 만든다. 케이스 파일 경로를 돌려준다."""
    out.mkdir(parents=True, exist_ok=True)
    cases = []
    for s in SCENARIOS:
        d = out / s.id
        d.mkdir(exist_ok=True)
        (d / "재무제표.xlsx").write_bytes(_xlsx(s))
        (d / "기술설명서.docx").write_bytes(_docx("기술설명서", s.company, s.description))
        (d / "사업계획서.docx").write_bytes(_docx("사업계획서", s.company, s.plan))
        docs = [f"{s.id}/재무제표.xlsx", f"{s.id}/기술설명서.docx", f"{s.id}/사업계획서.docx"]
        cases.append(
            {
                "id": f"{s.id}-extraction",
                "input": {"agent": "extraction", "documents": docs},
                "expected": expected_extraction(s),
                "tags": [s.purpose, "extraction"],
            }
        )
    path = out / "cases.yaml"
    path.write_text(
        "# 가상 시나리오 (tve_core.scenarios로 생성). 모든 회사·수치는 가상이다.\n"
        + yaml.safe_dump({"cases": cases}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="평가용 가상 시나리오 만들기")
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    path = build(args.out)
    print(f"케이스 파일: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
