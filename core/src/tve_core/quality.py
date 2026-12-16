"""내부 품질관리 점검표 (Phase F2).

「기술평가 품질관리지침」(산업통상자원부 고시 제2016-113호)은 기술평가기관이 평가보고서를 내기 전에
내부 품질관리 활동을 하도록 한다. 기술가치평가 실무가이드(2021) <표 8>(pp.41~42)이 그 주요 항목을
기본원칙 준수, 평가요인 분석 적정성, 가치산정 합리성의 세 구분으로 요약한다. 검토자는 항목마다
적합·보완·해당 없음을 적고, 모두 적합이거나 해당 없음이어야 검토를 통과시킬 수 있다.

기관이 자체 점검표를 쓰면(가이드 p.42가 허용) 관리자가 글로 적어 바꿔 끼운다 (Phase G2).
"""

from __future__ import annotations

import hashlib
import json
import re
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


# 항목 옆에 보여 줄 자동 점검 참고 (web/quality_view.py). 점검표 글의 [자동:이름]과 대응한다.
HINTS = {
    "engagement": "기본사항",
    "required": "기재사항",
    "sources": "출처",
    "qa": "QA",
    "scores": "평점근거",
    "method": "평가방법",
    "revenue": "매출",
    "engine": "엔진경고",
    "similar": "유사사례",
}
HINT_KEYS = {label: key for key, label in HINTS.items()}

MAX_ITEMS = 60
MAX_GROUPS = 12
MAX_LABEL = 500
MAX_TEXT = 40_000
ITEM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$")
_ITEM_LINE = re.compile(r"^([^:：\s]+)\s*[:：]\s*(.+)$")
_HINT_SUFFIX = re.compile(r"\s*\[자동\s*[:：]\s*([^\]]+)\]\s*$")


class CheckItem(BaseModel):
    id: str
    group: str
    label: str
    hint: str | None = Field(default=None, description="자동 점검 참고 키 (HINTS)")


class Checklist(BaseModel):
    """품질관리 점검표. 기본은 실무가이드 <표 8>이고, 관리자가 기관 점검표로 바꿀 수 있다 (G2)."""

    name: str
    version: str = ""
    groups: dict[str, str]
    items: list[CheckItem]

    @property
    def title(self) -> str:
        return f"{self.name} ({self.version})" if self.version else self.name

    @property
    def ids(self) -> list[str]:
        return [i.id for i in self.items]

    def to_text(self) -> str:
        """관리자 화면 글상자 형식."""
        lines: list[str] = []
        group = None
        for item in self.items:
            if item.group != group:
                group = item.group
                if lines:
                    lines.append("")
                lines.append(f"# {self.groups[group]}")
            hint = f" [자동:{HINTS[item.hint]}]" if item.hint in HINTS else ""
            lines.append(f"{item.id}: {item.label}{hint}")
        return "\n".join(lines) + "\n"

    def sha256(self) -> str:
        return hashlib.sha256(
            json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()


def parse_checklist_text(text: str, name: str, version: str = "") -> Checklist:
    """관리자가 적은 점검표 글을 읽는다. 잘못된 곳은 줄 번호와 함께 알린다.

    `# 구분` 줄 다음에 `ID: 내용 [자동:참고]` 줄을 적는다. 빈 줄은 무시한다.
    """
    name = strip_control(name).strip()
    version = strip_control(version).strip()
    if not name:
        raise ValueError("점검표 이름을 적으세요")
    if len(name) > 100 or len(version) > 40:
        raise ValueError("점검표 이름은 100자, 판은 40자 이하로 적으세요")
    if len(text) > MAX_TEXT:
        raise ValueError(f"점검표는 {MAX_TEXT:,}자 이하로 적으세요")
    groups: dict[str, str] = {}
    items: list[CheckItem] = []
    errors: list[str] = []
    group: str | None = None
    for n, raw in enumerate(strip_control(text.replace("\r\n", "\n")).split("\n"), start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            title = line.lstrip("#").strip()
            if not title:
                errors.append(f"{n}번째 줄: 구분 이름이 비었습니다")
                continue
            group = f"g{len(groups) + 1}"
            groups[group] = title[:200]
            continue
        m = _ITEM_LINE.match(line)
        if m is None:
            errors.append(f"{n}번째 줄: 'ID: 내용' 형식이 아닙니다")
            continue
        item_id, label = m.group(1), m.group(2).strip()
        hint = None
        h = _HINT_SUFFIX.search(label)
        if h is not None:
            key = HINT_KEYS.get(h.group(1).strip())
            if key is None:
                errors.append(f"{n}번째 줄: 자동 참고는 {', '.join(HINT_KEYS)} 중 하나입니다")
                continue
            hint, label = key, label[: h.start()].strip()
        if group is None:
            errors.append(f"{n}번째 줄: 항목 앞에 '# 구분' 줄이 있어야 합니다")
        elif not ITEM_ID.match(item_id):
            errors.append(f"{n}번째 줄: ID는 영문·숫자·_·-로 16자 이하입니다 ({item_id[:20]})")
        elif any(i.id == item_id for i in items):
            errors.append(f"{n}번째 줄: ID가 겹칩니다 ({item_id})")
        elif not label or len(label) > MAX_LABEL:
            errors.append(f"{n}번째 줄: 내용은 1~{MAX_LABEL}자로 적으세요")
        else:
            items.append(CheckItem(id=item_id, group=group, label=label, hint=hint))
    if errors:
        raise ValueError("점검표 오류: " + "; ".join(errors[:10]))
    if not items:
        raise ValueError("점검표에 항목이 없습니다")
    if len(items) > MAX_ITEMS or len(groups) > MAX_GROUPS:
        raise ValueError(f"점검표는 항목 {MAX_ITEMS}개, 구분 {MAX_GROUPS}개 이하로 적으세요")
    used = {i.group for i in items}
    empty = [title for g, title in groups.items() if g not in used]
    if empty:
        raise ValueError(f"점검표 오류: 항목이 없는 구분이 있습니다 ({', '.join(empty)})")
    return Checklist(name=name, version=version, groups=groups, items=items)


DEFAULT_CHECKLIST = Checklist(
    name="실무가이드 <표 8> 품질관리 주요 항목",
    version="2021",
    groups={
        "basic": "기본원칙 준수",
        "factors": "평가요인 분석 적정성",
        "valuation": "가치산정 합리성",
    },
    items=[
        CheckItem(
            id="B1",
            group="basic",
            label="기본사항의 특정 (운영지침 제14조): 의뢰자, 대상기술, 평가의 목적, 기준시점, "
            "평가의 조건, 평가결과의 유형과 활용",
            hint="engagement",
        ),
        CheckItem(
            id="B2",
            group="basic",
            label="보고서 기재사항 (제71조): 일반사항(기준일·보고일, 목적·용도, 의뢰자 요구사항, "
            "평가결과·산출근거, 유효기간), 평가대상 설명, 분석 내용, 평가자의 자격",
            hint="required",
        ),
        CheckItem(id="B3", group="basic", label="자료의 출처 (제66조)", hint="sources"),
        CheckItem(
            id="B4",
            group="basic",
            label="보고서 필수 기재사항 누락 여부와 기본사항·형식",
            hint="qa",
        ),
        CheckItem(
            id="A1",
            group="factors",
            label="개별 평가요인(기술성·권리성·시장성·사업성) 분석의 필수 기재사항과 주요사항 설명",
        ),
        CheckItem(id="A2", group="factors", label="투입정보(증빙자료)와 분석 논리의 적정성"),
        CheckItem(
            id="A3", group="factors", label="개별 평가요인 분석 결과와 가치 산출 사이의 연계성"
        ),
        CheckItem(
            id="A4", group="factors", label="대상기술-제품-시장-산업(업종) 분석의 상호 연계성"
        ),
        CheckItem(
            id="A5",
            group="factors",
            label="영향요인(기술수명 영향요인, 기술사업화 위험프리미엄, 개별기술강도, "
            "조정계수 1·2) 평점과 평가요인 분석의견의 정합성",
            hint="similar",
        ),
        CheckItem(id="A6", group="factors", label="평가요소별 동일·유사 소항목 평점 사이의 일관성"),
        CheckItem(
            id="A7",
            group="factors",
            label="평가요소별 영향요인 소항목 평점의 근거 기재",
            hint="scores",
        ),
        CheckItem(
            id="V1",
            group="valuation",
            label="선택한 평가방법의 적정성 (제37조 시장접근법, 제38조 수익접근법, 제39조 "
            "원가접근법, 제40조 로열티공제법)",
            hint="method",
        ),
        CheckItem(id="V2", group="valuation", label="매출액의 적정성 (제43조)", hint="revenue"),
        CheckItem(id="V3", group="valuation", label="추정 재무정보의 적정성 (제42조)"),
        CheckItem(id="V4", group="valuation", label="재무정보의 일관성 (제45조)", hint="engine"),
        CheckItem(
            id="V5",
            group="valuation",
            label="기술가치평가 실무가이드와 기술평가기관 자체 매뉴얼 준수",
        ),
    ],
)
# 예전 이름 (기본 점검표)
GROUPS = DEFAULT_CHECKLIST.groups
CHECKLIST: tuple[CheckItem, ...] = tuple(DEFAULT_CHECKLIST.items)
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
    # 판정에 쓴 점검표. 점검표를 나중에 바꿔도 이 기록은 당시 항목으로 읽는다 (G2 전 기록은 기본)
    checklist: Checklist = Field(default_factory=lambda: DEFAULT_CHECKLIST)

    def counts(self) -> dict[str, int]:
        out = {v.value: 0 for v in Verdict}
        out["blank"] = 0
        for item in self.checklist.items:
            r = self.items.get(item.id)
            if r is None or r.verdict is None:
                out["blank"] += 1
            else:
                out[r.verdict.value] += 1
        return out

    def fixes(self) -> list[tuple[CheckItem, str]]:
        return [
            (item, self.items[item.id].note)
            for item in self.checklist.items
            if item.id in self.items and self.items[item.id].verdict == Verdict.FIX
        ]


def parse_checklist(
    data: Mapping[str, Any], checklist: Checklist = DEFAULT_CHECKLIST
) -> dict[str, ItemResult]:
    """{항목 ID: {verdict, note}}를 검증한다. 모르는 항목은 거부하고 의견의 제어 문자는 지운다."""
    unknown = sorted(set(data) - set(checklist.ids))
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


def problems_for_pass(
    items: Mapping[str, ItemResult], checklist: Checklist = DEFAULT_CHECKLIST
) -> list[str]:
    """검토를 통과시킬 수 없는 이유. 비어 있으면 통과할 수 있다."""
    out = []
    blank = [i for i in checklist.ids if items.get(i, ItemResult()).verdict is None]
    if blank:
        out.append(f"판정하지 않은 항목: {', '.join(blank)}")
    fixes = [i for i in checklist.ids if items.get(i, ItemResult()).verdict == Verdict.FIX]
    if fixes:
        out.append(f"보완 항목이 있습니다 ({', '.join(fixes)}): 반려하세요")
    return out


def all_ok(note: str = "", checklist: Checklist = DEFAULT_CHECKLIST) -> dict[str, dict[str, str]]:
    """모든 항목 적합 (시연·테스트용)."""
    return {i: {"verdict": Verdict.OK.value, "note": note} for i in checklist.ids}
