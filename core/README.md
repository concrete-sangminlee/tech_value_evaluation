# tve-core: 워크벤치 코어

가치산정 엔진([engine/](../engine/README.md)) 밖의 서버 기능을 모은 패키지다. 구성 근거는 [ADR-0006](../docs/decisions/0006-core-package-and-ui.md), 전체 계획은 [Phase B](../docs/PHASE_B.md)에 있다.

| 모듈 | 내용 | 마일스톤 |
|---|---|---|
| `security` | 데이터 등급 C1 공개 / C2 내부 / C3 기밀 | M2 |
| `documents` | 업로드 안전 점검, 형식 판별, PDF·DOCX·XLSX·HWPX·TXT 파싱(앵커 포함), HWP 변환, 유형 분류 | M2 |
| `evidence` | 근거 모델, 인용 검증기 (원문 대조, 숫자 불일치 거부) | M2 |
| `search` | 프로젝트 문서 BM25 검색 (한국어 음절 2-gram) | M2 |
| `financials` | 재무제표 구조화, 엔진 입력(비율·직전 연도 매출) 제안 | M2 |
| `llm` | LLM 게이트웨이: 데이터 등급 정책, 작업별 모델 등급 라우팅, 예산, 호출 기록, 백엔드(Anthropic·Bedrock·OpenAI 호환 로컬·가짜) | M3 |
| `audit` | 해시 체인 감사 로그 (위변조·삭제 탐지) | M3 |
| `evals` | Eval 하네스: 골든 케이스 실행, 채점, 보고서 | M3 |

## 개발

```bash
cd core
uv venv .venv && uv pip install --python .venv/bin/python -e ../engine -e ".[dev]"
```

```bash
.venv/bin/pytest && .venv/bin/ruff check . && .venv/bin/mypy
```

## 문서 파이프라인

```python
from tve_core.documents import ingest_path
from tve_core.evidence import verify_quote

doc = ingest_path("기술설명서.pdf")  # 기본 데이터 등급 C3(기밀)
check = verify_quote("생산 비용을 30% 낮춘다", doc)
check.status, check.anchor  # (CitationStatus.EXACT, Anchor(page=2, locator="p.2:l5"))
```

| 형식 | 앵커 예시 | 비고 |
|---|---|---|
| PDF | `p.3:l12`, `p.3:t1r4` | 텍스트 없는 쪽은 OCR 필요 경고 |
| DOCX | `para:12`, `table:2/r3` | 본문 순서 유지 |
| XLSX | `sheet:손익계산서!A5:D5` | 계산값 없는 수식 경고 |
| HWPX | `sec:0/para:7`, `sec:0/table:1/r2` | XML 엔티티 공격 차단(defusedxml) |
| HWP | (PDF 변환 후) | `HwpConverter`(LibreOffice) 설정 시에만 |
| TXT | `line:42` | UTF-8, CP949 |

안전 점검: 파일 100MB, 압축 해제 500MB, 비정상 압축률 제한.

## 인용 검증 판정

| 판정 | 의미 | 수용 |
|---|---|---|
| `exact` | 원문 그대로 | ✅ |
| `normalized` | 공백·문장부호 차이만 | ✅ |
| `fuzzy` | 근소한 차이, 숫자는 모두 일치 | ✅ |
| `number_mismatch` | 비슷하지만 숫자가 다름 | ❌ |
| `not_found` | 원문에 없음 | ❌ |

## LLM 게이트웨이

```python
from tve_core.llm import Gateway, GatewayConfig, LlmRequest, Message
from tve_core.security import DataClass

gateway = Gateway(GatewayConfig.load("llm.yaml"))      # 또는 GatewayConfig.from_env() (TVE_LLM_CONFIG)
response = gateway.complete(LlmRequest(
    purpose="analyze",                                  # → 모델 등급 standard
    messages=[Message.user("기술설명서 요약 ...", DataClass.C3)],
    project_id="prj_1", step="tech_analysis",
))
```

- **데이터 등급 정책**: 요청의 최고 등급을 허용하는 백엔드만 후보가 된다. 없으면 `PolicyViolationError`와 감사 로그 `llm.blocked`.
- **모델 식별자는 저장소에 두지 않는다**: 설정의 `models`에 `env:변수명`으로 적고 실행 환경에서 넣는다.
- **설정 예시**: [config/](config/) 의 프로파일 S(국외 처리 허용 클라우드), P(Bedrock 서울 리전 내 처리 + 로컬 대체), A(폐쇄망 로컬).
- **예산**: 프로젝트·단계별 토큰 상한. 넘으면 `BudgetExceededError`.
- **기록**: 호출마다 프롬프트 해시·등급·백엔드·모델·토큰·비용을 남기고 원문은 남기지 않는다.
- 실제 Anthropic·Bedrock 백엔드는 `pip install -e ".[anthropic]"` 후 사용한다.
