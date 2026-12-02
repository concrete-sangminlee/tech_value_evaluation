# tve-engine: 가치산정 엔진

기술가치평가의 가치 계산을 맡는 결정론적 엔진이다. LLM을 쓰지 않으며, 같은 입력이면 언제나 같은 결과와 같은 계산 추적을 낸다. 설계 배경은 [ADR-0001](../docs/decisions/0001-workflow-agents-engine.md)과 [방법론 문서](../docs/domain/methodology.md)에 있다.

> **현재 상태 (M1)**
> 산식은 「기술평가 실무가이드」(2021)를 2차 자료로 확인한 수준이다. 원문으로 확인하지 못한 처리 방식은 결과의 `assumptions`에 **"확인 필요"**로 표시된다. 실제 평가에 쓰기 전에 가이드 원문 대조와 자문 검토가 필요하다.

## 범위

| 기능 | 상태 |
|---|---|
| 기술요소법 (FCF × 기술기여도, 현재가치 할인) | 구현 |
| 기술기여도: 2021판(산업기술요소 × 기술의 비중 × 개별기술강도), 2014판 | 구현 |
| 개별기술강도: 평가표 점수(기술성 10 + 사업성 10, 1~5점) 또는 확정값 | 구현 |
| 경제적 수명: 직접 입력, TCT + 영향요인 조정, 평가자 합의값, 소수 수명 처리 | 구현 |
| 할인율: 직접 입력, WACC 빌드업(CAPM + 규모·기술사업화 위험프리미엄, 추가위험 스프레드) | 구현 |
| 매출 추정: 직접 입력, 성장률, 시장 규모 × 점유율 | 구현 |
| 법인세: 단일 실효세율, 누진 구간(기준표) × 지방소득세 배수 | 구현 |
| 기말·기중 할인 | 구현 |
| 계산 추적, 사용 산식과 검증 상태, 기준표 사용 이력, 경고 | 구현 |
| 민감도 (할인율, 기술기여도, 수명, 매출, 할인율 × 기술기여도 2차원) | 구현 |
| 시나리오 (입력 덮어쓰기) | 구현 |
| 수식을 보존한 XLSX 내보내기 (엔진과 재계산 결과 일치 테스트) | 구현 |
| 로열티공제법 모델 Ⅰ: 기준 로열티율 3단계(거래사례·업종 통계·상관행법), 기술의 비중, 조정계수1(15항목 점수), 개척률 | 구현 (M8) |
| 복수 평가방법 결론 (가중·채택·평가자 결정, 사유 필수, 범위 표시) | 구현 (M8) |
| 기술료 구조(정액·경상), 권리 유형 비교 (`tve_engine.transfer`) | 구현 (M8) |

## 설치와 실행

```bash
cd engine
uv venv .venv && uv pip install --python .venv/bin/python -e ".[dev]"
```

```bash
.venv/bin/tve-engine run examples/ip_collateral_example.yaml --xlsx /tmp/model.xlsx --json /tmp/result.json
```

```bash
.venv/bin/tve-engine run examples/ip_collateral_example.yaml --trace
```

| 명령 | 설명 |
|---|---|
| `run INPUT [--json PATH] [--xlsx PATH] [--trace] [--reference-dir DIR]` | 평가 실행 |
| `validate INPUT` | 입력 검증만 |
| `schema` | 입력 JSON 스키마 출력 (UI·에이전트 연동용) |
| `assumptions` | 엔진이 쓰는 산식·처리 방식과 검증 상태 목록 |

종료 코드: 0 성공, 1 계산 오류, 2 입력 오류

## 입력 형식

평가 1건 = YAML 문서 1개. 전체 예시는 [examples/ip_collateral_example.yaml](examples/ip_collateral_example.yaml), 스키마는 `tve-engine schema`로 볼 수 있다.

- 금액은 `meta.currency_unit`(기본 백만원) 단위, 비율은 소수(15% → `0.15`)로 쓴다.
- 연도별 값은 목록으로, 전 기간 같은 값은 숫자 하나로 쓴다.
- 알 수 없는 필드는 오류로 처리한다 (오타 방지).

## 기준표

기준 데이터는 `src/tve_engine/reference_data/`의 YAML 파일이며, 각 파일에 출처·버전·검증 상태를 적는다.

| ID | 내용 | 상태 |
|---|---|---|
| `kr-debt-spread-2021` | 비상장 기업 규모별 추가위험 스프레드 | 2차 자료 확인 |
| `kr-corporate-tax-2023` | 법인세 누진 구간 (2023년 이후 개시 사업연도) | 확인 필요 |

공식 기준표를 확보하면 같은 ID의 YAML 파일을 디렉터리에 두고 `--reference-dir`로 지정해 덮어쓴다. 검증되지 않은 기준표를 쓰면 결과에 경고가 남는다.

## 테스트

```bash
.venv/bin/pytest
```

```bash
.venv/bin/ruff check . && .venv/bin/mypy
```

| 테스트 | 내용 |
|---|---|
| `tests/golden/*.yaml` | 손계산·실무가이드 예제로 검증한 기대값과 엔진 결과 비교 (g5: 2021 가이드 로열티공제법 예시 pp.133~134) |
| `test_properties.py` | 속성 기반 테스트: 할인율↑ → 가치↓, 수명↑ → 가치↑, 기여도에 비례 등 |
| `test_xlsx.py` | 내보낸 엑셀을 수식 엔진(pycel)으로 재계산해 엔진 결과와 비교 |
| 그 외 | 구성요소별 단위 테스트, 입력 검증, CLI |

## 설계 규칙

- 계산 함수는 부작용이 없다. 파일·네트워크·LLM에 접근하지 않는다.
- 새 산식이나 처리 방식을 추가하면 `assumptions.py`에 검증 상태와 함께 등록한다.
- 산식의 검증 상태를 올릴 때(예: 확인 필요 → 원문 확인)는 근거(가이드 쪽수, 자문 기록)를 남긴다.
