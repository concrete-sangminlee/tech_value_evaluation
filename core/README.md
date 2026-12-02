# tve-core: 워크벤치 코어

가치산정 엔진([engine/](../engine/README.md)) 밖의 서버 기능을 모은 패키지다. 구성 근거는 [ADR-0006](../docs/decisions/0006-core-package-and-ui.md), 전체 계획은 [Phase B](../docs/PHASE_B.md)에 있다.

| 모듈 | 내용 | 마일스톤 |
|---|---|---|
| `security` | 데이터 등급 C1 공개 / C2 내부 / C3 기밀 | M2 |
| `documents` | 업로드 안전 점검, 형식 판별, PDF·DOCX·XLSX·HWPX·TXT 파싱(앵커 포함), HWP 변환, 유형 분류 | M2 |
| `evidence` | 근거 모델, 인용 검증기 (원문 대조, 숫자 불일치 거부) | M2 |
| `search` | 프로젝트 문서 BM25 검색 (한국어 음절 2-gram) | M2 |
| `financials` | 재무제표 구조화, 엔진 입력(비율·직전 연도 매출) 제안 | M2 |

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
