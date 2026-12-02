"""공공 데이터 커넥터 테스트.

응답 픽스처는 각 기관 개발 가이드에서 확인한 형식(필드명·상태 코드·오류 응답)으로 합성했다
(docs/domain/connectors.md). 실제 키로 호출한 응답이 아니다.
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

import httpx
import pytest

from tve_core.agents.context import AgentContext
from tve_core.agents.registry import all_tools, run_analysis
from tve_core.agents.tools import OUTPUT_TOOLS
from tve_core.confidential import ConfidentialQueryError, ConfidentialTerms
from tve_core.connectors.base import ConnectorError, EgressPolicy, EgressProxy
from tve_core.connectors.public_data import (
    CONNECTOR_TOOLS,
    PUBLIC_DATA_HOSTS,
    DartConnector,
    EcosConnector,
    KiprisConnector,
    KosisConnector,
    normalize_application_number,
)
from tve_core.evidence import SourceType
from tve_core.llm import (
    BackendConfig,
    FakeBackend,
    Gateway,
    GatewayConfig,
    LlmRequest,
    LlmResponse,
    RoutingConfig,
    Tier,
    ToolResult,
)
from tve_core.security import DataClass

KEYS = {
    "TVE_DART_API_KEY": "DARTKEY1234567890",
    "TVE_KIPRIS_ACCESS_KEY": "KIPRISKEY123",
    "TVE_KOSIS_API_KEY": "KOSISKEY123",
    "TVE_ECOS_API_KEY": "ECOSKEY123",
}

DART_IS = {
    "status": "000",
    "message": "정상",
    "list": [
        {
            "rcept_no": "20250310000001",
            "bsns_year": "2024",
            "reprt_code": "11011",
            "account_nm": "매출액",
            "fs_div": "CFS",
            "fs_nm": "연결재무제표",
            "sj_div": "IS",
            "sj_nm": "손익계산서",
            "thstrm_nm": "제 30 기",
            "thstrm_amount": "1,234,567,000,000",
            "frmtrm_nm": "제 29 기",
            "frmtrm_amount": "1,100,000,000,000",
            "ord": "19",
            "currency": "KRW",
        },
        {
            "account_nm": "영업이익",
            "fs_nm": "연결재무제표",
            "sj_nm": "손익계산서",
            "thstrm_nm": "제 30 기",
            "thstrm_amount": "98,765,000,000",
            "frmtrm_amount": "-",
            "currency": "KRW",
        },
    ],
}

KIPRIS_BIBLIO = """<?xml version="1.0" encoding="UTF-8"?>
<response><header><requestMsgID/><responseTime>2026-12-02</responseTime><responseMsgID/>
<successYN>Y</successYN><resultCode>00</resultCode><resultMsg>NORMAL SERVICE.</resultMsg></header>
<body><item><biblioSummaryInfoArray><biblioSummaryInfo>
<applicationDate>2020.01.15</applicationDate><applicationNumber>10-2020-0012345</applicationNumber>
<claimCount>12</claimCount><inventionTitle>고체전해질 제조방법</inventionTitle>
<registerDate>2022.03.02</registerDate><registerNumber>10-2370000-0000</registerNumber>
<registerStatus>등록</registerStatus></biblioSummaryInfo></biblioSummaryInfoArray>
<ipcInfoArray><ipcInfo><ipcDate>2021.01.01</ipcDate>
<ipcNumber>H01M 10/0562</ipcNumber></ipcInfo></ipcInfoArray>
</item></body></response>"""

KIPRIS_LEGAL = """<response><header><resultCode/><resultMsg/></header><body><items>
<legalStatusInfo><commonCodeName>수신서류</commonCodeName><documentName>특허출원서</documentName>
<receiptDate>2020.01.15</receiptDate><receiptNumber>1-1-2020-0000001-00</receiptNumber></legalStatusInfo>
<legalStatusInfo><commonCodeName>발송서류</commonCodeName><documentName>등록결정서</documentName>
<receiptDate>2022.01.20</receiptDate><receiptNumber>9-5-2022-0000002-00</receiptNumber></legalStatusInfo>
</items></body></response>"""

KIPRIS_CLAIMS = """<response><header><resultCode/><resultMsg/></header><body><items>
<claimInfo><claim>&lt;P INDENT="14"&gt;리튬 함유 전구체를 열처리하는 단계를 포함하는
고체전해질 제조방법.&lt;/P&gt;</claim></claimInfo>
<claimInfo><claim>제1항에 있어서, 열처리 온도는 400도 이하인 방법.</claim></claimInfo>
</items></body></response>"""

KIPRIS_CITATION = """<response><header><resultCode/><resultMsg/></header><body><items>
<citationInfoV3><ApplicationNumber>1020200012345</ApplicationNumber>
<StandardCitationLiteraturenumber>1020180000001</StandardCitationLiteraturenumber></citationInfoV3>
</items></body></response>"""

KIPRIS_CITING = """<response><header><resultCode/><resultMsg/></header><body><items>
<citingInfo><StandardCitationApplicationNumber>1020200012345</StandardCitationApplicationNumber>
<ApplicationNumber>1020230000009</ApplicationNumber></citingInfo>
<citingInfo><StandardCitationApplicationNumber>1020200012345</StandardCitationApplicationNumber>
<ApplicationNumber>1020240000010</ApplicationNumber></citingInfo>
</items></body></response>"""

KOSIS_SEARCH = [
    {
        "ORG_ID": "101",
        "ORG_NM": "통계청",
        "TBL_ID": "DT_TEST01",
        "TBL_NM": "이차전지 소재 생산 현황",
        "STAT_NM": "광업제조업조사",
        "STRT_PRD_DE": "2015",
        "END_PRD_DE": "2024",
    }
]
KOSIS_DATA = [
    {
        "ORG_ID": "101",
        "TBL_ID": "DT_TEST01",
        "TBL_NM": "이차전지 소재 생산 현황",
        "C1_NM": "고체전해질",
        "ITM_NM": "생산액",
        "UNIT_NM": "백만원",
        "PRD_SE": "Y",
        "PRD_DE": "2023",
        "DT": "98000",
    },
    {
        "ORG_ID": "101",
        "TBL_ID": "DT_TEST01",
        "TBL_NM": "이차전지 소재 생산 현황",
        "C1_NM": "고체전해질",
        "ITM_NM": "생산액",
        "UNIT_NM": "백만원",
        "PRD_SE": "Y",
        "PRD_DE": "2024",
        "DT": "125000",
    },
]
ECOS_ROWS = {
    "StatisticSearch": {
        "list_total_count": 3,
        "row": [
            {
                "STAT_CODE": "817Y002",
                "ITEM_CODE1": "010200000",
                "ITEM_NAME1": "국고채(3년)",
                "UNIT_NAME": "연%",
                "TIME": t,
                "DATA_VALUE": v,
            }
            for t, v in [("20261125", "2.870"), ("20261126", "2.861"), ("20261127", "2.851")]
        ],
    }
}


def _corp_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "CORPCODE.xml",
            "<result><list><corp_code>00126380</corp_code><corp_name>예시전자</corp_name>"
            "<stock_code>005930</stock_code><modify_date>20240101</modify_date></list></result>",
        )
    return buf.getvalue()


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/fnlttSinglAcnt.json"):
        if request.url.params.get("corp_code") == "99999999":
            return httpx.Response(
                200, json={"status": "013", "message": "조회된 데이타가 없습니다."}
            )
        return httpx.Response(200, json=DART_IS)
    if path.endswith("/corpCode.xml"):
        return httpx.Response(200, content=_corp_zip())
    if "getBibliographyDetailInfoSearch" in path:
        return httpx.Response(200, text=KIPRIS_BIBLIO)
    if path.endswith("patentLegalStatusInfo"):
        return httpx.Response(200, text=KIPRIS_LEGAL)
    if path.endswith("patentClaimInfo"):
        return httpx.Response(200, text=KIPRIS_CLAIMS)
    if path.endswith("citationInfoV3"):
        return httpx.Response(200, text=KIPRIS_CITATION)
    if path.endswith("citingInfo"):
        assert "standardCitationApplicationNumber" in request.url.params
        return httpx.Response(200, text=KIPRIS_CITING)
    if path.endswith("statisticsSearch.do"):
        return httpx.Response(200, json=KOSIS_SEARCH)
    if path.endswith("statisticsParameterData.do"):
        return httpx.Response(200, json=KOSIS_DATA)
    if "/StatisticSearch/" in path:
        if "/20200101/" in path:
            return httpx.Response(
                200, json={"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}}
            )
        return httpx.Response(200, json=ECOS_ROWS)
    return httpx.Response(404)


@pytest.fixture(autouse=True)
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in KEYS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TVE_KIPRIS_SERVICE_KEY", raising=False)
    monkeypatch.delenv("TVE_KIPRIS_BASE_URL", raising=False)


def _proxy(terms: ConfidentialTerms | None = None) -> EgressProxy:
    return EgressProxy(
        EgressPolicy(allowed_hosts=PUBLIC_DATA_HOSTS),
        terms or ConfidentialTerms(),
        transport=httpx.MockTransport(handler),
        project_id="p",
    )


def _no_secrets(proxy: EgressProxy) -> None:
    dumped = json.dumps(
        [s.model_dump(mode="json") for s in proxy.snapshots.values()]
        + [e.model_dump(mode="json") for e in proxy.audit.events],
        ensure_ascii=False,
    )
    for secret in KEYS.values():
        assert secret not in dumped


# --- 커넥터 ------------------------------------------------------------------------


def test_dart_financials_and_corp_codes() -> None:
    proxy = _proxy()
    dart = DartConnector(proxy)
    rows, snap = dart.financials("00126380", 2024)
    assert rows[0]["account_nm"] == "매출액" and snap.params["crtfc_key"] == "***"
    assert dart.financials("99999999", 2024)[0] == []  # 013: 데이터 없음
    assert next(iter(dart.corp_codes()))["corp_name"] == "예시전자"
    with pytest.raises(ConnectorError, match="2015"):
        dart.financials("00126380", 2010)
    _no_secrets(proxy)


def test_dart_error_status(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = EgressProxy(
        EgressPolicy(allowed_hosts=PUBLIC_DATA_HOSTS),
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, json={"status": "010", "message": "등록되지 않은 키입니다."}
            )
        ),
    )
    with pytest.raises(ConnectorError, match="010"):
        DartConnector(proxy).financials("00126380", 2024)


def test_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TVE_KOSIS_API_KEY")
    with pytest.raises(ConnectorError, match="TVE_KOSIS_API_KEY"):
        KosisConnector(_proxy()).search("고체전해질")


def test_kipris_bibliography_claims_citations() -> None:
    proxy = _proxy()
    kipris = KiprisConnector(proxy)
    item, snap = kipris.bibliography("10-2020-0012345")
    assert item["biblioSummaryInfoArray"]["biblioSummaryInfo"]["registerStatus"] == "등록"
    assert snap.params["applicationNumber"] == "1020200012345"
    assert snap.params["ServiceKey"] == "***"  # 서비스 키가 없으면 accessKey를 쓰되 가린다
    claims, _ = kipris.claims("1020200012345")
    assert claims[0].startswith("리튬 함유 전구체") and "<P" not in claims[0]
    assert len(kipris.citations("1020200012345")[0]) == 1
    assert len(kipris.citing("1020200012345")[0]) == 2
    _no_secrets(proxy)


def test_application_number_and_confidential_filter() -> None:
    assert normalize_application_number("10-2020-0012345") == "1020200012345"
    with pytest.raises(ConnectorError, match="13자리"):
        normalize_application_number("10-2020-123")
    # 공개 전 출원번호를 기밀어로 등록하면 조회 자체가 막힌다
    proxy = _proxy(ConfidentialTerms(["1020250099999"]))
    with pytest.raises(ConfidentialQueryError):
        KiprisConnector(proxy).bibliography("10-2025-0099999")


def test_kosis_search_data_and_errors() -> None:
    proxy = _proxy(ConfidentialTerms(["한빛소재"]))
    kosis = KosisConnector(proxy)
    assert kosis.search("고체전해질")[0][0]["TBL_ID"] == "DT_TEST01"
    rows, _ = kosis.data("101", "DT_TEST01", "ALL", "ALL", "Y", "2023", "2024")
    assert [r["DT"] for r in rows] == ["98000", "125000"]
    with pytest.raises(ConfidentialQueryError):
        kosis.search("한빛소재 고체전해질")
    err = EgressProxy(
        EgressPolicy(allowed_hosts=PUBLIC_DATA_HOSTS),
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, json={"err": "11", "errMsg": "유효하지않은 인증KEY입니다."}
            )
        ),
    )
    with pytest.raises(ConnectorError, match="11"):
        KosisConnector(err).search("고체전해질")


def test_ecos_series_key_in_path_is_redacted() -> None:
    proxy = _proxy()
    rows, snap = EcosConnector(proxy).series("817Y002", "D", "20261125", "20261127", "010200000")
    assert [r["DATA_VALUE"] for r in rows] == ["2.870", "2.861", "2.851"]
    assert "/StatisticSearch/***/json/" in snap.url
    assert EcosConnector(proxy).series("817Y002", "D", "20200101", "20200102", "010200000")[0] == []
    _no_secrets(proxy)


# --- 도구·에이전트 --------------------------------------------------------------------


def _ctx() -> AgentContext:
    return AgentContext.create(
        "prj",
        [],
        policy=EgressPolicy(allowed_hosts=PUBLIC_DATA_HOSTS),
        transport=httpx.MockTransport(handler),
    )


def _tool(name: str) -> Any:
    return next(t for t in CONNECTOR_TOOLS if t.name == name)


def test_connector_tools_register_database_evidence() -> None:
    ctx = _ctx()
    out = json.loads(
        _tool("statistics_data")
        .invoke({"org_id": "101", "tbl_id": "DT_TEST01", "start": "2023", "end": "2024"}, ctx)
        .content
    )
    ev = ctx.evidence[out["rows"][1]["evidence_id"]]
    assert ev.source_type == SourceType.DATABASE and ev.database == "KOSIS"
    assert "125000" in (ev.quote or "") and ev.reliability.value == "A"

    lookup = json.loads(
        _tool("patent_lookup").invoke({"application_number": "10-2020-0012345"}, ctx).content
    )
    assert lookup["bibliography"]["registerStatus"] == "등록" and lookup["ipc"] == ["H01M 10/0562"]
    assert [h["documentName"] for h in lookup["legal_history"]] == ["특허출원서", "등록결정서"]

    cites = json.loads(
        _tool("patent_citations").invoke({"application_number": "1020200012345"}, ctx).content
    )
    assert cites["backward_count"] == 1 and cites["forward_count"] == 2

    dart = json.loads(
        _tool("disclosure_financials").invoke({"corp_code": "00126380", "year": 2024}, ctx).content
    )
    assert dart["rows"][0]["current"] == 1_234_567_000_000 and dart["rows"][1]["previous"] is None

    rates = json.loads(
        _tool("interest_rates").invoke({"start": "20261125", "end": "20261127"}, ctx).content
    )
    assert rates["latest"]["value"] == 2.851 and rates["average"] == pytest.approx(2.8607, abs=1e-4)


def test_connector_tool_errors_are_tool_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TVE_ECOS_API_KEY")
    out = _tool("interest_rates").invoke({"start": "20261125", "end": "20261127"}, _ctx())
    assert out.is_error and "TVE_ECOS_API_KEY" in json.loads(out.content)["error"]


def test_proposal_with_database_evidence() -> None:
    ctx = _ctx()
    rates = json.loads(
        _tool("interest_rates").invoke({"start": "20261125", "end": "20261127"}, ctx).content
    )
    propose = next(t for t in OUTPUT_TOOLS if t.name == "propose_parameter")
    result = propose.invoke(
        {
            "key": "discount_rate.buildup.risk_free_rate",
            "value": 0.02851,
            "rationale": "평가기준일 직전 국고채 3년 수익률 2.851%",
            "evidence_ids": [rates["latest"]["evidence_id"]],
        },
        ctx,
    )
    assert not result.is_error
    assert ctx.proposals[0].evidence[0].source_type == SourceType.DATABASE


def test_finance_agent_end_to_end_with_fake_model() -> None:
    ctx = _ctx()
    cfg = BackendConfig(
        name="fake",
        kind="fake",
        max_data_class=DataClass.C3,
        models={Tier.LIGHT: "l", Tier.STANDARD: "s", Tier.HEAVY: "h"},
    )
    fake = FakeBackend(cfg)

    def propose_rate(request: LlmRequest) -> LlmResponse:
        part = request.messages[-1].parts[-1]
        assert isinstance(part, ToolResult) and part.data_class == DataClass.C1
        latest = json.loads(part.content)["latest"]
        return fake.tool(
            "propose_parameter",
            {
                "key": "discount_rate.buildup.risk_free_rate",
                "value": latest["value"] / 100,
                "rationale": f"국고채(3년) {latest['time']} {latest['value']}%",
                "evidence_ids": [latest["evidence_id"]],
                "confidence": "high",
            },
        )

    fake.push(
        fake.tool("interest_rates", {"start": "20261125", "end": "20261127"}),
        propose_rate,
        "무위험이자율 2.851%를 제안했습니다.",
    )
    gateway = Gateway(
        GatewayConfig(backends=[cfg], routing=RoutingConfig(preference=["fake"])),
        backends={"fake": fake},
    )
    runs = run_analysis(gateway, ctx, ["finance"])
    assert runs[0].stop_reason == "end_turn" and len(runs[0].proposal_ids) == 1
    assert ctx.proposals[0].value == pytest.approx(0.02851)
    assert {t.name for t in all_tools()} >= {"interest_rates", "patent_lookup", "web_fetch"}
