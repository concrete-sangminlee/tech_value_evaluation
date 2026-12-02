# 외부 데이터 커넥터

> 확인일: 2026-12-02 (각 기관 공식 개발 가이드, ECOS는 공식 샘플 키로 실제 호출)
> 구현: `core/src/tve_core/connectors/public_data.py` · 보안: [security.md](../architecture/security.md) §4.2

모든 커넥터는 외부 연동 프록시를 거친다. 프록시는 다음을 처리한다.

- 허용 호스트만 통과시킨다.
- 쿼리에 기밀어가 있으면 차단한다.
- 인증 키를 기록에서 가린다.
- 응답 스냅샷과 감사 로그를 남긴다.
- 폐쇄망 프로파일에서는 외부 호출을 끈다.

조회 결과 레코드는 출처 유형 "DB", 신뢰도 A 근거로 등록된다. 에이전트는 그 `evidence_id`로 제안에 인용한다.

## 인증 키 (환경 변수)

| 변수 | 기관 | 발급 |
|---|---|---|
| `TVE_DART_API_KEY` | 금융감독원 OpenDART | opendart.fss.or.kr 회원 가입 후 발급 (40자) |
| `TVE_KIPRIS_ACCESS_KEY` | 한국특허정보원 KIPRIS Plus | plus.kipris.or.kr (유료 서비스 포함) |
| `TVE_KIPRIS_SERVICE_KEY` | KIPRIS Plus `kipo-api` 체계 | 없으면 ACCESS_KEY를 쓴다 [확인] |
| `TVE_KIPRIS_BASE_URL` | KIPRIS Plus 기본 주소 | 기본 `https://plus.kipris.or.kr`. 문서 샘플은 http |
| `TVE_KOSIS_API_KEY` | 통계청 KOSIS | kosis.kr/openapi |
| `TVE_ECOS_API_KEY` | 한국은행 ECOS | ecos.bok.or.kr/api |

## 에이전트 도구 ↔ API

| 도구 | API | 엔드포인트 |
|---|---|---|
| `disclosure_financials` | OpenDART 단일회사 주요계정 | `GET /api/fnlttSinglAcnt.json?crtfc_key&corp_code&bsns_year&reprt_code` |
| (커넥터) | OpenDART 전체 재무제표 | `GET /api/fnlttSinglAcntAll.json` (+ `fs_div` OFS/CFS) |
| (커넥터) | OpenDART 기업개황 | `GET /api/company.json?crtfc_key&corp_code` |
| (커넥터) | OpenDART 고유번호 | `GET /api/corpCode.xml` → ZIP(XML) |
| `patent_lookup` | KIPRIS 서지상세 + 행정처리 | `/kipo-api/kipi/patUtiModInfoSearchSevice/getBibliographyDetailInfoSearch?applicationNumber&ServiceKey`, `/openapi/rest/patUtiModInfoSearchSevice/patentLegalStatusInfo?applicationNumber&accessKey` |
| `patent_claims` | KIPRIS 청구항 | `/openapi/rest/patUtiModInfoSearchSevice/patentClaimInfo` |
| `patent_citations` | KIPRIS 인용·피인용 | `/openapi/rest/CitationService/citationInfoV3?applicationNumber`, `/openapi/rest/CitingService/citingInfo?standardCitationApplicationNumber` |
| `statistics_search` | KOSIS 통합검색 | `GET /openapi/statisticsSearch.do?method=getList&apiKey&searchNm&format=json&jsonVD=Y` |
| `statistics_data` | KOSIS 통계자료 | `GET /openapi/Param/statisticsParameterData.do?method=getList&orgId&tblId&itmId&objL1&prdSe&startPrdDe&endPrdDe` |
| `interest_rates` | ECOS 통계 조회 | `GET /api/StatisticSearch/{키}/json/kr/{시작}/{끝}/{통계표}/{주기}/{시작시점}/{끝시점}/{항목}` |

## 확인된 응답 형식

| API | 정상 | 데이터 없음 | 오류 |
|---|---|---|---|
| OpenDART | `status "000"`, `list[]` (금액은 쉼표 문자열) | `status "013"` | `010` 미등록 키, `020` 요청 한도 초과 등 |
| KIPRIS `kipo-api` | `header.successYN=Y`, `resultCode=00`, `body/item/...` | | `successYN=N` |
| KIPRIS `openapi/rest` | `body/items/{항목}` | | resultCode 값 미확인 |
| KOSIS | 최상위 JSON 배열 (`PRD_DE`, `DT`, `UNIT_NM` …) | `err "30"` | `{"err": "11", "errMsg": …}` 등 |
| ECOS | `StatisticSearch.row[]` (`TIME`, `DATA_VALUE` 문자열) | `RESULT.CODE "INFO-200"` | `INFO-100` 잘못된 키 등 |

## 자주 쓰는 코드

- **OpenDART `reprt_code`**: 11011 사업보고서, 11012 반기, 11013 1분기, 11014 3분기. 재무정보는 2015년 이후만 제공된다.
- **ECOS 국고채 수익률**

  | 구분 | 통계표 | 주기 | 국고채 3년 | 국고채 10년 |
  |---|---|---|---|---|
  | 일별 | `817Y002` | D | `010200000` | `010210000` |
  | 월·분기·연 | `721Y001` | M/Q/A | `5020000` | `5050000` |

## 미확인 항목 (실제 키로 호출해 확인할 것)

1. OpenDART 고유번호 ZIP 안 XML 파일명과 루트 태그. 커넥터는 첫 `.xml` 파일에서 `list` 요소를 읽는다.
2. KIPRIS `kipo-api` 체계의 `ServiceKey`가 KIPRIS Plus accessKey와 같은지, 공공데이터포털 키인지.
3. KIPRIS `openapi/rest` 체계의 resultCode 값, https 지원 여부, IPC 행의 필드명(`ipcNumber`로 가정).
4. KOSIS `jsonVD` 의미, 통계자료 응답 원문 샘플.
5. ECOS 오류 코드 전체 목록, 주기 코드 전체 목록.

키를 발급받으면 커넥터별로 실제 호출 1건씩을 돌려 위 항목을 확인하고, 이 문서와 테스트 픽스처를 갱신한다.
