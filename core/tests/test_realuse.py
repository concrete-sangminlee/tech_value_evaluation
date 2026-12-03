"""C4 실사용 검증 준비: 가상 평가 시나리오, 실호출 점검, 사용량·비용 집계."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import httpx
import pytest
from tve_engine.models import CurrencyUnit

from tve_core.agents.proposals import PARAMETERS
from tve_core.auth import Role
from tve_core.connectors.base import EgressPolicy, EgressProxy
from tve_core.documents import ingest_path
from tve_core.evals import load_cases
from tve_core.financials import extract_financials, suggest_operating_inputs
from tve_core.livecheck import run_live_check
from tve_core.llm import BackendConfig, FakeBackend, GatewayConfig, RoutingConfig, Tier
from tve_core.scenarios import SCENARIOS, build
from tve_core.security import DataClass
from tve_core.service import ProjectService

from .test_workbench import PASSWORD, service  # noqa: F401


def test_scenarios_are_consistent_with_documents(tmp_path: Path) -> None:
    cases_path = build(tmp_path)
    cases = load_cases(cases_path)
    assert {c.tags[0] for c in cases} == {"ip_collateral", "tech_transfer", "in_kind_contribution"}
    for case, scenario in zip(cases, SCENARIOS, strict=True):
        assert set(case.expected) <= set(PARAMETERS)
        # 결정론적 추출기로 읽어도 기대 정답과 같아야 한다 (문서·정답 불일치 방지)
        doc = ingest_path(tmp_path / case.input["documents"][0])
        fx = extract_financials(doc)
        s = suggest_operating_inputs(fx, target_unit=CurrencyUnit.MILLION_WON)
        assert s.base_year_revenue is not None
        assert math.isclose(s.base_year_revenue.value, case.expected["revenue.base_year_revenue"])
        assert math.isclose(
            s.ratios["cogs_ratio"].value, case.expected["operating.cogs_ratio"], rel_tol=1e-6
        )
        assert math.isclose(
            s.ratios["sga_ratio"].value, case.expected["operating.sga_ratio"], rel_tol=1e-6
        )
        for name in case.input["documents"][1:]:
            assert scenario.company in ingest_path(tmp_path / name).text()


def _llm_config() -> tuple[GatewayConfig, dict[str, Any]]:
    cfg = BackendConfig(
        name="local",
        kind="fake",
        max_data_class=DataClass.C3,
        models={Tier.LIGHT: "small-model", Tier.STANDARD: "mid", Tier.HEAVY: "big"},
        price_per_mtok={Tier.LIGHT: (1.0, 5.0)},
    )
    keyed = BackendConfig(
        name="cloud",
        kind="fake",
        max_data_class=DataClass.C2,
        models={Tier.LIGHT: "m"},
        api_key_env="TVE_TEST_MISSING_KEY",
    )
    fake = FakeBackend(cfg, ["확인"])
    config = GatewayConfig(
        backends=[cfg, keyed], routing=RoutingConfig(preference=["local", "cloud"])
    )
    return config, {"local": fake, "cloud": FakeBackend(keyed)}


def _public_api(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "opendart" in url:
        return httpx.Response(200, json={"status": "000", "corp_name": "공개기업"})
    if "kosis" in url:
        return httpx.Response(
            200, json=[{"ORG_ID": "101", "TBL_ID": "T1", "TBL_NM": "소비자물가지수"}]
        )
    if "ecos" in url:
        return httpx.Response(
            200,
            json={
                "StatisticSearch": {
                    "list_total_count": 1,
                    "row": [{"TIME": "202611", "DATA_VALUE": "2.5", "ITEM_NAME1": "기준금리"}],
                }
            },
        )
    return httpx.Response(500, text="kipris down")


def test_live_check_reports_each_target(monkeypatch: pytest.MonkeyPatch) -> None:
    for env in (
        "TVE_DART_API_KEY",
        "TVE_KOSIS_API_KEY",
        "TVE_ECOS_API_KEY",
        "TVE_KIPRIS_ACCESS_KEY",
    ):
        monkeypatch.setenv(env, "KEY123")
    config, backends = _llm_config()
    egress = EgressProxy(
        EgressPolicy(
            enabled=True,
            allowed_hosts=["opendart.fss.or.kr", "kosis.kr", "ecos.bok.or.kr", "plus.kipris.or.kr"],
        ),
        transport=httpx.MockTransport(_public_api),
    )
    report = run_live_check(profile="P", llm_config=config, egress=egress, llm_backends=backends)
    status = {r.target.split(" (")[0]: r.status for r in report.results}
    assert status == {
        "LLM local": "ok",
        "LLM cloud": "skip",
        "OpenDART": "ok",
        "KIPRIS Plus": "fail",
        "KOSIS": "ok",
        "한국은행 ECOS": "ok",
    }
    text = report.to_text()
    assert "모델 small-model" in text and "기준금리 1개월" in text and "KEY123" not in text
    assert [r.target for r in report.failed] == ["KIPRIS Plus"]

    # 폐쇄망 프로파일: 외부 조회는 하지 않는다
    closed = run_live_check(profile="A", llm_config=None, egress=egress)
    assert [r.status for r in closed.results] == ["skip", "skip"]


def test_usage_aggregates_llm_calls(service: ProjectService) -> None:  # noqa: F811
    from datetime import date

    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR, Role.ADMIN])
    pid = service.create_project(kim, "사용량", date(2026, 12, 31))
    service.upload(kim, pid, "재무.txt", "회사명: 가상\n매출액 1,000".encode())
    service.run_analysis(kim, pid, ["extraction"])
    usage = service.usage(kim, pid)
    assert usage["llm"]["calls"] >= 1
    assert usage["llm"]["input_tokens"] > 0 and "extraction" in usage["llm"]["by_step"]
    assert usage["jobs"]["count"] == 1 and usage["jobs"]["seconds"] >= 0
    assert service.usage(kim)["llm"]["calls"] == usage["llm"]["calls"]
