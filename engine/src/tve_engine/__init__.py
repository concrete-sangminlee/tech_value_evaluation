"""기술가치평가 가치산정 엔진.

from tve_engine import load_input, evaluate
result = evaluate(load_input("examples/ip_collateral_example.yaml"))
print(result.tech_value)
"""

from __future__ import annotations

__version__ = "0.1.0"

from .io import load_input
from .models import ValuationInput, ValuationResult
from .reference import ReferenceStore
from .valuation import Evaluation, evaluate, evaluate_full

__all__ = [
    "Evaluation",
    "ReferenceStore",
    "ValuationInput",
    "ValuationResult",
    "__version__",
    "evaluate",
    "evaluate_full",
    "load_input",
]
