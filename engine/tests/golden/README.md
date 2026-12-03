# 골든 테스트 케이스

각 YAML 파일은 평가 입력(`input`)과 엔진과 **독립적으로** 구한 기대값(`expected`)을 담는다. `tests/test_golden.py`가 이 디렉터리의 파일을 모두 읽어 엔진 결과와 비교한다.

| 출처 구분 (`origin`) | 의미 |
|---|---|
| `hand` | 정의식으로 손계산한 값. 엔진 코드를 쓰지 않고 계산했다 (`hand_calculation`에 식을 적는다) |
| `guide-example` | 「기술가치평가 실무가이드」(2021) 계산 예제 (쪽수 기재): g5 로열티공제법 모델 Ⅰ, g6 기술요소법, g7 로열티공제법 모델 Ⅱ, g8 로열티 기반 rNPV |
| `report` | 비식별 처리한 실제 평가보고서의 재계산 (자문·기관 동의 후 추가 예정) |

M1의 완료 정의 중 "실무가이드 예제·샘플 보고서 재계산 100% 일치"에서 실무가이드 예제는 g5·g6·g7·g8이 반올림 단위에서 재현한다. `report` 케이스는 아직 없다.

## 형식

```yaml
name: 케이스 이름
origin: hand
description: 무엇을 검증하는지
hand_calculation: |
  기대값을 구한 식
input:  # ValuationInput 형식
  ...
expected:
  tech_value: 121.3333333333
  business_value: 505.5555555556   # 선택
  contribution: 0.24               # 선택
  discount_rate: 0.2               # 선택
  economic_life: 3                 # 선택
  rows:                            # 선택: 연도별 값
    - {year: 2027, fcf_period: 240.0, tech_pv: 48.0}
tolerance: 1.0e-9                  # 상대 오차
```
