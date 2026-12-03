"""평가표(점수 항목)와 점수 기반 산식. 2021 「기술가치평가 실무가이드」 원문 기준.

항목 목록은 엔진 검증·워크벤치 입력 화면·보고서가 함께 쓰는 단일 출처다.
기관이 자체 평가표를 쓰면 항목 수·가중치를 입력에서 바꿀 수 있다 (가이드도 허용).
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    name: str
    group: str
    weight: float = 1.0
    help: str = ""


# 표 17: 기술수명 영향요인 평가표 (모델 Ⅱ), 1~5점, 가중치 합 41 (p.71)
LIFE_FACTORS: tuple[Item, ...] = (
    Item("우월성", "기술/권리 요인", 7),
    Item("기술경쟁강도", "기술/권리 요인", 4),
    Item("대체가능성", "기술/권리 요인", 5),
    Item("모방난이도", "기술/권리 요인", 3),
    Item("권리보호강도", "기술/권리 요인", 3),
    Item("시장진입 가능성", "시장/사업 요인", 4),
    Item("시장경쟁강도", "시장/사업 요인", 4),
    Item("시장경쟁의 변화", "시장/사업 요인", 4),
    Item("신제품 출현가능성", "시장/사업 요인", 3),
    Item("예상 시장점유율", "시장/사업 요인", 4),
)

# 표 29: 개별기술강도 평가항목, 1~5점, 합계 ÷ 100 (pp.111~112)
TECH_STRENGTH_TECHNICAL: tuple[Item, ...] = tuple(
    Item(n, "기술성")
    for n in (
        "혁신성",
        "차별성",
        "대체가능성",
        "활용성",
        "파급성",
        "진부화가능성",
        "모방난이도",
        "권리보호강도",
        "권리안정성",
        "침해발견 및 입증 용이성",
    )
)
TECH_STRENGTH_BUSINESS: tuple[Item, ...] = tuple(
    Item(n, "사업성")
    for n in (
        "시장진입 가능성",
        "수요민감도",
        "예상 시장점유율",
        "사업화 준비기간",
        "사업화 소요자본",
        "생산용이성",
        "경제적수명",
        "매출 성장추세",
        "수익성",
        "파생적 매출",
    )
)

# 표 24: 기술사업화 위험프리미엄 평가항목, 1~5점(5 = 매우 우수), 합계 10~50 (p.101)
TECH_RISK_ITEMS: tuple[Item, ...] = (
    Item("차별성", "기술 및 권리위험"),
    Item("기술경쟁강도", "기술 및 권리위험"),
    Item("기술사업화 환경", "기술 및 권리위험", help="기술 완성도, 추가 개발 비용·시간, 규제·지원"),
    Item("모방난이도", "기술 및 권리위험"),
    Item("권리안정성", "기술 및 권리위험"),
    Item("시장진입 가능성", "시장 및 사업위험"),
    Item("시장경쟁강도", "시장 및 사업위험"),
    Item("시장의 성장 전망", "시장 및 사업위험", help="향후 5년 시장규모 연평균 성장률"),
    Item("생산용이성", "시장 및 사업위험"),
    Item("수익성", "시장 및 사업위험", help="추정기간 영업이익률 평균 vs 동업종 3년 평균"),
)

# 표 31: 조정계수1 산정표 예시, −2~+2점, 조정계수 = 1 + 총점/30 (pp.128~129)
ROYALTY_ADJUSTMENT_ITEMS: tuple[Item, ...] = (
    Item("혁신성", "기술성"),
    Item("활용성", "기술성"),
    Item("차별성", "기술성"),
    Item("기술경쟁강도", "기술성"),
    Item("대체가능성", "기술성"),
    Item("모방난이도", "기술성"),
    Item("권리안정성", "권리성"),
    Item("권리보호강도", "권리성"),
    Item("침해발견 및 입증 용이성", "권리성"),
    Item("시장경쟁강도", "시장성/사업성"),
    Item("수요민감도", "시장성/사업성"),
    Item("예상 시장점유율", "시장성/사업성"),
    Item("사업화 소요자본", "시장성/사업성"),
    Item("매출 성장추세", "시장성/사업성"),
    Item("수익성", "시장성/사업성"),
)

# 표 35: 조정계수2 산정표 (로열티공제법 모델 Ⅱ), 1~5점, 획득값 10~50 (p.138)
# 권리성은 지식재산 유효성과 겹치지 않도록 넣지 않는다.
ROYALTY_ADJUSTMENT2_ITEMS: tuple[Item, ...] = (
    Item("혁신성", "기술성"),
    Item("차별성", "기술성"),
    Item("대체가능성", "기술성"),
    Item("전망성", "기술성"),
    Item("파급성", "기술성"),
    Item("시장경쟁강도", "시장성·사업성"),
    Item("시장 성장전망", "시장성·사업성", help="향후 5년 시장규모 연평균 성장률"),
    Item("수요민감도", "시장성·사업성"),
    Item("생산용이성", "시장성·사업성"),
    Item("수익성", "시장성·사업성", help="추정기간 영업이익률 평균 vs 동업종 3년 평균"),
)

# 표 39: 지식재산 유효성 산정표, 5점 척도, 유효성 = 점수 합계 ÷ 40 (p.142)
IP_VALIDITY_ITEMS: tuple[Item, ...] = (
    Item("신규성 또는 진보성 무효 가능성", "권리안정성", help="높을수록 무효 가능성이 낮음"),
    Item("기타 요인에 의한 무효 가능성", "권리안정성"),
    Item("해당 제품(서비스) 보호 가능성", "권리보호 가능성"),
    Item("국내외 지식재산포트폴리오 구축의 적절성", "권리보호 가능성"),
    Item("침해 발견 및 입증 용이성", "권리행사 용이성"),
    Item("권리행사 제한 가능성", "권리행사 용이성"),
    Item("분쟁 및 라이선스 활성도", "지식재산 거래시장성"),
    Item("특허출원 활성도", "지식재산 거래시장성", help="최근 5년 분야 출원 증가율 vs 전체"),
)
IP_VALIDITY_MAX = 40

RISK_SCORE_MIN_EFFECTIVE = 20  # 이 미만은 최대 프리미엄(10.01%)을 적용한다 (표 25가 20점부터)


def tech_risk_premium(total: float) -> float:
    """기술사업화 위험프리미엄 = −0.071 × ln(종합평점/10 − 1) + 0.1001 (p.102, 그림 12).

    표 25: 50점 0.18%, 40점 2.22%, 30점 5.10%, 20점 10.01%. 본문 함수식의 계수가 반올림되어
    표 25와는 최대 0.013%p 차이가 난다 (예: 30점 5.09%). 20점 미만은 최대값(20점)으로 본다.
    """
    if not 10 <= total <= 50:
        raise ValueError(f"위험프리미엄 평점은 10~50점이어야 합니다: {total}")
    effective = max(total, RISK_SCORE_MIN_EFFECTIVE)
    return -0.071 * math.log(effective / 10 - 1) + 0.1001


def composition_share(components: list[tuple[float, list[tuple[float, bool]]]]) -> float:
    """기술의 비중 = Σ 구성기술 비중(A) × Σ 대상 요소기술 비중(B) (표 28, pp.109~110).

    components: [(A, [(B, 대상 여부), ...]), ...]
    """
    total_a = sum(a for a, _ in components)
    if abs(total_a - 1) > 1e-6:
        raise ValueError(f"구성기술 비중(A)의 합이 100%가 아닙니다: {total_a:.2%}")
    share = 0.0
    for i, (a, elements) in enumerate(components, start=1):
        total_b = sum(b for b, _ in elements)
        if elements and abs(total_b - 1) > 1e-6:
            raise ValueError(f"구성기술 {i}의 요소기술 비중(B) 합이 100%가 아닙니다: {total_b:.2%}")
        share += a * sum(b for b, target in elements if target)
    return share


def rational_royalty_rate(score: float, q1: float, median: float, q3: float) -> float:
    """합리적 로열티율 (모델 Ⅱ, p.139). 획득값 10~50, 기준값 30에서 Q1~중앙값~Q3 선형 보간.

    획득값 ≥ 30: Rm + (R3 − Rm) × (획득값 − 30) / 20
    획득값 < 30: R1 + (Rm − R1) × (획득값 − 10) / 20
    """
    if not 10 <= score <= 50:
        raise ValueError(f"조정계수2 획득값은 10~50점이어야 합니다: {score}")
    if score >= 30:
        return median + (q3 - median) * (score - 30) / 20
    return q1 + (median - q1) * (score - 10) / 20
