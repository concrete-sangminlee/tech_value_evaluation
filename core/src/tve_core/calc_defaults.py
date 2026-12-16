"""기관 계산 방식 기본값 (Phase Q4).

가이드가 산식을 정하지 않아 엔진이 고르게 한 방식(자문 질문지 A1·A3·A5·A6, A2 대표값)을
기관이 한 번 정해 두면, 평가자가 고르지 않은 칸에 기관 기본값이 들어간다. 값은 입력 초안에
그대로 적히므로 나중에 기관 기본값을 바꿔도 이미 만든 평가의 계산은 바뀌지 않는다.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class CalcDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market_adjustment: Literal["multiply", "add"] = Field(
        default="multiply", description="시장접근법 조정 방식"
    )
    market_aggregation: Literal["median", "mean"] = Field(
        default="median", description="시장접근법 대표값"
    )
    peers_weighting: Literal["recent", "simple"] = Field(
        default="recent", description="유사기업 연도별 평균 방식"
    )
    cost_obsolescence_order: Literal["parallel", "sequential"] = Field(
        default="parallel", description="원가접근법 진부화 차감 순서"
    )
    nwc_idle: Literal["release", "hold"] = Field(
        default="release", description="매출이 0인 기간의 운전자본"
    )

    def changed_fields(self, before: CalcDefaults) -> list[str]:
        return [k for k in type(self).model_fields if getattr(self, k) != getattr(before, k)]

    def fill(self, draft: dict[str, Any]) -> dict[str, Any]:
        """입력 초안에서 평가자가 고르지 않은 칸을 기관 기본값으로 채운다 (있는 블록만)."""
        market = draft.get("market")
        if isinstance(market, dict):
            market.setdefault("adjustment", self.market_adjustment)
            market.setdefault("aggregation", self.market_aggregation)
        cost = draft.get("cost")
        if isinstance(cost, dict):
            cost.setdefault("obsolescence_order", self.cost_obsolescence_order)
        operating = draft.get("operating")
        if isinstance(operating, dict):
            operating.setdefault("nwc_idle", self.nwc_idle)
            peers = operating.get("peers")
            if isinstance(peers, dict):
                peers.setdefault("weighting", self.peers_weighting)
        return draft


# 화면 선택지: (필드, 제목, ((값, 설명), …), 자문 질문지 번호)
CHOICES: tuple[tuple[str, str, tuple[tuple[str, str], ...], str], ...] = (
    (
        "market_adjustment",
        "시장접근법 조정 방식",
        (
            ("multiply", "비교 요소별 조정 비율의 곱"),
            ("add", "1 + Σ(조정 비율 − 1), 증감률의 합"),
        ),
        "A1",
    ),
    (
        "market_aggregation",
        "시장접근법 대표값",
        (("median", "채택 사례 조정가액의 중앙값"), ("mean", "채택 사례 조정가액의 산술평균")),
        "A2",
    ),
    (
        "peers_weighting",
        "유사기업 연도별 평균",
        (("recent", "최근 연도 가중평균 (오래된 해부터 1, 2, 3 …)"), ("simple", "단순평균")),
        "A3",
    ),
    (
        "cost_obsolescence_order",
        "원가접근법 진부화 차감",
        (
            ("parallel", "두 진부화를 모두 원가 기준으로 계산해 함께 뺀다"),
            ("sequential", "기능적 진부화를 먼저 빼고 남은 금액에 경제적 진부화 적용"),
        ),
        "A5",
    ),
    (
        "nwc_idle",
        "매출이 없는 해(준비기간)의 운전자본",
        (
            ("release", "매출 × 비율대로 0이 되어 환입, 매출이 생기면 다시 투입"),
            ("hold", "직전 잔액 유지, 매출이 생기는 해에 차이만 투입"),
        ),
        "A6",
    ),
)
