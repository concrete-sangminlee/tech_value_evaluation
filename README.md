# 기술가치평가 AI 에이전트

지정 평가기관의 평가자가 **공식 기술가치평가 보고서**를 빠르고 방어 가능하게 만들도록 돕는 AI 워크벤치입니다. 자료 수집 → 기술성·시장성·사업성 분석 → 가치 산정 → 보고서 작성 → 검토를 지원합니다.

> 현재 단계: **Phase Z 완료** (실제 PDF·한글·엑셀 재무제표로 자료 읽기 확인 [Phase Z](docs/PHASE_Z.md), [변경 내역](CHANGELOG.md)). IP 담보·기술이전·현물출자 평가를 자료 업로드부터 보고서(DOCX·HWPX)·수식 보존 엑셀까지 처리하고, 기술요소법·로열티공제법(모델 Ⅰ·Ⅱ)·rNPV·원가접근법·시장접근법(거래사례비교법)과 복수 방법 결론을 지원한다. 유사기업 재무정보로 비용 비율을 정할 수 있다. 가이드가 산식을 정하지 않은 계산 방식(시장접근법 조정, 진부화 차감 순서, 준비기간 운전자본 등)은 선택지로 두고 기관이 기본값을 정한다. 보고서 개요는 실제 결론 방식(가중평균·채택·평가자 결정)과 적용한 방법을 그대로 적고, 보고서는 운영지침 제71조의 필수 기재사항(의뢰자·평가범위·가치 기준·방법 선택 사유·제한조건·평가자 적격성·기관장 서명란)을 담고, 기관이 기본 문구, 품질관리 점검표, 보고서 번호 체계(연도별 일련번호)를 자기 기준으로 바꿔 쓸 수 있다. 파일럿 성공 기준(작업 시간 절감, 초안 활용도, 인용 검증 통과율, 보안 기록)을 관리자 화면과 명령줄에서 바로 뽑고, 운영 준비 점검 화면으로 빠진 기관 설정을 찾는다. 과거 발행 보고서를 다시 평가하면 핵심 수치를 항목별로 대조하고, 비슷한 기술의 과거 평가와 가정(수명·할인율·기여도·로열티율) 범위를 비교하고 그 평가에서 쓴 거래사례·유사기업을 후보로 보이며, 첫 화면에서 역할별 할 일을 본다. 여러 평가자가 보고서 섹션을 나눠 맡을 수 있다. 또한 평가마다 검토자·승인자를 지정하는 결재선과 복수 검토를 포함한 검토·반려·승인·발행·개정 결재 흐름, 자료 구절 근거 등록, 감사자 화면을 갖췄다. 세 목적 전체 흐름을 브라우저 E2E로 CI에서 확인한다. 다음 단계는 실제 API 키 검증, 도메인 자문 검토, 파일럿 기관 적용
> 평가 목적 지원 순서: IP 담보 → 기술이전 → 현물출자

## 구성

| 디렉터리 | 내용 |
|---|---|
| [engine/](engine/README.md) | 가치산정 엔진 (Python): 기술요소법, 로열티공제법 모델 Ⅰ·Ⅱ, rNPV, 원가접근법, 복수 방법 결론, 현물출자 점검, 계산 추적, 민감도·시나리오, 수식 보존 엑셀 |
| [core/](core/README.md) | 워크벤치 코어 (Python): 문서·근거, LLM 게이트웨이, 에이전트, 보고서, 평가 그래프, 웹 워크벤치 |
| [deploy/](docs/ops/deployment.md) | 컨테이너 이미지, docker compose, 백업·복원 스크립트 |
| [docs/](docs/PLAN.md) | 사업·제품 계획, 아키텍처, 도메인 조사, 의사결정 기록 |

## 원칙

- AI는 초안과 근거를 만들고, 판단과 서명은 평가자가 합니다.
- 숫자는 LLM이 아니라 테스트된 계산 엔진이 계산합니다.
- 모든 수치와 주장에는 원문 대조로 검증된 출처가 있어야 합니다.
- 의뢰기업 자료는 고객이 승인한 경계 밖으로 나가지 않습니다 (국내 처리·폐쇄망 지원).

## 문서

| 문서 | 내용 |
|---|---|
| [docs/PLAN.md](docs/PLAN.md) | 사업·제품 계획 (v0.2) |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 마일스톤별 완료 정의, 의사결정 체크포인트 |
| [docs/PHASE_B.md](docs/PHASE_B.md) | Phase B(M2~M9) 실행 계획과 진행 기록 |
| [docs/PHASE_C.md](docs/PHASE_C.md) | Phase C 고도화 계획 (파일럿 준비 → 파일럿 → 확장) |
| [docs/PHASE_D.md](docs/PHASE_D.md) | Phase D 방법론 확장(로열티공제법 모델 Ⅱ·rNPV·원가접근법)과 기관 업무 지원 |
| [docs/PHASE_E.md](docs/PHASE_E.md) | Phase E 실무 투입 품질 (보안 시정·계산 정확성·사용 흐름) |
| [docs/PHASE_F.md](docs/PHASE_F.md) | Phase F 보고서 기재 기준(운영지침 제71조)과 내부 품질관리 점검표 |
| [docs/PHASE_G.md](docs/PHASE_G.md) | Phase G 기관 맞춤(기본 문구·점검표)과 저장소 정비 |
| [docs/PHASE_H.md](docs/PHASE_H.md) | Phase H 파일럿 준비와 성과 측정 (초안 문장 삭제·작업 시간·지표·준비 점검) |
| [docs/PHASE_I.md](docs/PHASE_I.md) | Phase I 과거 건 대조(산정 결과 일치)와 할 일 목록 |
| [docs/PHASE_J.md](docs/PHASE_J.md) | Phase J 진행 단계 수와 유사 과거 평가 추천 |
| [docs/PHASE_K.md](docs/PHASE_K.md) | Phase K 기관 보고서 번호 체계와 검토 점검표의 유사 사례 참고 |
| [docs/PHASE_L.md](docs/PHASE_L.md) | Phase L 보고서 섹션 담당 평가자와 화면 정비 |
| [docs/PHASE_M.md](docs/PHASE_M.md) | Phase M 결재선 지정·기관 결재 정책·복수 검토 |
| [docs/PHASE_N.md](docs/PHASE_N.md) | Phase N 실사용 다듬기 (지금 할 일, 화면 정리) |
| [docs/PHASE_O.md](docs/PHASE_O.md) | Phase O 보고서 화면 다듬기 (목차, 섹션 담당 표) |
| [docs/domain/advisory_questions.md](docs/domain/advisory_questions.md) | 도메인 자문 질문지 (산식·보고서 관행·점검 기준의 [확인] 항목 모음) |
| [docs/PHASE_Q.md](docs/PHASE_Q.md) | Phase Q 자문 답 반영 준비 (계산 방식 선택지와 기관 기본값) |
| [docs/PHASE_R.md](docs/PHASE_R.md) | Phase R 보고서 서술 정합성 (결론 문장, 계산 방식 서술, 민감도 표) |
| [docs/PHASE_S.md](docs/PHASE_S.md) | Phase S IP 담보·현물출자 보고서 정합성 (보수적 하한, 제목, 민감도 표, 문장 점검 테스트) |
| [docs/PHASE_T.md](docs/PHASE_T.md) | Phase T 엑셀·화면 결과 표시 정합성 (방법 이름, 결론 미정 표시, 로열티 민감도) |
| [docs/PHASE_U.md](docs/PHASE_U.md) | Phase U 덜 쓰는 평가 조합 (외부 방법 근거·표시, 음수 결과 경고, 경고 문구) |
| [docs/PHASE_V.md](docs/PHASE_V.md) | Phase V 입력 화면 값 보존 (정확한 자릿수, 줄 한도 제거, 빈칸 알림, 저장 실패 시 값 유지) |
| [docs/PHASE_W.md](docs/PHASE_W.md) | Phase W 나머지 화면 값 보존 (저장 실패, 로그인 만료, 동시 편집, 저장하지 않은 내용 확인) |
| [docs/PHASE_X.md](docs/PHASE_X.md) | Phase X 전 영역 점검 (AI 분석 경로, 계산과 출력물, 자료 읽기, 운영) |
| [docs/PHASE_Y.md](docs/PHASE_Y.md) | Phase Y 실제 재무제표로 확인 (감사보고서·사업보고서·결산공고) |
| [docs/PHASE_Z.md](docs/PHASE_Z.md) | Phase Z 실제 한글·엑셀 파일로 확인 |
| [docs/PHASE_AA.md](docs/PHASE_AA.md) | Phase AA 분석·근거·보고서 고도화 (진행 중) |
| [docs/PHASE_P.md](docs/PHASE_P.md) | Phase P 시장접근법·유사기업 (거래사례비교법, 유사기업 재무정보, 후보 추천) |
| [CHANGELOG.md](CHANGELOG.md) | 단계별 변경 내역과 PR 번호 |
| [docs/architecture/system.md](docs/architecture/system.md) | 시스템 아키텍처 |
| [docs/architecture/security.md](docs/architecture/security.md) | 보안 아키텍처 |
| [docs/domain/purposes.md](docs/domain/purposes.md) | 평가 목적별 요건 (IP 담보, 기술이전, 현물출자) |
| [docs/domain/methodology.md](docs/domain/methodology.md) | 평가 방법론과 엔진 구현 범위 |
| [docs/domain/market.md](docs/domain/market.md) | 경쟁 환경, 시장 규모 |
| [docs/domain/regulatory.md](docs/domain/regulatory.md) | 규제·보안 요건, LLM 데이터 소재지 |
| [docs/domain/glossary.md](docs/domain/glossary.md) | 용어집 |
| [docs/discovery/interview-guide.md](docs/discovery/interview-guide.md) | 고객 인터뷰 가이드 |
| [docs/security/design.md](docs/security/design.md) | 보안 설계서 (구현 현황), [점검표 응답](docs/security/checklist-answers.md) |
| [docs/ops/deployment.md](docs/ops/deployment.md) | 설치 안내, [운영 런북](docs/ops/runbook.md) |
| [docs/ops/pilot-metrics.md](docs/ops/pilot-metrics.md) | 파일럿 지표 정의와 읽는 법 |
| [docs/business/pilot-proposal.md](docs/business/pilot-proposal.md) | 파일럿 제안서, [자문 모집](docs/business/advisor-outreach.md) |
| [docs/decisions/](docs/decisions/) | 의사결정 기록 (ADR-0001 ~ 0006) |
