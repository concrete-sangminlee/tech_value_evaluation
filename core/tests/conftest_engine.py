"""엔진 예시 입력 경로 (core 테스트에서 엔진과의 연결을 확인할 때 쓴다)."""

from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[2] / "engine" / "examples" / "ip_collateral_example.yaml"
