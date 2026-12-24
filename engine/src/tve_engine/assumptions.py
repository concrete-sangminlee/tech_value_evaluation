"""엔진이 사용하는 산식·처리 방식의 목록과 검증 상태.

계산에 쓰인 항목은 결과의 ``assumptions``에 기록된다. 평가자와 검토자는 어떤 산식이 원문으로
확인됐고 어떤 것이 구현상 가정인지 결과만 보고 알 수 있어야 한다.

상태를 바꿀 때는 근거(가이드 쪽수, 자문 검토 기록)를 커밋 메시지나 docs/domain/methodology.md에
남긴다.
"""

from __future__ import annotations

from .models import AssumptionNote, VerificationStatus

S = VerificationStatus

_CATALOG: dict[str, tuple[str, VerificationStatus]] = {
    "method.tech_factor": (
        "기술요소법: 기술가치 = Σ (기간 FCF × 기술기여도) × 할인계수 (2021 실무가이드 pp.78, 107)",
        S.VERIFIED,
    ),
    "contribution.formula_2021": (
        "기술기여도 = 산업기술요소 × 기술의 비중 × 개별기술강도 (2021 실무가이드 p.107)",
        S.VERIFIED,
    ),
    "contribution.formula_2014": (
        "기술기여도 = 산업기술요소 × 개별기술강도 (2014 실무가이드)",
        S.SECONDARY,
    ),
    "contribution.industry_factor_components": (
        "산업기술요소 = 최대실현 무형자산가치비율 × 평균기술자산비율 (2021 실무가이드 p.107)",
        S.VERIFIED,
    ),
    "contribution.strength_sum": (
        "개별기술강도 = 20개 항목(기술성 10, 사업성 10) 1~5점 합계 ÷ 100 → 20~100% "
        "(2021 실무가이드 pp.111~112, 표 29)",
        S.VERIFIED,
    ),
    "life.tct_linear": (
        "경제적 수명 = 획득값이 기준값 이상이면 Q2~Q3, 미만이면 Q1~Q2 사이 선형 보간 "
        "(최대 100%, 최소 20%, 기준 60%; 2021 실무가이드 p.72 모델 Ⅱ)",
        S.VERIFIED,
    ),
    "life.prorate": (
        "수명의 소수 부분은 마지막 기간의 연간 현금흐름을 기간 길이만큼 비례 배분 "
        "(가이드 외 방식: 가이드는 반올림)",
        S.UNVERIFIED,
    ),
    "fcf.definition": (
        "FCF = 영업이익 − 법인세 + 감가상각비 − 자본적지출 − 순운전자본 증가 "
        "(2021 실무가이드 p.79)",
        S.VERIFIED,
    ),
    "nwc.base_year": (
        "기준연도 순운전자본 = 직전 연도 매출 × 1차 연도 운전자본 비율 "
        "(가이드 p.96: 순운전자본 증가 = 매출 증가 × 소요율, 비율이 일정하면 동일)",
        S.VERIFIED,
    ),
    "nwc.idle_release": (
        "매출이 0인 기간(사업화 준비기간 등)에는 운전자본 잔액도 매출 × 비율대로 0이 되어 "
        "직전 잔액이 환입되고, 매출이 생기는 해에 다시 투입된다 (엔진이 정한 방식)",
        S.UNVERIFIED,
    ),
    "nwc.idle_hold": (
        "매출이 0인 기간에는 직전 운전자본 잔액을 유지하고(변동 0), 매출이 생기는 해에 "
        "차이만 투입한다 (엔진이 정한 방식)",
        S.UNVERIFIED,
    ),
    "tax.flat_floor": (
        "법인세 = max(0, 영업이익) × 실효세율 (이월결손금 미반영)",
        S.UNVERIFIED,
    ),
    "tax.progressive_on_ebit": (
        "법인세 = 영업이익에 누진세율 구간을 적용한 세액 × 지방소득세 배수 "
        "(2021 실무가이드 p.92, 이월결손금 미반영)",
        S.VERIFIED,
    ),
    "discount.wacc_buildup": (
        "자기자본비용 = CAPM + 규모 프리미엄 (+ 기술사업화 위험프리미엄), "
        "타인자본비용 = (기준금리 + 추가위험 스프레드) × (1 − 세율), WACC = 가중평균 "
        "(2021 실무가이드 pp.99~105)",
        S.VERIFIED,
    ),
    "discount.tech_premium_on_wacc": (
        "기술사업화 위험프리미엄을 자기자본비용이 아니라 WACC에 가산 "
        "(가이드 외 방식: 가이드는 자기자본비용에 가산, p.101)",
        S.UNVERIFIED,
    ),
    "royalty.model_1": (
        "로열티공제법 모델 Ⅰ: 기술가치 = Σ 매출액 × 기준로열티율 × 기술의 비중 × 조정계수1 × "
        "개척률 × (1 − 세율) ÷ (1+r)^t (2021 실무가이드 p.122)",
        S.VERIFIED,
    ),
    "royalty.model_2": (
        "로열티공제법 모델 Ⅱ: 기술가치 = Σ 매출액 × 합리적 로열티율 × 지식재산 보호비중 × "
        "(1 − 세율) ÷ (1+r)^t × 지식재산 유효성 (2021 실무가이드 p.135, IP 담보 특화)",
        S.VERIFIED,
    ),
    "royalty.adjustment2_interpolation": (
        "합리적 로열티율 = 조정계수2 획득값(10개 항목 1~5점 합, 기준 30)으로 업종별 Q1~중앙값~Q3 "
        "선형 보간 (2021 실무가이드 p.139, 표 35)",
        S.VERIFIED,
    ),
    "cost.formula": (
        "원가접근법: 기술의 가치 = 원가 + 기회비용 − 기능적 진부화 − 경제적 진부화, 원가는 "
        "항목별 금액 × 대상기술 비중 (2021 실무가이드 p.34, 표 5)",
        S.VERIFIED,
    ),
    "cost.rate_of_base": (
        "기회비용·진부화를 비율로 넣으면 원가 대비 비율로 계산한다. 가이드에 산식이 없어 "
        "엔진이 정한 방식이다 (금액 직접 입력 권장)",
        S.UNVERIFIED,
    ),
    "cost.opportunity_compound": (
        "기회비용 = 원가 × ((1 + 대체 투자수익률)^기간 − 1). 가이드는 '여타 기회에 투자하지 "
        "못해 상실하는 이익'으로만 정의한다 (p.34)",
        S.UNVERIFIED,
    ),
    "cost.economic_straight_line": (
        "경제적 진부화 = 원가 × 경과연수 ÷ 내용연수 (정액). 가이드는 '내용년수 기간 동안의 "
        "진부화율로 환산'으로만 적는다 (p.34)",
        S.UNVERIFIED,
    ),
    "cost.sequential_obsolescence": (
        "원가접근법 순차 차감: 기능적 진부화를 먼저 빼고, 경제적 진부화(비율·경과연수 방식)는 "
        "남은 금액에 적용한다 (엔진이 정한 선택 방식, 가이드는 차감 순서를 정하지 않는다)",
        S.UNVERIFIED,
    ),
    "market.formula": (
        "시장접근법(거래사례비교법): 사례별 조정가액 = 거래금액 × 시점수정 배수 × Π 비교 요소별 "
        "조정 비율. 가이드는 '사례기술과 대상기술의 차이를 조정'하라고만 적는다 (pp.26~27). "
        "곱셈 조정은 엔진이 정한 방식이다",
        S.UNVERIFIED,
    ),
    "market.additive": (
        "시장접근법(거래사례비교법): 사례별 조정가액 = 거래금액 × 시점수정 배수 × "
        "(1 + Σ(비교 요소별 조정 비율 − 1)). 요소별 증감률을 더하는 방식으로, 엔진이 정한 "
        "선택 방식이다 (가이드는 조정 산식을 정하지 않는다, pp.26~27)",
        S.UNVERIFIED,
    ),
    "market.median": (
        "시장접근법 가치 = 채택 사례 조정가액의 중앙값 (엔진이 정한 방식, 업종별 로열티율 "
        "통계의 중앙값 원칙 p.125를 준용)",
        S.UNVERIFIED,
    ),
    "market.mean": (
        "시장접근법 가치 = 채택 사례 조정가액의 산술평균 (엔진이 정한 방식)",
        S.UNVERIFIED,
    ),
    "peers.recent": (
        "유사기업 평균 = 연도별 기업 평균을 오래된 해부터 1, 2, 3 … 가중평균. 가이드 사례는 "
        "'최근년도에 가중치를 둔 가중평균'으로만 적는다 (p.176). 가중치는 엔진이 정한 방식이다",
        S.UNVERIFIED,
    ),
    "peers.simple": (
        "유사기업 평균 = 연도별 기업 평균의 단순평균 (2021 실무가이드 p.80 ③ 유사기업 재무정보 "
        "활용방법)",
        S.UNVERIFIED,
    ),
    "rnpv.general": (
        "일반 rNPV = Σ 현금흐름 × 기술기여도 × 신약 승인확률ₜ ÷ (1+r)ᵗ, "
        "승인확률은 현재 단계 100%에서 단계별 성공확률을 차례로 곱한 누적값 "
        "(2021 실무가이드 pp.154, 172~173)",
        S.VERIFIED,
    ),
    "rnpv.royalty": (
        "로열티 기반 rNPV = Σ (Front 수입 + 경상로열티 − 기술개발비용 − 법인세) × 신약 승인확률ₜ "
        "÷ (1+r)ᵗ. 법인세는 연도별 세전 현금흐름이 양수일 때만 (2021 실무가이드 pp.156, 186~190)",
        S.VERIFIED,
    ),
    "royalty.base_rate_order": (
        "기준 로열티율 결정 순서: 유사 거래사례 → 업종별 통계(중앙값 원칙) → 상관행법 "
        "(2021 실무가이드 pp.124~126)",
        S.VERIFIED,
    ),
    "royalty.rule_of_thumb": (
        "상관행법: 기준 로열티율 = 영업이익률 × 25% (2021 실무가이드 p.126)",
        S.VERIFIED,
    ),
    "royalty.adjustment_scores": (
        "조정계수1 = 1 + (15개 항목 −2~+2점 총점) ÷ 30 (2021 실무가이드 표 31 예시, "
        "기관별 자체 산정표 허용)",
        S.VERIFIED,
    ),
    "royalty.tax_on_royalty": (
        "로열티 수입에 누진세율 구간을 적용 (모델 Ⅱ 예시 표 38·p.146은 로열티 수입 규모별 "
        "유효세율, 모델 Ⅰ 예시는 기간 평균 실효세율)",
        S.UNVERIFIED,
    ),
    "discount.end_of_year": (
        "기말 할인: 할인 시점 = 기간 종료 시점 (2021 실무가이드 pp.78, 117)",
        S.VERIFIED,
    ),
    "discount.mid_year": (
        "기중 할인: 할인 시점 = 기간 중간 시점. 마지막 해 투자액 회수만 기간 말 시점으로 "
        "할인한다 (가이드 외 방식)",
        S.UNVERIFIED,
    ),
    "fcf.investment_recovery": (
        "마지막 기간에 투자액 회수 = (자본적지출 누계 − 감가상각비 누계) + 순운전자본 증가 누계 "
        "(2021 실무가이드 p.96, 표 23). 자산 부분이 음수이면 0 (구현상 가정)",
        S.VERIFIED,
    ),
    "capex.industry_average": (
        "자본적지출ₜ = (매출ₜ − 매출ₜ₋₁) × 유·무형자산 비중ₜ + 감가상각비ₜ, 비중 = 유형자산/매출 + "
        "무형자산/매출 (2021 실무가이드 pp.94~95). 직접 추정이 어려울 때만 쓴다. 첫 해의 "
        "매출ₜ₋₁은 기준연도 매출, 매출이 줄면 자산 감소로 음수가 될 수 있다",
        S.VERIFIED,
    ),
    "discount.tech_risk_scores": (
        "기술사업화 위험프리미엄 = −0.071 × ln(평점 합계/10 − 1) + 0.1001, 평가 10항목 1~5점 "
        "(2021 실무가이드 p.102, 표 24·25). 20점 미만은 20점으로 봄 (표 25 범위)",
        S.VERIFIED,
    ),
    "contribution.composition": (
        "기술의 비중 = Σ 구성기술 비중 × 대상 요소기술 비중 (2021 실무가이드 표 28)",
        S.VERIFIED,
    ),
    "life.tct_model1": (
        "경제적 수명 = TCT 중앙값 × (1 + 영향요인 10개 평점(−2~+2) 합계 ÷ 20) "
        "(2021 실무가이드 p.69 모델 Ⅰ, 예시 8 × 1.1 = 8.8 → 9년)",
        S.VERIFIED,
    ),
    "life.round": ("소수 수명은 반올림 (2021 실무가이드 p.72)", S.VERIFIED),
    "life.floor": ("소수 수명은 내림 (가이드 외 방식: 가이드는 반올림)", S.UNVERIFIED),
}


def note(assumption_id: str) -> AssumptionNote:
    description, status = _CATALOG[assumption_id]
    return AssumptionNote(id=assumption_id, description=description, status=status)


def catalog() -> list[AssumptionNote]:
    return [note(key) for key in _CATALOG]
