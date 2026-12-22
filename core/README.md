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
| `confidential` | 기밀어 사전(문서에서 자동 추출 + 수동 보완), 외부 쿼리 필터 | M4 |
| `connectors` | 외부 연동 프록시(허용 목록·기밀어 차단·키 가림·스냅샷·폐쇄망 차단), 웹 조회, OpenDART·KIPRIS Plus·KOSIS·ECOS 커넥터 | M4 |
| `agents` | 에이전트 실행 루프, 도구, 제안·발견 모델, 에이전트 4종(자료 추출·특허·시장·재무), 에이전트 eval | M4 |
| `reports` | 보고서 사양(YAML), 문장·표 초안(LLM 또는 분석 문장), 자리표시자, DOCX 렌더링, QA 검사기 | M5 |
| `graph` | 평가 그래프: 단계 상태, 순서 강제, 하위 단계 무효화, 게이트, 발행 후 잠금 | M6 |
| `storage` | SQLAlchemy 저장소(운영 PostgreSQL, 개발 SQLite), DB 감사 로그(해시 체인, 다중 프로세스 잠금), 원문 파일 저장소(AES-256-GCM 봉투 암호화, crypto-shredding) | M6·M7 |
| `auth` | 로컬 계정(scrypt), 역할 5종, 직무 분리 | M6 |
| `service/` | 프로젝트 생성 → 문서 → 분석 → 제안 결정 → 입력 확정 → 가치 산정 → 보고서·QA → 검토·승인 → 발행, 작업 큐, 파일럿 측정. 업무별 층(`base` → `accounts` → `organization` → `projects` → `documents` → `analysis` → `jobs` → `valuation` → `reports` → `exports` → `metrics`(파일럿 측정·과거 보고서 대조·할 일))으로 나뉘고, 각 층은 아래 층만 부른다 | M6·G3·H |
| `web` | 서버 렌더링 워크벤치(폼만 사용, JS 없음) + JSON API, CSRF·세션, 보안 헤더, `/healthz`. `app`(앱 조립·미들웨어·오류 처리), `common`(공통 도우미), `routes/`(화면별 라우터: 인증·관리자·프로젝트·보고서·입력·자료·API) | M6·M7·G3 |
| `institution` | 평가기관 정보·자격 (기술이전법 제35조, 벤처기업법 시행령 제4조 등), 현물출자 감정 간주 근거 | M9 |
| `calc_defaults` | 기관 계산 방식 기본값 (시장접근법 조정·대표값, 유사기업 평균, 진부화 차감 순서, 준비기간 운전자본). 평가자가 고르지 않은 칸에 채운다 | Q4 |
| `migrate`, `migrations/` | DB 스키마 마이그레이션 (Alembic, 시작 시 자동 적용) | C1 |
| `logs` | 구조화 로그 (JSON, 요청 ID) | C1 |
| `web/form_spec`, `web/forms` | 평가 입력 화면 (정의와 폼 해석): 섹션별 폼, 점수표(표 17·24·29·31), 기술구성표, 거래사례·시나리오, 근거 메모, 미리 계산. 저장해도 입력이 바뀌지 않는지 왕복 테스트 | C2 |
| `policy`, `sso`, `scanning` | 비밀번호 정책·2단계 인증(TOTP)·복구 코드, 기관 통합 로그인(OIDC), 백신 연동·개인정보 탐지 | C3 |
| `livecheck`, `scenarios` | 실호출 점검(`tve-admin live-check`), 가상 평가 시나리오 3건(에이전트 eval 기준선), 사용량·비용 집계(`tve-admin usage`) | C4 |
| `refpack` | 기준 데이터 팩(Ed25519 서명·해시 확인 설치), 기관 보유 기준표, 산정에 설치 표 반영 | C6 |
| `admin` | 운영 명령 `tve-admin`: 설정 점검, 키 생성, 첫 관리자, 감사 로그 검증·내보내기, 파일럿 지표(`pilot-report`) | M7·H3 |
| `worker` | 분석 작업 워커 (SIGTERM 시 처리 중 작업을 끝내고 종료) | M6·M7 |
| `engagement` | 평가 기본사항(의뢰자·평가범위·가치 기준·방법 선택 사유·제한조건), 기관 기본 문구 | F1·G1 |
| `quality`, `web/quality_view` | 내부 품질관리 점검표(기본 실무가이드 <표 8>, 기관 점검표 글 형식), 검토 기록, 자동 점검 참고 | F2·G2 |
| `benchmark`, `worklist` | 과거 발행 보고서 수치와 산정 결과 대조(허용 오차·대조할 입력 안내), 다음 단계와 역할별 할 일 | I1·I2 |
| `timelog`, `pilot` | 작업 시간 기록, 파일럿 지표 계산(단계 시각·감사 추정 작업 시간·초안 활용도·인용 검증·보안 기록, CSV·JSON) | H2·H3 |

## 개발

```bash
cd core
uv venv .venv && uv pip install --python .venv/bin/python -e ../engine -e ".[dev]"
```

```bash
.venv/bin/pytest && .venv/bin/ruff check . && .venv/bin/mypy
```

PostgreSQL에서 돌리려면 빈 테스트용 DB를 가리킨다. 테스트마다 표를 지우고 다시 만든다 (CI `postgres` 작업과 같다):

```bash
TVE_TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/tve_test .venv/bin/pytest
```

코드 구조 규칙은 `tests/test_g3_structure.py`가 지킨다. 서비스 층은 아래 층만 부르고, 서비스·웹 모듈은 1,000줄 이하다.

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

gateway = Gateway(GatewayConfig.load("llm.yaml"))  # 또는 GatewayConfig.from_env() (TVE_LLM_CONFIG)
response = gateway.complete(
    LlmRequest(
        purpose="analyze",  # → 모델 등급 standard
        messages=[Message.user("기술설명서 요약 ...", DataClass.C3)],
        project_id="prj_1",
        step="tech_analysis",
    )
)
```

- **데이터 등급 정책**: 요청의 최고 등급을 허용하는 백엔드만 후보가 된다. 없으면 `PolicyViolationError`와 감사 로그 `llm.blocked`.
- **모델 식별자는 저장소에 두지 않는다**: 설정의 `models`에 `env:변수명`으로 적고 실행 환경에서 넣는다.
- **설정 예시**: [config/](config/) 의 프로파일 S(국외 처리 허용 클라우드), P(Bedrock 서울 리전 내 처리 + 로컬 대체), A(폐쇄망 로컬).
- **예산**: 프로젝트·단계별 토큰 상한. 넘으면 `BudgetExceededError`.
- **기록**: 호출마다 프롬프트 해시·등급·백엔드·모델·토큰·비용을 남기고 원문은 남기지 않는다.
- 실제 Anthropic·Bedrock 백엔드는 `pip install -e ".[anthropic]"` 후 사용한다.

## 분석 에이전트

```python
from tve_core.agents.context import AgentContext
from tve_core.agents.registry import run_analysis
from tve_core.connectors.base import EgressPolicy
from tve_core.connectors.public_data import PUBLIC_DATA_HOSTS

ctx = AgentContext.create("prj_1", documents, policy=EgressPolicy(allowed_hosts=PUBLIC_DATA_HOSTS))
runs = run_analysis(gateway, ctx)  # extraction → patent → market → finance
ctx.proposals  # 검증된 근거가 달린 파라미터 제안 (평가자가 수용·거절)
ctx.findings  # 보고서 서술용 정성 분석
```

- 에이전트는 **제안만** 한다. 근거는 문서 원문 인용(검증기 통과) 또는 외부 조회 `evidence_id`여야 하며, 둘 다 없으면 제안이 거부된다.
- 문서 내용이 든 대화는 C3로 취급되어 C3를 허용하는 백엔드로만 간다.
- 외부 조회 쿼리에 기밀어가 있으면 프록시가 차단하고 감사 로그에 남긴다.
- 커넥터 인증 키와 API 형식: [docs/domain/connectors.md](../docs/domain/connectors.md)
- 실제 LLM으로 품질 측정: `python -m tve_core.agents.evaluate --config llm.yaml --cases cases.yaml`

## 보고서 생성

```python
from tve_core.reports import ReportSpec, build_report, check_report, render_docx

spec = ReportSpec.builtin("ip_collateral")
draft = build_report(
    spec, inp, result, findings=ctx.findings, evidence=ctx.evidence.values(), gateway=gateway
)
qa = check_report(draft, spec, inp, result)  # qa.passed, qa.errors, qa.warnings
render_docx(draft, spec, inp, result, "report.docx")
```

- **숫자는 자리표시자로만**: 문장에는 `{{v:tech_value}}`, `{{p:operating.cogs_ratio}}` 같은 자리표시자를 쓰고, 렌더링 시점에 엔진 결과로 채운다. 근거 인용에 없는 숫자가 문장에 있으면 QA 오류다.
- **서술 섹션**: 게이트웨이가 있으면 LLM이 분석(Finding)과 그 근거 ID만으로 문장을 쓴다(`submit_section`). 없으면 근거가 검증된 분석 문장을 그대로 쓴다.
- **필수 문구**: 목적 외 사용 제한, 유효기간, AI 활용 고지(AI 기본법 제31조). 빠지거나 바뀌면 QA 오류다.
- **QA 오류**: 자리표시자 미해결, 근거 없는 숫자, 근거 누락·미확인·미검증, 필수 섹션·문구 누락, 현금흐름표 합계 불일치, 초안 이후 입력 변경, 검증 상태 표 누락, 예시 기준표 사용
- **QA 경고**: 근거가 모두 C등급, 원문 확인 전 산식, 낙관적 가정(매출 성장률·점유율 배수·기여도), 평가자 검토 전 섹션(발행 시에는 오류)
- 보고서 양식은 기관 양식을 확인하기 전의 일반 관행 기준 초안이다. 기관 양식은 같은 형식의 사양 YAML로 바꿔 끼운다.

## 워크벤치 실행

```bash
cd core
export TVE_DATABASE_URL=sqlite:///./demo/tve.db TVE_BLOB_DIR=./demo/blobs TVE_SECRET_KEY=change-me
.venv/bin/python -m tve_core.demo          # 시연 계정 4개와 예시 평가 1건 (LLM 없이)
.venv/bin/uvicorn tve_core.web.app:create_app --factory --port 8000
```

| 환경 변수 | 설명 | 기본값 |
|---|---|---|
| `TVE_DATABASE_URL` | SQLAlchemy URL (운영: `postgresql+psycopg://…`) | `sqlite:///./tve-data/tve.db` |
| `TVE_BLOB_DIR` | 원문 파일 저장 경로 | `./tve-data/blobs` |
| `TVE_SECRET_KEY` | 세션 서명 키 (운영에서는 반드시 지정) | 실행마다 무작위 |
| `TVE_LLM_CONFIG` | LLM 게이트웨이 설정 파일 ([config/](config/)). 없으면 AI 분석 비활성 | 없음 |
| `TVE_PROFILE` | 보안 프로파일 S·P·A. A는 외부 조회를 끈다 | `S` |
| `TVE_ALLOWED_HOSTS` | 외부 조회 허용 호스트 (쉼표 구분) | 공공 데이터 API 4종 |
| `TVE_INLINE_JOBS` | `0`이면 분석 작업을 큐에 넣고 `python -m tve_core.worker`가 처리 | `1` |
| `TVE_BLOB_KEY` | 원문 파일 암호화 마스터 키 (base64 32바이트, `tve-admin gen-key`). 운영 필수 | 없음 (암호화 안 함) |
| `TVE_SECURE_COOKIES` | `1`이면 HTTPS 전용 쿠키와 HSTS | `0` (이미지 기본값 `1`) |
| `TVE_SESSION_IDLE_MINUTES`, `TVE_SESSION_MAX_HOURS` | 로그인 세션 유휴·최대 시간 | 60분, 8시간 |
| `TVE_JOB_STALE_SECONDS`, `TVE_JOB_MAX_ATTEMPTS` | 하트비트가 끊긴 작업을 다시 대기시키는 기준, 재시도 한도 | 300초, 3회 |
| `TVE_RETENTION_DAYS` | 새 프로젝트의 기본 보존 기간(일) | 없음 |
| `TVE_LOG_FORMAT`, `TVE_LOG_LEVEL` | 로그 형식(`json`/`text`), 수준 | `json`, `INFO` |
| `TVE_MFA_REQUIRED_ROLES` | 2단계 인증 필수 역할 (쉼표 구분, 빈 값이면 선택) | `admin` |
| `TVE_FORCE_PASSWORD_CHANGE`, `TVE_PASSWORD_MAX_DAYS` | 관리자가 만든 계정의 첫 로그인 변경 강제, 비밀번호 만료(일) | `1`, 없음 |
| `TVE_OIDC_*` | 기관 통합 로그인 (ISSUER, CLIENT_ID, CLIENT_SECRET, REDIRECT_URI, USERNAME_CLAIM) | 없음 |
| `TVE_AV_URL`, `TVE_AV_FAIL_OPEN` | 백신 주소(`clamd://호스트:3310`), 검사 불가 시 허용 여부 | 없음, `0` |
| `TVE_PII_MASK` | 추출 텍스트의 개인정보 가림 | `0` |
| `TVE_REFPACK_TRUSTED_KEYS` | 기준 데이터 팩 서명 공개키 (base64, 쉼표 구분) | 없음 |

운영 배포는 [설치 안내](../docs/ops/deployment.md)를 따른다. `tve-admin check`가 운영 설정 미비(키 미설정, SQLite, 인라인 작업 등)를 잡아낸다.

### 사용 흐름

1. 평가자가 프로젝트를 만들고 자료를 올린다. 자료 화면에서 구절을 **근거로 등록**하면(신뢰도 A·B·C) 보고서 문장에 그 근거를 달 수 있다. 잘못 올린 자료는 지우고 원본은 내려받을 수 있다 (열람 기록).
2. 프로젝트 화면의 **평가 기본사항**에 의뢰자·평가범위·가치 기준·평가방법 선택 사유·제한조건을 적는다 (운영지침 제71조 보고서 필수 기재사항, 비면 QA 오류). 평가자 자격·경력은 각자 `내 계정`에, 기관장 성명은 관리자의 기관 정보에 적는다.
3. 입력 화면에서 섹션별로 입력한다. 방법·모델을 고르거나 평가방법을 켜면 관련 칸이 바로 보인다 (`static/inputs.js`, 스크립트 없이도 동작). 파라미터 확정 → 가치 산정 → 보고서 초안.
4. 검토자는 **내부 품질관리 점검표**(기본은 실무가이드 <표 8> 16개 항목, 관리자가 기관 점검표로 바꿀 수 있다)를 적합·보완·해당 없음으로 채워야 검토를 통과시킬 수 있다. 항목 옆에 자동 점검 결과를 참고로 보여 준다. 보완 항목이 있으면 의견과 함께 **반려**한다 (반려하면 검토·승인을 다시 한다). 승인자는 검토한 그 보고서일 때만 최종 승인하거나 반려한다. 승인자가 발행하면 보고서 번호(관리자가 기관 정보에서 정한 형식, 연도별 일련번호)·서명란이 들어가고 평가가 잠긴다. 점검표 A5에는 유사 과거 평가 대비 가정 범위가 참고로 나온다. 바꿀 것이 있으면 개정판을 만든다.
5. 감사자는 `/audit`에서 감사 기록을 거른다 (열람도 기록된다).
6. 여러 평가자가 함께 쓸 때는 작성자가 프로젝트 화면 **참여 평가자**에 사람을 넣고, 보고서 화면 아래 **섹션 담당** 표에서 섹션마다 담당 평가자를 정한다 (보고서 화면 왼쪽 목차에 섹션별 QA 오류·승인·담당이 보인다). 담당이 정해진 섹션은 담당자와 작성자만 고치고, 담당자의 할 일에 "담당 섹션 승인"이 나온다. 프로젝트 화면 **결재선**에서 이 건의 검토자와 최종 승인자를 지정하면 그 사람만 결재한다. 관리자는 평가기관 정보 → **결재 정책**에서 필요한 검토자 수(복수 검토)와 결재선 지정 필수 여부를 정한다.
7. 첫 화면 **내 할 일**에 역할별로 다음 단계가 나온다: 평가자는 작성·반려 보완·QA 오류, 검토자는 검토·재검토, 승인자는 최종 승인·발행. 작성·수정한 사람에게는 검토가, 검토한 사람에게는 승인이 나오지 않는다. 프로젝트 화면 맨 위 **지금 할 일**에는 그 평가에서 내가 할 일과 어디서 하는지(바로 가기), QA 오류가 나오고, 내 차례가 아니면 누구 차례인지 나온다.
8. 과거 건을 다시 평가할 때는 프로젝트 화면 **과거 보고서 대조**에 그 보고서의 핵심 수치를 적는다. 항목별 차이와 대조할 입력이 나온다. 가치 산정 칸의 **유사 과거 평가와 가정 비교**에서는 IPC·업종·평가명이 비슷한 과거 평가와, 이번 가정이 그 범위 안에 있는지를 본다 (검토 때 차이의 까닭을 확인하는 용도).
9. 파일럿 동안 참여자는 프로젝트 화면 **작업 시간**에 시간을 적고, 평가자는 기존 방식 예상 시간을 한 번 적는다. 쓸모없는 초안 문장은 보고서 편집 화면에서 **지운다** (지운 문장 기록에 남는다). 관리자·감사자는 **파일럿 지표**(`/admin/pilot`, CSV)에서 성공 기준을 본다. 지표 정의는 [파일럿 지표 안내](../docs/ops/pilot-metrics.md).

브라우저 E2E (시연 데이터가 있는 서버에서): `cd e2e && npm install && node inputs.e2e.mjs && node forms.e2e.mjs && node workflow.e2e.mjs`. `forms`는 저장 실패·로그인 만료 때 적은 내용이 남는지 본다. `workflow`는 평가자·검토자·승인자 창을 따로 띄워 세 목적 각각 발행·개정까지 진행한다.

처음 접속하면 관리자 계정을 만드는 화면이 나온다. 관리자가 평가자·검토자·승인자를 만든다. 평가를 작성한 사람은 그 평가를 검토·승인할 수 없다.

관리자의 **기관** 화면(`/admin/institution`)에서 기관에 맞게 바꾸는 것:

- 기관명·기관장 성명·평가 자격, 보고서 양식(DOCX)
- **평가 기본사항 기본 문구**: 가치 기준, 적용 법규·기준(일반·현물출자), 제반 가정 및 제한조건. 새로 만드는 평가부터 적용되고, 비운 칸은 내장 문구를 쓴다.
- **계산 방식 기본값**: 가이드가 산식을 정하지 않아 고를 수 있게 한 다섯 가지 계산 방식. 평가자가 입력 화면에서 고르지 않으면 이 값이 들어가고, 값이 입력에 적히므로 나중에 바꿔도 이미 저장한 평가는 그대로다.
- **품질관리 점검표**: `# 구분` 줄과 `ID: 점검 내용 [자동:참고]` 줄로 적는다. 검토 기록은 당시 점검표를 함께 남기므로, 점검표를 바꿔도 지난 기록은 그대로 읽힌다. "기본 점검표로 되돌리기"로 실무가이드 <표 8>로 돌아간다.

관리자의 **준비 점검** 화면(`/admin/readiness`)은 파일럿·운영을 시작하기 전에 빠진 설정(기관명·기관장·자격, 역할별 계정, 평가자 자격·경력, 2단계 인증, 기준표 검증 상태, 운영 설정, 감사 체인)을 한 번에 보여 주고 설정 화면으로 보낸다.
