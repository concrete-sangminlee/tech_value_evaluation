"""공공 데이터 API 커넥터: OpenDART, KIPRIS Plus, KOSIS, 한국은행 ECOS.

형식은 각 기관의 공식 개발 가이드로 확인했다 (2026-12-02, docs/domain/connectors.md).
인증 키는 환경 변수로만 받고, 모든 호출은 외부 연동 프록시(허용 목록·기밀어 필터·스냅샷)를
지난다. 응답 레코드는 근거(Evidence, DB 출처, 신뢰도 A)로 등록되어 에이전트가 evidence_id로
인용한다.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections.abc import Iterator
from typing import Any, Literal

from defusedxml import ElementTree as SafeET
from pydantic import BaseModel, Field

from ..agents.context import AgentContext
from ..agents.tools import Tool, ToolOutput, error, ok
from ..evidence.models import Evidence, Reliability, SourceType
from ..security import DataClass
from .base import ConnectorError, EgressProxy, ExternalSnapshot, api_key

PUBLIC_DATA_HOSTS = ["opendart.fss.or.kr", "plus.kipris.or.kr", "kosis.kr", "ecos.bok.or.kr"]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def xml_to_obj(elem: Any) -> Any:
    """단순 XML → dict/list/str. 같은 이름의 자식이 여럿이면 목록으로 모은다."""
    children = list(elem)
    if not children:
        return (elem.text or "").strip()
    out: dict[str, Any] = {}
    for child in children:
        key = _local(child.tag)
        value = xml_to_obj(child)
        if key in out:
            if not isinstance(out[key], list):
                out[key] = [out[key]]
            out[key].append(value)
        else:
            out[key] = value
    return out


def as_dict(value: Any) -> dict[str, Any]:
    """빈 요소(빈 문자열)나 예상과 다른 형식이면 빈 dict로 본다."""
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    return value if isinstance(value, list) else [value]


def parse_amount(text: str | None) -> float | None:
    """OpenDART 금액 문자열("9,999,999,999", "-", "")을 숫자로."""
    if text is None:
        return None
    t = text.strip().replace(",", "")
    if t in {"", "-"}:
        return None
    try:
        return float(t)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# OpenDART
# ---------------------------------------------------------------------------

DART_BASE = "https://opendart.fss.or.kr/api"
DART_KEY_ENV = "TVE_DART_API_KEY"
REPORT_CODES = {"annual": "11011", "half": "11012", "q1": "11013", "q3": "11014"}
_DART_NO_DATA = "013"


class DartConnector:
    def __init__(self, egress: EgressProxy, key_env: str = DART_KEY_ENV) -> None:
        self.egress, self.key_env = egress, key_env

    def _json(self, path: str, params: dict[str, str]) -> tuple[dict[str, Any], ExternalSnapshot]:
        snap = self.egress.get(
            "OpenDART",
            f"{DART_BASE}/{path}",
            {**params, "crtfc_key": api_key(self.key_env)},
            secret_params=["crtfc_key"],
            query_params=["corp_code"],
        )
        data = as_dict(json.loads(snap.body))
        status = str(data.get("status", ""))
        if status not in ("000", _DART_NO_DATA):
            raise ConnectorError(f"OpenDART 오류 {status}: {data.get('message', '')}")
        return data, snap

    def financials(
        self, corp_code: str, year: int, report: str = "annual", fs_div: str | None = None
    ) -> tuple[list[dict[str, Any]], ExternalSnapshot]:
        """주요계정(fs_div 없음) 또는 전체 재무제표(fs_div=OFS|CFS)."""
        if not re.fullmatch(r"\d{8}", corp_code):
            raise ConnectorError("corp_code는 8자리 숫자입니다")
        if year < 2015:
            raise ConnectorError("OpenDART 재무정보는 2015년 이후만 제공됩니다")
        params = {
            "corp_code": corp_code,
            "bsns_year": str(year),
            "reprt_code": REPORT_CODES[report],
        }
        path = "fnlttSinglAcnt.json"
        if fs_div:
            params["fs_div"] = fs_div
            path = "fnlttSinglAcntAll.json"
        data, snap = self._json(path, params)
        return [r for r in as_list(data.get("list")) if isinstance(r, dict)], snap

    def company(self, corp_code: str) -> tuple[dict[str, Any], ExternalSnapshot]:
        data, snap = self._json("company.json", {"corp_code": corp_code})
        return data, snap

    def corp_codes(self) -> Iterator[dict[str, str]]:
        """고유번호 ZIP(XML)을 받아 회사 목록을 낸다. ZIP 안 XML 파일명은 고정되지 않았다고 본다."""
        _, raw = self.egress.get_bytes(
            "OpenDART",
            f"{DART_BASE}/corpCode.xml",
            {"crtfc_key": api_key(self.key_env)},
            secret_params=["crtfc_key"],
        )
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            name = next((n for n in zf.namelist() if n.lower().endswith(".xml")), None)
            if name is None:
                raise ConnectorError("OpenDART 고유번호 파일에 XML이 없습니다")
            root = SafeET.fromstring(zf.read(name))
        for item in root.iter():
            if _local(item.tag) == "list":
                yield {_local(c.tag): (c.text or "").strip() for c in item}


# ---------------------------------------------------------------------------
# KIPRIS Plus
# ---------------------------------------------------------------------------

# 문서 샘플은 http지만 키가 평문으로 나가므로 https를 기본으로 한다.
# https가 안 되면 TVE_KIPRIS_BASE_URL로 바꾼다.
KIPRIS_BASE_ENV = "TVE_KIPRIS_BASE_URL"
KIPRIS_DEFAULT_BASE = "https://plus.kipris.or.kr"
KIPRIS_ACCESS_KEY_ENV = "TVE_KIPRIS_ACCESS_KEY"  # /openapi/rest 체계 (accessKey)
KIPRIS_SERVICE_KEY_ENV = (
    "TVE_KIPRIS_SERVICE_KEY"  # /kipo-api 체계 (ServiceKey). 없으면 accessKey 사용
)


def normalize_application_number(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) != 13:
        raise ConnectorError(f"출원번호는 13자리 숫자여야 합니다: {value}")
    return digits


class KiprisConnector:
    def __init__(self, egress: EgressProxy) -> None:
        import os

        self.egress = egress
        self.base = (os.environ.get(KIPRIS_BASE_ENV) or KIPRIS_DEFAULT_BASE).rstrip("/")

    def _xml(
        self, path: str, params: dict[str, str], key_param: str
    ) -> tuple[Any, ExternalSnapshot]:
        import os

        if key_param == "ServiceKey":
            key = os.environ.get(KIPRIS_SERVICE_KEY_ENV) or api_key(KIPRIS_ACCESS_KEY_ENV)
        else:
            key = api_key(KIPRIS_ACCESS_KEY_ENV)
        snap = self.egress.get(
            "KIPRIS Plus",
            f"{self.base}{path}",
            {**params, key_param: key},
            secret_params=[key_param],
            query_params=["applicationNumber", "standardCitationApplicationNumber"],
        )
        root = SafeET.fromstring(snap.body.encode("utf-8"))
        obj = xml_to_obj(root)
        header = obj.get("header", {}) if isinstance(obj, dict) else {}
        if isinstance(header, dict) and header.get("successYN") == "N":
            raise ConnectorError(
                f"KIPRIS 오류 {header.get('resultCode')}: {header.get('resultMsg')}"
            )
        return obj, snap

    def bibliography(self, application_number: str) -> tuple[dict[str, Any], ExternalSnapshot]:
        number = normalize_application_number(application_number)
        obj, snap = self._xml(
            "/kipo-api/kipi/patUtiModInfoSearchSevice/getBibliographyDetailInfoSearch",
            {"applicationNumber": number},
            "ServiceKey",
        )
        item = as_dict(as_dict(as_dict(obj).get("body")).get("item"))
        if not item:
            raise ConnectorError(
                f"KIPRIS에서 출원번호 {number}를 찾지 못했습니다 (미공개 또는 오류)"
            )
        return item, snap

    def _items(
        self, path: str, params: dict[str, str], name: str
    ) -> tuple[list[Any], ExternalSnapshot]:
        obj, snap = self._xml(path, params, "accessKey")
        items = as_dict(as_dict(as_dict(obj).get("body")).get("items"))
        return as_list(items.get(name)), snap

    def claims(self, application_number: str) -> tuple[list[str], ExternalSnapshot]:
        number = normalize_application_number(application_number)
        rows, snap = self._items(
            "/openapi/rest/patUtiModInfoSearchSevice/patentClaimInfo",
            {"applicationNumber": number},
            "claimInfo",
        )
        claims = [
            _strip_tags(r.get("claim", "")) if isinstance(r, dict) else _strip_tags(str(r))
            for r in rows
        ]
        return [c for c in claims if c], snap

    def legal_status(
        self, application_number: str
    ) -> tuple[list[dict[str, Any]], ExternalSnapshot]:
        number = normalize_application_number(application_number)
        rows, snap = self._items(
            "/openapi/rest/patUtiModInfoSearchSevice/patentLegalStatusInfo",
            {"applicationNumber": number},
            "legalStatusInfo",
        )
        return [r for r in rows if isinstance(r, dict)], snap

    def citations(self, application_number: str) -> tuple[list[dict[str, Any]], ExternalSnapshot]:
        """이 특허가 인용한 문헌 (후방 인용)."""
        number = normalize_application_number(application_number)
        rows, snap = self._items(
            "/openapi/rest/CitationService/citationInfoV3",
            {"applicationNumber": number},
            "citationInfoV3",
        )
        return [r for r in rows if isinstance(r, dict)], snap

    def citing(self, application_number: str) -> tuple[list[dict[str, Any]], ExternalSnapshot]:
        """이 특허를 인용한 특허 (피인용). 파라미터 이름이 다르다."""
        number = normalize_application_number(application_number)
        rows, snap = self._items(
            "/openapi/rest/CitingService/citingInfo",
            {"standardCitationApplicationNumber": number},
            "citingInfo",
        )
        return [r for r in rows if isinstance(r, dict)], snap


def _ipc_text(row: Any) -> str:
    """IPC 행에서 분류 기호를 꺼낸다. 필드명이 ipcNumber가 아니면 첫 값을 쓴다 [확인]."""
    if isinstance(row, dict):
        return str(row.get("ipcNumber") or next((v for v in row.values() if v), ""))
    return str(row)


def _strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


# ---------------------------------------------------------------------------
# KOSIS
# ---------------------------------------------------------------------------

KOSIS_BASE = "https://kosis.kr/openapi"
KOSIS_KEY_ENV = "TVE_KOSIS_API_KEY"


class KosisConnector:
    def __init__(self, egress: EgressProxy, key_env: str = KOSIS_KEY_ENV) -> None:
        self.egress, self.key_env = egress, key_env

    def _rows(
        self, path: str, params: dict[str, str], query: list[str]
    ) -> tuple[list[dict[str, Any]], ExternalSnapshot]:
        snap = self.egress.get(
            "KOSIS",
            f"{KOSIS_BASE}/{path}",
            {
                **params,
                "method": "getList",
                "format": "json",
                "jsonVD": "Y",
                "apiKey": api_key(self.key_env),
            },
            secret_params=["apiKey"],
            query_params=query,
        )
        data = json.loads(snap.body)
        if isinstance(data, dict) and "err" in data:
            if str(data["err"]) == "30":  # 결과 없음
                return [], snap
            raise ConnectorError(f"KOSIS 오류 {data['err']}: {data.get('errMsg', '')}")
        if not isinstance(data, list):
            raise ConnectorError("KOSIS 응답 형식이 예상과 다릅니다")
        return [r for r in data if isinstance(r, dict)], snap

    def search(
        self, keyword: str, count: int = 10
    ) -> tuple[list[dict[str, Any]], ExternalSnapshot]:
        return self._rows(
            "statisticsSearch.do",
            {"searchNm": keyword, "resultCount": str(count), "sort": "RANK"},
            ["searchNm"],
        )

    def data(
        self,
        org_id: str,
        tbl_id: str,
        itm_id: str,
        obj_l1: str,
        prd_se: str,
        start: str,
        end: str,
        obj_l2: str | None = None,
    ) -> tuple[list[dict[str, Any]], ExternalSnapshot]:
        params = {
            "orgId": org_id,
            "tblId": tbl_id,
            "itmId": itm_id,
            "objL1": obj_l1,
            "prdSe": prd_se,
            "startPrdDe": start,
            "endPrdDe": end,
        }
        if obj_l2:
            params["objL2"] = obj_l2
        # 모델이 정한 값은 모두 기밀어 검사 대상이다. 'ALL'은 도구의 기본값이라 뺀다.
        checked = [k for k, v in params.items() if k != "prdSe" and v != "ALL"]
        return self._rows("Param/statisticsParameterData.do", params, checked)


# ---------------------------------------------------------------------------
# 한국은행 ECOS
# ---------------------------------------------------------------------------

ECOS_BASE = "https://ecos.bok.or.kr/api"
ECOS_KEY_ENV = "TVE_ECOS_API_KEY"

# 공식 항목 목록 호출로 확인한 국고채 코드
TREASURY: dict[tuple[str, str], tuple[str, str]] = {
    ("3y", "D"): ("817Y002", "010200000"),
    ("10y", "D"): ("817Y002", "010210000"),
    ("3y", "M"): ("721Y001", "5020000"),
    ("10y", "M"): ("721Y001", "5050000"),
    ("3y", "A"): ("721Y001", "5020000"),
    ("10y", "A"): ("721Y001", "5050000"),
}


class EcosConnector:
    def __init__(self, egress: EgressProxy, key_env: str = ECOS_KEY_ENV) -> None:
        self.egress, self.key_env = egress, key_env

    def series(
        self, stat_code: str, cycle: str, start: str, end: str, item_code: str, max_rows: int = 1000
    ) -> tuple[list[dict[str, Any]], ExternalSnapshot]:
        key = api_key(self.key_env)
        parts = [key, "json", "kr", "1", str(max_rows), stat_code, cycle, start, end, item_code]
        url = f"{ECOS_BASE}/StatisticSearch/" + "/".join(parts)
        snap = self.egress.get("ECOS", url, {}, secret_path=key)
        data = as_dict(json.loads(snap.body))
        if "RESULT" in data:
            result = as_dict(data["RESULT"])
            code = result.get("CODE", "")
            if code == "INFO-200":  # 해당 데이터 없음
                return [], snap
            raise ConnectorError(f"ECOS 오류 {code}: {result.get('MESSAGE', '')}")
        rows = as_list(as_dict(data.get("StatisticSearch")).get("row"))
        return [r for r in rows if isinstance(r, dict)], snap


# ---------------------------------------------------------------------------
# 에이전트 도구
# ---------------------------------------------------------------------------


def _evidence(
    ctx: AgentContext, database: str, query: str, quote: str, snap: ExternalSnapshot
) -> Evidence:
    return ctx.register(
        Evidence(
            id=ctx.new_id("ev"),
            source_type=SourceType.DATABASE,
            reliability=Reliability.A,
            database=database,
            query=query,
            quote=quote,
            retrieved_at=snap.retrieved_at,
            note=f"스냅샷 {snap.id} (sha256 {snap.sha256[:12]})",
        )
    )


def _join(row: dict[str, Any], *keys: str) -> str:
    return " ".join(str(row.get(k, "") or "") for k in keys).strip()


def _guard(fn: Any) -> Any:
    def wrapped(self: Tool, args: Any, ctx: AgentContext) -> ToolOutput:
        try:
            return fn(self, args, ctx)  # type: ignore[no-any-return]
        except (ConnectorError, PermissionError) as exc:
            return error(str(exc))
        except (ValueError, KeyError, SafeET.ParseError) as exc:
            return error(f"응답 해석 실패: {exc}")

    return wrapped


class DisclosureFinancials(Tool):
    name = "disclosure_financials"
    description = (
        "OpenDART에서 상장·공시 기업의 재무 주요계정을 조회한다 (비교기업 분석용). corp_code는 "
        "8자리 고유번호다. 결과 행마다 evidence_id가 있다."
    )

    class Args(BaseModel):
        corp_code: str = Field(pattern=r"^\d{8}$")
        year: int = Field(ge=2015, le=2100)
        report: Literal["annual", "half", "q1", "q3"] = "annual"

    @_guard
    def run(self, args: Any, ctx: AgentContext) -> ToolOutput:
        rows, snap = DartConnector(ctx.egress).financials(args.corp_code, args.year, args.report)
        out = []
        for r in rows:
            quote = _join(r, "fs_nm", "account_nm", "thstrm_nm", "thstrm_amount")
            ev = _evidence(
                ctx,
                "OpenDART",
                f"corp_code={args.corp_code} year={args.year} report={args.report}",
                quote,
                snap,
            )
            out.append(
                {
                    "account": r.get("account_nm"),
                    "statement": r.get("sj_nm"),
                    "fs": r.get("fs_nm"),
                    "current": parse_amount(r.get("thstrm_amount")),
                    "previous": parse_amount(r.get("frmtrm_amount")),
                    "currency": r.get("currency"),
                    "evidence_id": ev.id,
                }
            )
        return ok({"rows": out, "note": "금액 단위는 원" if out else "데이터 없음"}, DataClass.C1)


class PatentLookup(Tool):
    name = "patent_lookup"
    description = (
        "KIPRIS Plus에서 공개·등록된 특허의 서지 정보(명칭, 출원·등록일, 상태, IPC, 청구항 수)와 "
        "행정처리 이력을 조회한다. 공개 전 출원은 조회하지 않는다."
    )

    class Args(BaseModel):
        application_number: str = Field(description="출원번호 (예: 10-2020-0012345)")

    @_guard
    def run(self, args: Any, ctx: AgentContext) -> ToolOutput:
        kipris = KiprisConnector(ctx.egress)
        number = normalize_application_number(args.application_number)
        item, snap = kipris.bibliography(number)
        summaries = as_list(as_dict(item.get("biblioSummaryInfoArray")).get("biblioSummaryInfo"))
        summary = as_dict(summaries[0]) if summaries else {}
        ipc_rows = as_list(as_dict(item.get("ipcInfoArray")).get("ipcInfo"))
        ipcs = [_ipc_text(r) for r in ipc_rows]
        fields = [
            "inventionTitle",
            "applicationNumber",
            "applicationDate",
            "openNumber",
            "openDate",
            "registerNumber",
            "registerDate",
            "registerStatus",
            "claimCount",
            "finalDisposal",
        ]
        biblio = {f: summary.get(f) for f in fields}
        if not any(biblio.values()):
            return error(f"KIPRIS 응답에 출원번호 {number}의 서지 정보가 비어 있습니다")
        quote = "; ".join(f"{k}={v}" for k, v in biblio.items() if v)
        ev = _evidence(
            ctx,
            "KIPRIS Plus",
            f"서지상세 applicationNumber={number}",
            quote,
            snap,
        )
        status_rows, snap2 = kipris.legal_status(number)
        history = [
            {k: r.get(k) for k in ("receiptDate", "documentName", "commonCodeName")}
            for r in status_rows
        ]
        ev2 = (
            _evidence(
                ctx,
                "KIPRIS Plus",
                f"행정처리 applicationNumber={number}",
                "; ".join(f"{h['receiptDate']} {h['documentName']}" for h in history[-10:]),
                snap2,
            )
            if history
            else None
        )
        return ok(
            {
                "bibliography": biblio,
                "ipc": ipcs,
                "evidence_id": ev.id,
                "legal_history": history,
                "legal_history_evidence_id": ev2.id if ev2 else None,
            },
            DataClass.C1,
        )


class PatentClaims(Tool):
    name = "patent_claims"
    description = "KIPRIS Plus에서 공개·등록 특허의 청구항 원문을 조회한다."

    class Args(BaseModel):
        application_number: str

    @_guard
    def run(self, args: Any, ctx: AgentContext) -> ToolOutput:
        claims, snap = KiprisConnector(ctx.egress).claims(args.application_number)
        number = normalize_application_number(args.application_number)
        out = []
        for i, claim in enumerate(claims, start=1):
            ev = _evidence(
                ctx, "KIPRIS Plus", f"청구항 applicationNumber={number} #{i}", claim[:2000], snap
            )
            out.append({"no": i, "text": claim, "evidence_id": ev.id})
        return ok({"claims": out, "count": len(out)}, DataClass.C1)


class PatentCitations(Tool):
    name = "patent_citations"
    description = "KIPRIS Plus에서 인용 문헌(후방)과 피인용 특허(전방) 목록·건수를 조회한다."

    class Args(BaseModel):
        application_number: str

    @_guard
    def run(self, args: Any, ctx: AgentContext) -> ToolOutput:
        kipris = KiprisConnector(ctx.egress)
        backward, snap1 = kipris.citations(args.application_number)
        forward, snap2 = kipris.citing(args.application_number)
        number = normalize_application_number(args.application_number)
        ev1 = _evidence(
            ctx,
            "KIPRIS Plus",
            f"인용 applicationNumber={number}",
            f"인용 문헌 {len(backward)}건",
            snap1,
        )
        ev2 = _evidence(
            ctx,
            "KIPRIS Plus",
            f"피인용 standardCitationApplicationNumber={number}",
            f"피인용 {len(forward)}건",
            snap2,
        )
        return ok(
            {
                "backward_count": len(backward),
                "backward": backward[:50],
                "backward_evidence_id": ev1.id,
                "forward_count": len(forward),
                "forward": forward[:50],
                "forward_evidence_id": ev2.id,
            },
            DataClass.C1,
        )


class StatisticsSearch(Tool):
    name = "statistics_search"
    description = (
        "KOSIS(국가통계포털)에서 통계표를 검색한다. 일반 기술·산업 용어로 검색한다 (기밀어 금지). "
        "찾은 통계표의 ORG_ID·TBL_ID로 statistics_data를 호출한다."
    )

    class Args(BaseModel):
        keyword: str = Field(min_length=2)
        count: int = Field(default=10, ge=1, le=50)

    @_guard
    def run(self, args: Any, ctx: AgentContext) -> ToolOutput:
        rows, _ = KosisConnector(ctx.egress).search(args.keyword, args.count)
        keep = [
            "ORG_ID",
            "ORG_NM",
            "TBL_ID",
            "TBL_NM",
            "STAT_NM",
            "STRT_PRD_DE",
            "END_PRD_DE",
            "TBL_VIEW_URL",
        ]
        return ok({"tables": [{k: r.get(k) for k in keep} for r in rows]}, DataClass.C1)


class StatisticsData(Tool):
    name = "statistics_data"
    description = (
        "KOSIS 통계표의 자료를 조회한다. prd_se: Y(연), Q(분기), M(월). start·end는 시점 "
        "(연 YYYY, 월 YYYYMM). 행마다 evidence_id가 있다."
    )

    class Args(BaseModel):
        org_id: str
        tbl_id: str
        itm_id: str = Field(default="ALL")
        obj_l1: str = Field(default="ALL")
        obj_l2: str | None = None
        prd_se: Literal["Y", "Q", "M", "D", "S"] = "Y"
        start: str
        end: str

    @_guard
    def run(self, args: Any, ctx: AgentContext) -> ToolOutput:
        rows, snap = KosisConnector(ctx.egress).data(
            args.org_id,
            args.tbl_id,
            args.itm_id,
            args.obj_l1,
            args.prd_se,
            args.start,
            args.end,
            args.obj_l2,
        )
        out = []
        for r in rows[:300]:
            quote = (
                _join(r, "TBL_NM", "C1_NM", "ITM_NM", "PRD_DE") + ": " + _join(r, "DT", "UNIT_NM")
            )
            ev = _evidence(
                ctx,
                "KOSIS",
                f"orgId={args.org_id} tblId={args.tbl_id} itmId={args.itm_id} "
                f"objL1={args.obj_l1} {args.start}~{args.end}",
                quote,
                snap,
            )
            out.append(
                {
                    "period": r.get("PRD_DE"),
                    "value": r.get("DT"),
                    "unit": r.get("UNIT_NM"),
                    "item": r.get("ITM_NM"),
                    "category": r.get("C1_NM"),
                    "table": r.get("TBL_NM"),
                    "evidence_id": ev.id,
                }
            )
        return ok({"rows": out, "truncated": len(rows) > 300}, DataClass.C1)


class InterestRates(Tool):
    name = "interest_rates"
    description = (
        "한국은행 ECOS에서 국고채 수익률을 조회한다. tenor: 3y 또는 10y. cycle: D(일, YYYYMMDD), "
        "M(월, YYYYMM), A(연, YYYY). 결과의 최근값과 평균, evidence_id를 준다."
    )

    class Args(BaseModel):
        tenor: Literal["3y", "10y"] = "3y"
        cycle: Literal["D", "M", "A"] = "D"
        start: str
        end: str

    @_guard
    def run(self, args: Any, ctx: AgentContext) -> ToolOutput:
        stat, item = TREASURY[(args.tenor, args.cycle)]
        rows, snap = EcosConnector(ctx.egress).series(stat, args.cycle, args.start, args.end, item)
        points = [
            (r.get("TIME"), float(r["DATA_VALUE"]))
            for r in rows
            if r.get("DATA_VALUE") not in (None, "")
        ]
        if not points:
            return error("해당 기간의 금리 자료가 없습니다")
        query = f"StatisticSearch {stat}/{args.cycle}/{args.start}/{args.end}/{item}"
        latest = _evidence(
            ctx, "ECOS", query, f"국고채({args.tenor}) {points[-1][0]}: {points[-1][1]} 연%", snap
        )
        series = _evidence(ctx, "ECOS", query, " ".join(f"{t}:{v}" for t, v in points[-60:]), snap)
        avg = sum(v for _, v in points) / len(points)
        return ok(
            {
                "unit": "연%",
                "latest": {"time": points[-1][0], "value": points[-1][1], "evidence_id": latest.id},
                "average": round(avg, 4),
                "count": len(points),
                "series_evidence_id": series.id,
                "note": "할인율 입력에는 소수로 넣는다 (예: 2.9% → 0.029)",
            },
            DataClass.C1,
        )


CONNECTOR_TOOLS: list[Tool] = [
    DisclosureFinancials(),
    PatentLookup(),
    PatentClaims(),
    PatentCitations(),
    StatisticsSearch(),
    StatisticsData(),
    InterestRates(),
]
