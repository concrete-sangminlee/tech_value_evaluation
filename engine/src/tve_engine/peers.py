"""유사기업 재무정보 활용 (2021 실무가이드 p.80 ③, 「기술평가기준 운영지침」 제44조).

대상기술 제품과 같거나 비슷한 제품을 사업화하는 3~5개 유사기업의 재무정보로 비용 비율을 정한다.
연도별로 기업 평균을 낸 뒤, 최근 연도에 큰 가중치를 두어 평균한다 (가이드 사례 p.176
"유사기업 6개사의 최근 3개년 … 최근년도에 가중치를 둔 가중평균"). 가중치 1, 2, 3 …은 엔진이
정한 방식이다.
"""

from __future__ import annotations

import statistics

from .models import PeerAverage, PeerInput, PeerResult, ValuationInput
from .trace import Recorder

LABELS = {"cogs_ratio": "매출원가율", "sga_ratio": "판관비율"}
MIN_PEERS, MAX_PEERS = 3, 5


def peer_average(inp: PeerInput, key: str, rec: Recorder) -> PeerAverage | None:
    by_year: dict[int, list[float]] = {}
    for company in inp.companies:
        for y in company.years:
            v = getattr(y, key)
            if v is not None:
                by_year.setdefault(y.year, []).append(v)
    if not by_year:
        return None
    years = sorted(by_year)
    means = [statistics.fmean(by_year[y]) for y in years]
    weights = list(range(1, len(years) + 1)) if inp.weighting == "recent" else [1] * len(years)
    value = sum(m * w for m, w in zip(means, weights, strict=True)) / sum(weights)
    counted = {c.name for c in inp.companies for y in c.years if getattr(y, key) is not None}
    label = LABELS[key]
    detail = ", ".join(f"{y} {m:.2%}×{w}" for y, m, w in zip(years, means, weights, strict=True))
    rec.step(
        f"peers.{key}",
        f"유사기업 평균 {label}",
        value,
        "비율",
        formula=(
            "연도별 기업 평균의 "
            + ("최근 연도 가중평균" if inp.weighting == "recent" else "단순평균")
            + f" ({detail})"
        ),
        source=", ".join(sorted(counted)),
    )
    return PeerAverage(
        key=key,
        label=label,
        value=value,
        years=years,
        companies=len(counted),
        applied=key in inp.apply,
    )


def apply_peers(inp: ValuationInput, rec: Recorder) -> tuple[ValuationInput, PeerResult | None]:
    """유사기업 평균을 계산하고, apply 항목은 평가 비율로 넣은 입력을 돌려준다."""
    peers = inp.operating.peers
    if peers is None:
        return inp, None
    rec.assume(f"peers.{peers.weighting}")
    n = len(peers.companies)
    if n < MIN_PEERS:
        rec.warn(
            f"유사기업이 {n}개사입니다. 가이드는 3~5개 유사기업의 재무정보 활용을 권합니다 (p.80)"
        )
    if not (peers.rationale or "").strip():
        rec.warn("유사기업 선정 기준과 활용 사유(operating.peers.rationale)를 적으세요")
    missing = [c.name for c in peers.companies if not (c.source or "").strip()]
    if missing:
        rec.warn(f"유사기업 재무정보 출처가 없습니다: {', '.join(missing)}")
    averages = [a for a in (peer_average(peers, k, rec) for k in LABELS) if a is not None]
    update = {a.key: a.value for a in averages if a.applied}
    if update:
        # 적용한 뒤에는 일반 입력과 같아지도록 apply를 비운다 (시나리오 재검증·엑셀용)
        resolved_peers = peers.model_copy(update={"apply": []})
        operating = inp.operating.model_copy(update={**update, "peers": resolved_peers})
        inp = inp.model_copy(update={"operating": operating})
    result = PeerResult(
        weighting=peers.weighting,
        companies=[c.name for c in peers.companies],
        averages=averages,
    )
    return inp, result
