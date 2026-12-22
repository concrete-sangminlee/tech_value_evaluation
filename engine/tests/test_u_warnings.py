"""Phase U: 음수 결과·외부 방법 근거 경고와, 화면에 그대로 보이는 경고 문구."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from tve_engine import ValuationInput, evaluate
from tve_engine.io import read_document

EXAMPLE = Path(__file__).parents[1] / "examples" / "tech_transfer_example.yaml"
SOURCE = Path(__file__).parents[1] / "src" / "tve_engine"


def _warnings(**blocks: Any) -> list[str]:
    data = {**read_document(EXAMPLE), **blocks}
    return evaluate(ValuationInput.model_validate(data)).warnings


def _rnpv(cost: float) -> dict[str, Any]:
    return {
        "variant": "royalty",
        "stages": [{"name": "임상3상", "years": 1, "success_rate": 0.5}],
        "development_costs": [{"period": 1, "amount": cost}],
    }


def test_negative_rnpv_and_conclusion_are_warned() -> None:
    selected = {"method": "selected", "selected": "rNPV", "rationale": "신약"}
    got = _warnings(rnpv=_rnpv(5000), conclusion=selected)
    assert any("rNPV에 의한 기술가치가 음수" in w for w in got)
    assert any("최종 평가액이 음수" in w for w in got)
    assert any("방법 간 차이가 큽니다" in w for w in got)  # 결론이 음수여도 차이를 알린다

    got = _warnings(rnpv=_rnpv(1), conclusion=selected)
    assert not any("음수" in w for w in got)


@pytest.mark.parametrize("rationale", [None, " ", "외부 감정평가서"])
def test_external_method_needs_rationale(rationale: str | None) -> None:
    external = [{"method": "경매사례법", "value": 200, "rationale": rationale}]
    conclusion = {"method": "manual", "value": 200, "rationale": "검토", "external": external}
    missing = "외부 방법 '경매사례법'의 산정 근거를 적으세요"
    assert (missing in _warnings(conclusion=conclusion)) is not bool((rationale or "").strip())


def test_warnings_do_not_show_input_keys() -> None:
    """경고는 입력 화면을 쓰는 평가자에게 그대로 보이므로 YAML 키 이름을 적지 않는다."""
    for path in sorted(SOURCE.glob("*.py")):
        for call in re.findall(r"rec\.warn\((.*?)\n?\s*\)\n", path.read_text("utf-8"), re.S):
            text = re.sub(r"\{[^}]*\}", "", call)
            assert not re.search(r"[가-힣]\([a-z][a-z_.]+\)", text), (path.name, call)
