"""기관 안의 과거 평가 검색 (Phase D D4).

평가자가 비슷한 기술·업종의 이전 평가에서 어떤 가정(수명·할인율·기여도·로열티율)을 썼는지
찾아보게 한다. 검색 대상은 검색하는 사람이 볼 수 있는 프로젝트뿐이다 (참여자이거나 검토·승인·
감사·관리 역할). 프로젝트 수는 기관당 수백~수천 건이라 요청마다 메모리에서 점수를 매긴다.
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import date
from typing import Any

from pydantic import BaseModel

from .search import tokenize

METHOD_LABELS = {
    "income": "기술요소법",
    "royalty": "로열티공제법",
    "rnpv": "rNPV",
    "cost": "원가접근법",
}


class ArchiveQuery(BaseModel):
    text: str = ""
    purpose: str | None = None
    method: str | None = None  # METHOD_LABELS 키
    ipc: str | None = None  # 앞부분 일치 (예: A61K)
    industry: str | None = None  # 앞부분 일치 (예: C21)
    date_from: date | None = None
    date_to: date | None = None
    limit: int = 50


class ArchiveEntry(BaseModel):
    project_id: str
    name: str
    purpose: str
    valuation_date: date
    created_by: str
    methods: list[str]
    ipc: list[str]
    industries: list[str]
    tech_value: float | None = None
    concluded_value: float | None = None
    economic_life: float | None = None
    discount_rate: float | None = None
    contribution: float | None = None
    royalty_rate: float | None = None
    report_status: str | None = None
    text: str = ""  # 검색용 본문 (보고서 문장·결과 요약)


class ArchiveHit(BaseModel):
    entry: ArchiveEntry
    score: float
    snippet: str = ""


def _get(data: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)
    return data


def entry_from(
    row: Any, draft: dict[str, Any], result: dict[str, Any] | None, report: dict[str, Any] | None
) -> ArchiveEntry:
    """프로젝트 행, 입력(확정본 우선), 마지막 산정 결과·보고서 초안으로 색인 항목을 만든다."""
    methods = ["income"] + [
        m for m in ("royalty", "rnpv", "cost") if isinstance(draft.get(m), dict)
    ]
    ipc = [str(v) for v in (_get(draft, "economic_life.tct.ipc"),) if v]
    industries = [
        str(v)
        for v in (
            _get(draft, "contribution.industry_factor.industry_code"),
            _get(draft, "royalty.base_rate.industry.industry_code"),
        )
        if v
    ]
    text_parts = [row.name]
    if report:
        for section in report.get("sections", []):
            text_parts.append(str(section.get("title", "")))
            for sentence in section.get("sentences", []):
                text_parts.append(str(sentence.get("text", "")))
    entry = ArchiveEntry(
        project_id=row.id,
        name=row.name,
        purpose=row.purpose,
        valuation_date=row.valuation_date,
        created_by=row.created_by,
        methods=methods,
        ipc=ipc,
        industries=sorted(set(industries)),
        report_status=report.get("status") if report else None,
        text="\n".join(t for t in text_parts if t),
    )
    if result:
        entry.tech_value = result.get("tech_value")
        entry.concluded_value = (result.get("conclusion") or {}).get("value", entry.tech_value)
        entry.economic_life = _get(result, "economic_life.years")
        entry.discount_rate = _get(result, "discount_rate.rate")
        entry.contribution = _get(result, "contribution.value")
        entry.royalty_rate = _get(result, "royalty.final_rate")
    return entry


def _matches(e: ArchiveEntry, q: ArchiveQuery) -> bool:
    if q.purpose and e.purpose != q.purpose:
        return False
    if q.method and q.method not in e.methods:
        return False
    if q.ipc and not any(i.upper().startswith(q.ipc.upper().strip()) for i in e.ipc):
        return False
    if q.industry and not any(
        i.upper().startswith(q.industry.upper().strip()) for i in e.industries
    ):
        return False
    if q.date_from and e.valuation_date < q.date_from:
        return False
    return not (q.date_to and e.valuation_date > q.date_to)


def _snippet(text: str, terms: set[str], width: int = 80) -> str:
    for line in text.splitlines()[1:]:  # 첫 줄은 평가명
        if terms & set(tokenize(line)):
            return line if len(line) <= width else line[: width - 1] + "…"
    return ""


def search(entries: list[ArchiveEntry], q: ArchiveQuery) -> list[ArchiveHit]:
    """필터 후 BM25(음절 2-gram)로 정렬한다. 검색어가 없으면 평가기준일 최신순."""
    pool = [e for e in entries if _matches(e, q)]
    terms = tokenize(q.text)
    if not terms:
        pool.sort(key=lambda e: (e.valuation_date, e.project_id), reverse=True)
        return [ArchiveHit(entry=e, score=0.0) for e in pool[: q.limit]]
    docs = [Counter(tokenize(e.text)) for e in pool]
    n = len(docs)
    avg = sum(sum(d.values()) for d in docs) / n if n else 0.0
    df = Counter(t for d in docs for t in set(d))
    k1, b = 1.5, 0.75
    hits = []
    for e, d in zip(pool, docs, strict=True):
        length = sum(d.values())
        score = 0.0
        for t in set(terms):
            tf = d.get(t, 0)
            if not tf:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / (avg or 1)))
        if score > 0:
            hits.append(ArchiveHit(entry=e, score=score, snippet=_snippet(e.text, set(terms))))
    hits.sort(key=lambda h: (-h.score, h.entry.project_id))
    return hits[: q.limit]
