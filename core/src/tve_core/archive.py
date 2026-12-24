"""기관 안의 과거 평가 검색 (Phase D D4).

평가자가 비슷한 기술·업종의 이전 평가에서 어떤 가정(수명·할인율·기여도·로열티율)을 썼는지
찾아보게 한다. 검색 대상은 검색하는 사람이 볼 수 있는 프로젝트뿐이다 (참여자이거나 검토·승인·
감사·관리 역할). 프로젝트 수는 기관당 수백~수천 건이라 요청마다 메모리에서 점수를 매긴다.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel
from tve_engine.money import format_money

from .search import tokenize

METHOD_LABELS = {
    "income": "기술요소법",
    "royalty": "로열티공제법",
    "rnpv": "rNPV",
    "cost": "원가접근법",
    "market": "시장접근법",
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


class MarketCaseRef(BaseModel):
    """과거 평가에 쓴 거래사례 (시장접근법 후보)."""

    name: str
    price: float
    year: int | None = None
    source: str | None = None
    adopted: bool = True


class PeerRef(BaseModel):
    """과거 평가에 쓴 유사기업 (재무정보 후보)."""

    name: str
    source: str | None = None
    years: list[int] = []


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
    currency_unit: str | None = None
    market_cases: list[MarketCaseRef] = []
    peers: list[PeerRef] = []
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
        m for m in ("royalty", "rnpv", "cost", "market") if isinstance(draft.get(m), dict)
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
        currency_unit=_get(draft, "meta.currency_unit"),
        market_cases=_market_cases(draft),
        peers=_peers(draft),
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


# ---- 유사 평가 추천 (Phase J J2) ----

SIMILAR_LIMIT = 5
MIN_RANGE_CASES = 3  # 범위 판정에 필요한 최소 사례 수

# 비교할 가정: (항목, 이름, 표시 형식) — 비율은 % 로 보인다
ASSUMPTIONS: list[tuple[str, str, str]] = [
    ("economic_life", "경제적 수명", "years"),
    ("discount_rate", "할인율", "rate"),
    ("contribution", "기술기여도", "rate"),
    ("royalty_rate", "로열티율", "rate"),
]


def _market_cases(draft: dict[str, Any]) -> list[MarketCaseRef]:
    out = []
    for c in _get(draft, "market.comparables") or []:
        if isinstance(c, dict) and c.get("name") and isinstance(c.get("price"), int | float):
            out.append(
                MarketCaseRef(
                    name=str(c["name"]),
                    price=float(c["price"]),
                    year=c.get("year") if isinstance(c.get("year"), int) else None,
                    source=c.get("source"),
                    adopted=c.get("adopted", True) is not False,
                )
            )
    return out


def _peers(draft: dict[str, Any]) -> list[PeerRef]:
    out = []
    for c in _get(draft, "operating.peers.companies") or []:
        if isinstance(c, dict) and c.get("name"):
            years = sorted(
                y["year"]
                for y in c.get("years") or []
                if isinstance(y, dict) and isinstance(y.get("year"), int)
            )
            out.append(PeerRef(name=str(c["name"]), source=c.get("source"), years=years))
    return out


class Candidate(BaseModel):
    """유사 평가에서 모은 후보: 같은 이름은 한 번만, 쓴 평가 수가 많은 순."""

    name: str
    used: int
    projects: list[tuple[str, str]]  # (project_id, 평가명)
    detail: str = ""


def candidates(cases: list[SimilarCase]) -> tuple[list[Candidate], list[Candidate]]:
    """유사 평가에서 쓴 거래사례·유사기업 후보 (Phase P). 자동 채택은 하지 않는다."""
    market: dict[str, Candidate] = {}
    peers: dict[str, Candidate] = {}
    for c in cases:
        e = c.entry
        unit = e.currency_unit or ""
        for m in e.market_cases:
            if not m.adopted:
                continue
            year = f"{m.year}년 · " if m.year else ""
            src = f" · {m.source}" if m.source else ""
            cand = market.setdefault(m.name, Candidate(name=m.name, used=0, projects=[], detail=""))
            cand.used += 1
            cand.projects.append((e.project_id, e.name))
            cand.detail = (
                cand.detail or f"{year}거래금액 {format_money(m.price, unit)} {unit}{src}".strip()
            )
        for p in e.peers:
            cand = peers.setdefault(p.name, Candidate(name=p.name, used=0, projects=[]))
            cand.used += 1
            cand.projects.append((e.project_id, e.name))
            cand.detail = cand.detail or (p.source or "")
    return _by_use(market), _by_use(peers)


def _by_use(found: dict[str, Candidate]) -> list[Candidate]:
    return sorted(found.values(), key=lambda x: (-x.used, x.name))


class SimilarCase(BaseModel):
    entry: ArchiveEntry
    score: float
    reasons: list[str]


class AssumptionRange(BaseModel):
    key: str
    label: str
    unit: str  # years | rate
    current: float | None
    low: float | None = None
    median: float | None = None
    high: float | None = None
    cases: int = 0
    status: Literal["inside", "outside", "few", "none"] = "none"


def _norm_code(code: str) -> str:
    """공백을 지우고 앞쪽 영문·숫자만 남긴다 ('C28 (예시)' → 'C28', 'H01M 10/05' → 'H01M10')."""
    m = re.match(r"[A-Z0-9]+", "".join(code.upper().split()))
    return m.group(0) if m else ""


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(_norm_code(a), _norm_code(b), strict=False):
        if x != y:
            break
        n += 1
    return n


def _code_score(
    mine: list[str], theirs: list[str], levels: list[tuple[int, float, str]]
) -> tuple[float, str]:
    """두 코드 목록에서 가장 많이 겹치는 앞부분 길이로 점수를 매긴다."""
    best, label = 0.0, ""
    for a in mine:
        for b in theirs:
            common = _common_prefix(a, b)
            for length, score, name in levels:
                if common >= length and score > best:
                    best, label = score, f"{name} ({_norm_code(b)[:length]})"
                    break
    return best, label


# IPC: 소분류(A61K) 4자, 대분류(A61) 3자 · KSIC: 소분류(C211) 4자, 중분류(C21) 3자
IPC_LEVELS = [(4, 3.0, "IPC 같은 소분류"), (3, 1.5, "IPC 같은 대분류")]
INDUSTRY_LEVELS = [(4, 2.0, "업종 같은 소분류"), (3, 1.0, "업종 같은 중분류")]


def _name_score(a: str, b: str) -> float:
    """평가명 음절 2-gram 겹침 (Dice 계수)."""
    ta, tb = set(tokenize(a)), set(tokenize(b))
    if not ta or not tb:
        return 0.0
    return 2 * len(ta & tb) / (len(ta) + len(tb))


def similar(
    target: ArchiveEntry,
    entries: list[ArchiveEntry],
    exclude: set[str] | None = None,
    limit: int = SIMILAR_LIMIT,
) -> list[SimilarCase]:
    """기술 분류(IPC)·업종·평가명이 비슷하고 산정 결과가 있는 다른 평가를 고른다.

    평가 목적이 같으면 가점만 준다 (목적만 같은 건은 고르지 않는다).
    """
    skip = (exclude or set()) | {target.project_id}
    cases = []
    for e in entries:
        if e.project_id in skip or e.tech_value is None:
            continue
        reasons = []
        ipc, why = _code_score(target.ipc, e.ipc, IPC_LEVELS)
        if why:
            reasons.append(why)
        industry, why = _code_score(target.industries, e.industries, INDUSTRY_LEVELS)
        if why:
            reasons.append(why)
        name = _name_score(target.name, e.name)
        if name >= 0.3:
            reasons.append("평가명 유사")
        else:
            name = 0.0
        score = ipc + industry + 2 * name
        if score <= 0:
            continue
        if e.purpose == target.purpose:
            score += 0.5
            reasons.append("같은 평가 목적")
        cases.append(SimilarCase(entry=e, score=round(score, 3), reasons=reasons))
    cases.sort(key=lambda c: (-c.score, -c.entry.valuation_date.toordinal(), c.entry.project_id))
    return cases[:limit]


def _median(values: list[float]) -> float:
    v = sorted(values)
    mid = len(v) // 2
    return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2


def ranges(target: ArchiveEntry, cases: list[SimilarCase]) -> list[AssumptionRange]:
    """이번 평가의 가정이 유사 사례 범위(최소~최대) 안에 있는지.

    사례가 3건 미만이면 판정하지 않는다.
    """
    out = []
    for key, label, unit in ASSUMPTIONS:
        current = getattr(target, key)
        values = [v for c in cases if (v := getattr(c.entry, key)) is not None]
        r = AssumptionRange(key=key, label=label, unit=unit, current=current, cases=len(values))
        if values:
            low, high = min(values), max(values)
            r.low, r.median, r.high = low, _median(values), high
            if current is not None and len(values) >= MIN_RANGE_CASES:
                r.status = "inside" if low - 1e-9 <= current <= high + 1e-9 else "outside"
            elif current is not None:
                r.status = "few"
        out.append(r)
    return out
