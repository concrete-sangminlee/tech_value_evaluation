"""Phase G3: 코드 구조 규칙 (서비스 층 순서, 모듈 크기)."""

from __future__ import annotations

import ast
from pathlib import Path

import tve_core.service as service_pkg
import tve_core.web as web_pkg

LAYERS = [
    "base",
    "accounts",
    "organization",
    "projects",
    "documents",
    "analysis",
    "jobs",
    "valuation",
    "reports",
    "exports",
    "metrics",
]
SERVICE_DIR = Path(service_pkg.__file__).parent
WEB_DIR = Path(web_pkg.__file__).parent


def _methods(layer: str) -> dict[str, ast.FunctionDef]:
    tree = ast.parse((SERVICE_DIR / f"{layer}.py").read_text(encoding="utf-8"))
    out: dict[str, ast.FunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.endswith(("Layer", "Base")):
            out |= {f.name: f for f in node.body if isinstance(f, ast.FunctionDef)}
    return out


def test_service_layers_only_call_lower_layers() -> None:
    methods = {layer: _methods(layer) for layer in LAYERS}
    owner = {name: layer for layer, ms in methods.items() for name in ms}
    assert len(owner) == sum(len(ms) for ms in methods.values()), (
        "같은 이름의 메서드가 두 층에 있다"
    )
    upward = []
    for layer, ms in methods.items():
        for name, fn in ms.items():
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "self"
                    and node.attr in owner
                    and LAYERS.index(owner[node.attr]) > LAYERS.index(layer)
                ):
                    upward.append(f"{layer}.{name} → {owner[node.attr]}.{node.attr}")
    assert upward == []


def test_service_and_web_modules_stay_small() -> None:
    files = [*SERVICE_DIR.glob("*.py"), *WEB_DIR.glob("*.py"), *WEB_DIR.glob("routes/*.py")]
    sizes = {f.name: len(f.read_text(encoding="utf-8").splitlines()) for f in files}
    assert max(sizes.values()) <= 1000, sizes
