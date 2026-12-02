from __future__ import annotations

import pytest

from tve_engine import evaluate, load_input
from tve_engine.valuation import deep_merge

from .conftest import EXAMPLE, make_input


def test_zero_shift_equals_base_value() -> None:
    result = evaluate(make_input({"sensitivity": {}}))
    assert result.sensitivity is not None
    for table in result.sensitivity.one_way:
        neutral = [
            p for p in table.points if p.shift == (0.0 if table.shift_kind == "delta" else 1.0)
        ]
        assert neutral, table.parameter
        assert neutral[0].tech_value == pytest.approx(result.tech_value)
    two = result.sensitivity.two_way
    assert two is not None
    i, j = two.row_shifts.index(0.0), two.column_shifts.index(1.0)
    assert two.values[i][j] == pytest.approx(result.tech_value)


def test_discount_sensitivity_matches_full_rerun() -> None:
    result = evaluate(make_input({"sensitivity": {"discount_rate_deltas": [0.05]}}))
    assert result.sensitivity is not None
    shifted = result.sensitivity.one_way[0].points[0].tech_value
    rerun = evaluate(make_input({"discount_rate": {"rate": 0.25}})).tech_value
    assert shifted == pytest.approx(rerun)


def test_life_sensitivity_reresolves_periods() -> None:
    result = evaluate(
        make_input({"revenue": {"values": [1000] * 6}, "sensitivity": {"life_deltas": [1.5, 10]}})
    )
    assert result.sensitivity is not None
    life_table = next(t for t in result.sensitivity.one_way if t.parameter == "economic_life")
    rerun = evaluate(
        make_input({"revenue": {"values": [1000] * 6}, "economic_life": {"years": 4.5}})
    )
    assert life_table.points[0].tech_value == pytest.approx(rerun.tech_value)
    assert life_table.points[1].tech_value is None  # 매출 추정이 13년치가 없다


def test_out_of_range_shifts_are_none() -> None:
    result = evaluate(
        make_input(
            {"sensitivity": {"discount_rate_deltas": [-0.3], "contribution_multipliers": [5.0]}}
        )
    )
    assert result.sensitivity is not None
    assert result.sensitivity.one_way[0].points[0].tech_value is None
    assert result.sensitivity.one_way[1].points[0].tech_value is None


def test_scenarios_apply_overrides() -> None:
    result = evaluate(
        make_input(
            {
                "scenarios": [
                    {"name": "고할인", "overrides": {"discount_rate": {"rate": 0.25}}},
                    {"name": "저기여", "overrides": {"contribution": {"tech_share": 0.4}}},
                ]
            }
        )
    )
    high, low = result.scenarios
    assert high.tech_value == pytest.approx(
        evaluate(make_input({"discount_rate": {"rate": 0.25}})).tech_value
    )
    assert low.contribution == pytest.approx(0.5 * 0.4 * 0.6)
    assert low.tech_value == pytest.approx(result.tech_value / 2)


def test_invalid_scenario_names_the_scenario() -> None:
    with pytest.raises(ValueError, match="시나리오 '깨짐'"):
        evaluate(
            make_input(
                {"scenarios": [{"name": "깨짐", "overrides": {"discount_rate": {"rate": 2}}}]}
            )
        )


def test_duplicate_scenario_names_rejected() -> None:
    with pytest.raises(ValueError, match="중복"):
        make_input({"scenarios": [{"name": "a", "overrides": {}}, {"name": "a", "overrides": {}}]})


def test_deep_merge() -> None:
    assert deep_merge({"a": {"b": 1, "c": 2}, "d": 1}, {"a": {"b": 9}, "e": 3}) == {
        "a": {"b": 9, "c": 2},
        "d": 1,
        "e": 3,
    }


def test_example_runs_with_scenarios() -> None:
    result = evaluate(load_input(EXAMPLE))
    names = [s.name for s in result.scenarios]
    assert names == ["보수", "낙관"]
    conservative, optimistic = result.scenarios
    assert conservative.tech_value < result.tech_value < optimistic.tech_value
