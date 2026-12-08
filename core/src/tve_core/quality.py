"""내부 품질관리 점검표 (Phase F2).

「기술평가 품질관리지침」(산업통상자원부 고시 제2016-113호)은 기술평가기관이 평가보고서를 내기 전에
내부 품질관리 활동을 하도록 한다. 기술가치평가 실무가이드(2021) <표 8>(pp.41~42)이 그 주요 항목을
기본원칙 준수, 평가요인 분석 적정성, 가치산정 합리성의 세 구분으로 요약한다. 검토자는 항목마다
적합·보완·해당 없음을 적고, 모두 적합이거나 해당 없음이어야 검토를 통과시킬 수 있다.

기관이 자체 점검표를 쓰면(가이드 p.42가 허용) 이 목록을 바꿔 끼운다.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

from .reports.models import strip_control

MAX_NOTE = 1000


class Verdict(StrEnum):
    OK = "ok"
    FIX = "fix"
    NA = "na"

    @property
    def label(self) -> str:
        return {"ok": "적합", "fix": "보완", "na": "해당 없음"}[self.value]


class CheckItem(BaseModel):
    id: str
    group: str
    label: str


GROUPS = {
    "basic": "기본원칙 준수",
    "factors": "평가요인 분석 적정성",
    "valuation": "가치산정 합리성",
}

CHECKLIST: tuple[CheckItem, ...] = (
    CheckItem(
        id="B1",
        group="basic",
        label="기본사항의 특정 (운영지침 제14조): 의뢰자, 대상기술, 평가의 목적, 기준시점, "
        "평가의 조건, 평가결과의 유형과 활용",
    ),
    CheckItem(
        id="B2",
        group="basic",
        label="보고서 기재사항 (제71조): 일반사항(기준일·보고일, 목적·용도, 의뢰자 요구사항, "
        "평가결과·산출근거, 유효기간), 평가대상 설명, 분석 내용, 평가자의 자격",
    ),
    CheckItem(id="B3", group="basic", label="자료의 출처 (제66조)"),
    CheckItem(id="B4", group="basic", label="보고서 필수 기재사항 누락 여부와 기본사항·형식"),
    CheckItem(
        id="A1",
        group="factors",
        label="개별 평가요인(기술성·권리성·시장성·사업성) 분석의 필수 기재사항과 주요사항 설명",
    ),
    CheckItem(id="A2", group="factors", label="투입정보(증빙자료)와 분석 논리의 적정성"),
    CheckItem(id="A3", group="factors", label="개별 평가요인 분석 결과와 가치 산출 사이의 연계성"),
    CheckItem(id="A4", group="factors", label="대상기술-제품-시장-산업(업종) 분석의 상호 연계성"),
    CheckItem(
        id="A5",
        group="factors",
        label="영향요인(기술수명 영향요인, 기술사업화 위험프리미엄, 개별기술강도, 조정계수 1·2) "
        "평점과 평가요인 분석의견의 정합성",
    ),
    CheckItem(id="A6", group="factors", label="평가요소별 동일·유사 소항목 평점 사이의 일관성"),
    CheckItem(id="A7", group="factors", label="평가요소별 영향요인 소항목 평점의 근거 기재"),
    CheckItem(
        id="V1",
        group="valuation",
        label="선택한 평가방법의 적정성 (제37조 시장접근법, 제38조 수익접근법, 제39조 "
        "원가접근법, 제40조 로열티공제법)",
    ),
    CheckItem(id="V2", group="valuation", label="매출액의 적정성 (제43조)"),
    CheckItem(id="V3", group="valuation", label="추정 재무정보의 적정성 (제42조)"),
    CheckItem(id="V4", group="valuation", label="재무정보의 일관성 (제45조)"),
    CheckItem(
        id="V5", group="valuation", label="기술가치평가 실무가이드와 기술평가기관 자체 매뉴얼 준수"
    ),
)
ITEMS = {item.id: item for item in CHECKLIST}


class ItemResult(BaseModel):
    verdict: Verdict | None = None
    note: str = ""


class QualityReview(BaseModel):
    """검토자가 적은 점검표. 어느 보고서 내용에 대한 판정인지 해시로 묶는다."""

    items: dict[str, ItemResult] = Field(default_factory=dict)
    by: str
    at: datetime
    report_sha256: str
    outcome: Literal["passed", "returned"]

    def counts(self) -> dict[str, int]:
        out = {v.value: 0 for v in Verdict}
        out["blank"] = 0
        for item in CHECKLIST:
            r = self.items.get(item.id)
            if r is None or r.verdict is None:
                out["blank"] += 1
            else:
                out[r.verdict.value] += 1
        return out

    def fixes(self) -> list[tuple[CheckItem, str]]:
        return [
            (item, self.items[item.id].note)
            for item in CHECKLIST
            if item.id in self.items and self.items[item.id].verdict == Verdict.FIX
        ]


def parse_checklist(data: Mapping[str, Any]) -> dict[str, ItemResult]:
    """{항목 ID: {verdict, note}}를 검증한다. 모르는 항목은 거부하고 의견의 제어 문자는 지운다."""
    unknown = sorted(set(data) - set(ITEMS))
    if unknown:
        raise ValueError(f"점검표에 없는 항목입니다: {unknown}")
    out: dict[str, ItemResult] = {}
    for item_id, raw in data.items():
        raw = raw if isinstance(raw, Mapping) else {"verdict": raw}
        verdict = raw.get("verdict") or None
        try:
            v = Verdict(verdict) if verdict is not None else None
        except ValueError:
            raise ValueError(f"{item_id}: 판정은 적합·보완·해당 없음 중 하나입니다") from None
        note = strip_control(str(raw.get("note") or "")).strip()
        if len(note) > MAX_NOTE:
            raise ValueError(f"{item_id}: 의견은 {MAX_NOTE}자 이하로 적으세요")
        out[item_id] = ItemResult(verdict=v, note=note)
    return out


def problems_for_pass(items: Mapping[str, ItemResult]) -> list[str]:
    """검토를 통과시킬 수 없는 이유. 비어 있으면 통과할 수 있다."""
    out = []
    blank = [i.id for i in CHECKLIST if items.get(i.id, ItemResult()).verdict is None]
    if blank:
        out.append(f"판정하지 않은 항목: {', '.join(blank)}")
    fixes = [i.id for i in CHECKLIST if items.get(i.id, ItemResult()).verdict == Verdict.FIX]
    if fixes:
        out.append(f"보완 항목이 있습니다 ({', '.join(fixes)}): 반려하세요")
    return out


def all_ok(note: str = "") -> dict[str, dict[str, str]]:
    """모든 항목 적합 (시연·테스트용)."""
    return {item.id: {"verdict": Verdict.OK.value, "note": note} for item in CHECKLIST}
