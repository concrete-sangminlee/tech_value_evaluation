from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from tve_engine.models import ValuationInput
from tve_engine.valuation import deep_merge

ENGINE_DIR = Path(__file__).resolve().parents[1]
EXAMPLE = ENGINE_DIR / "examples" / "ip_collateral_example.yaml"
GOLDEN_DIR = Path(__file__).resolve().parent / "golden"

BASE: dict[str, Any] = {
    "meta": {"name": "테스트", "valuation_date": "2026-12-31"},
    "economic_life": {"method": "direct", "years": 3},
    "revenue": {"method": "explicit", "base_year_revenue": 1000, "values": [1000, 1000, 1000]},
    "operating": {
        "cogs_ratio": 0.5,
        "sga_ratio": 0.2,
        "depreciation_ratio": 0.05,
        "capex_ratio": 0.05,
        "nwc_ratio": 0.1,
    },
    "tax": {"method": "flat", "rate": 0.2},
    "contribution": {
        "industry_factor": {"value": 0.5},
        "tech_share": 0.8,
        "tech_strength": {"value": 0.6},
    },
    "discount_rate": {"method": "direct", "rate": 0.2},
}


def make_input(overrides: dict[str, Any] | None = None) -> ValuationInput:
    """기본 입력(G1과 같은 값)에 덮어쓰기를 적용한 평가 입력."""
    data = deep_merge(copy.deepcopy(BASE), overrides or {})
    return ValuationInput.model_validate(data)


@pytest.fixture
def base_dict() -> dict[str, Any]:
    return copy.deepcopy(BASE)
