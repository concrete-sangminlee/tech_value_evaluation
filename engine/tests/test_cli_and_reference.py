from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from tve_engine import evaluate
from tve_engine.cli import EXIT_ERROR, EXIT_INVALID, EXIT_OK, main
from tve_engine.reference import ReferenceError, ReferenceStore

from .conftest import BASE, EXAMPLE, make_input


def test_cli_run_writes_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_json, out_xlsx = tmp_path / "r.json", tmp_path / "m.xlsx"
    code = main(["run", str(EXAMPLE), "--json", str(out_json), "--xlsx", str(out_xlsx), "--trace"])
    assert code == EXIT_OK
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["tech_value"] > 0
    assert {a["status"] for a in data["assumptions"]} <= {
        "verified",
        "secondary",
        "unverified",
        "example",
    }
    assert out_xlsx.exists()
    output = capsys.readouterr().out
    assert "기술가치" in output and "계산 추적" in output


def test_cli_validate_reports_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = dict(
        BASE, contribution={"industry_factor": {"value": 0.5}, "tech_strength": {"value": 0.6}}
    )
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(bad, allow_unicode=True), encoding="utf-8")
    assert main(["validate", str(path)]) == EXIT_INVALID
    assert "기술의 비중" in capsys.readouterr().err


def test_cli_unknown_field_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "typo.yaml"
    path.write_text(
        yaml.safe_dump(dict(BASE, discount_rat={"rate": 0.1}), allow_unicode=True), encoding="utf-8"
    )
    assert main(["validate", str(path)]) == EXIT_INVALID


def test_cli_calculation_error_exit_code(tmp_path: Path) -> None:
    data = dict(BASE, revenue={"method": "explicit", "base_year_revenue": 1000, "values": [1000]})
    path = tmp_path / "short.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert main(["run", str(path)]) == EXIT_ERROR


def test_cli_schema_and_assumptions(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["schema"]) == EXIT_OK
    schema = json.loads(capsys.readouterr().out)
    assert "economic_life" in schema["properties"]
    assert main(["assumptions"]) == EXIT_OK
    assert "contribution.formula_2021" in capsys.readouterr().out


def test_builtin_reference_tables() -> None:
    store = ReferenceStore.builtin()
    assert {"kr-debt-spread-2021", "kr-corporate-tax-2023"} <= set(store.ids())
    with pytest.raises(ReferenceError, match="찾을 수 없습니다"):
        store.get("없는-표")


def test_reference_override_directory(tmp_path: Path) -> None:
    table = {
        "id": "kr-debt-spread-2021",
        "title": "검증된 스프레드 (테스트)",
        "version": "2021-verified",
        "status": "verified",
        "source": "테스트",
        "data": {
            "spreads": {"large_unlisted": 0.01, "medium": 0.02, "small": 0.05, "startup": 0.06}
        },
    }
    (tmp_path / "spread.yaml").write_text(
        yaml.safe_dump(table, allow_unicode=True), encoding="utf-8"
    )
    store = ReferenceStore.with_overrides(tmp_path)
    inp = make_input(
        {
            "discount_rate": {
                "method": "wacc_buildup",
                "rate": None,
                "buildup": {
                    "risk_free_rate": 0.03,
                    "beta": 1.0,
                    "market_risk_premium": 0.06,
                    "base_cost_of_debt": 0.04,
                    "company_size": "small",
                    "debt_ratio": 0.5,
                    "marginal_tax_rate": 0.2,
                },
            }
        }
    )
    result = evaluate(inp, store)
    assert result.discount_rate.debt_spread == 0.05
    assert not result.warnings  # 검증된 기준표는 경고 없음
