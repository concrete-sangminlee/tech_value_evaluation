# 실사용 전환 절차 (LLM·공공 데이터 키 확보 후)

> Phase C C4. 지금까지 AI 분석과 외부 조회는 가짜 백엔드와 녹화 데이터로만 시험했다. 키를 받으면
> 이 순서대로 실제 연결과 품질·원가를 확인하고 결과를 이 문서 아래 기록표에 남긴다.

## 1. 키와 설정

| 항목 | 환경 변수 | 발급처 |
|---|---|---|
| LLM | 설정 파일 `TVE_LLM_CONFIG` (예시: `core/config/llm.profile-*.example.yaml`), 키는 설정의 `api_key_env`가 가리키는 변수 | LLM 사업자 콘솔 또는 클라우드 계정 |
| OpenDART | `TVE_DART_API_KEY` | opendart.fss.or.kr (무료) |
| KIPRIS Plus | `TVE_KIPRIS_ACCESS_KEY` 또는 공공데이터포털 키 `TVE_KIPRIS_SERVICE_KEY` | plus.kipris.or.kr / data.go.kr |
| KOSIS | `TVE_KOSIS_API_KEY` | kosis.kr 공유서비스 (무료) |
| 한국은행 ECOS | `TVE_ECOS_API_KEY` | ecos.bok.or.kr (무료) |

모델 식별자도 설정 파일에서 `env:` 참조로 넣는다 (저장소에 두지 않는다). 예시 파일별로 `.env`에 채울 변수는 [설치 안내](deployment.md) §3에 있다. `.env`를 바꾼 뒤에는 `up -d`로 컨테이너를 다시 만든다. 비용 계산이 필요하면 백엔드별 `price_per_mtok`(등급별 입력·출력 100만 토큰당 USD)를 채운다.

## 2. 연결 점검

```bash
tve-admin live-check --out live-check.json
```

- LLM 백엔드마다 공개(C1) 문장 하나로 짧게 호출한다. 고객 자료는 보내지 않는다.
- 공공 데이터 API마다 공개 정보 1건을 조회한다. 키가 없는 항목은 "건너뜀".
- 실패가 하나라도 있으면 종료 코드 1. 결과는 감사 로그(`live_check`)에도 남는다.
- 실패 시 확인할 것: 송신 허용 목록(`TVE_ALLOWED_HOSTS`), 프록시·방화벽, 키 권한(서비스 신청 여부), 모델 식별자.

## 3. 품질 기준선 (가상 시나리오 3건)

```bash
python -m tve_core.scenarios eval-scenarios/
python -m tve_core.agents.evaluate --config llm.yaml --cases eval-scenarios/cases.yaml --out eval-reports/
```

- 시나리오: IP 담보(가상 배터리 소재), 기술이전(가상 진단 키트), 현물출자(가상 로봇 제어). 모든 회사·수치는 가상이다.
- 지표: `key_recall`(기대 항목 중 제안한 비율), `value_accuracy`(맞은 값 비율), `tool_success`. 모든 제안은 인용 검증을 통과해야 생성되므로 근거 없는 제안은 0이다.
- 백엔드마다(API, 국내 리전, 로컬 모델) 같은 시나리오를 돌려 아래 표에 기록한다. 기준: 통과율 80% 이상 [가설].

## 4. 평가 1건 원가

1. 시연 서버에서 시나리오 문서로 프로젝트를 만들고 AI 분석 → 보고서 초안까지 진행한다.
2. `tve-admin usage <프로젝트>` 또는 프로젝트 화면의 "AI 사용량"으로 호출 수·토큰·비용·외부 조회 수를 확인한다.
3. 목적별로 1건씩 재서 아래 표에 기록한다. 이 값이 가격 하한의 근거가 된다 ([PLAN.md](../PLAN.md) §10).

## 5. 기록표

| 날짜 | 백엔드 (리전) | 시나리오 통과율 | key_recall | value_accuracy | 평가 1건 토큰 (입력/출력) | 평가 1건 비용 | 비고 |
|---|---|---|---|---|---|---|---|
| | | | | | | | |

| 날짜 | 외부 API | live-check | 비고 (응답 형식 차이 등) |
|---|---|---|---|
| | OpenDART | | |
| | KIPRIS Plus | | |
| | KOSIS | | |
| | ECOS | | |

응답 형식이 녹화 데이터와 다르면 커넥터를 고치고 `core/tests/test_public_data.py`의 녹화 응답을 실제 형식으로 갱신한다.
