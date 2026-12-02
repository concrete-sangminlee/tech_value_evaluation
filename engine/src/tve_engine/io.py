"""입력 파일 읽기."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from .models import ValuationInput


def read_document(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    data = json.loads(text) if p.suffix.lower() == ".json" else yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"입력 파일의 최상위는 매핑이어야 합니다: {p}")
    return data


def load_input(path: str | Path) -> ValuationInput:
    return ValuationInput.model_validate(read_document(path))
