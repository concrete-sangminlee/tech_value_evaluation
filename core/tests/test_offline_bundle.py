"""D4 폐쇄망 설치 번들: 서명·해시·목록 밖 파일 확인 (deploy/offline-bundle.sh)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "deploy" / "offline-bundle.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("openssl") is None or shutil.which("bash") is None, reason="openssl 필요"
)


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True)


@pytest.fixture
def keys(tmp_path: Path) -> Path:
    r = _run("keygen", str(tmp_path / "keys"))
    assert r.returncode == 0, r.stderr
    return tmp_path / "keys"


def test_build_and_verify(tmp_path: Path, keys: Path) -> None:
    out = tmp_path / "bundle"
    r = _run(
        "build",
        str(out),
        "--key",
        str(keys / "bundle-signing.pem"),
        "--no-images",
        "--version",
        "t1",
    )
    assert r.returncode == 0, r.stderr
    files = (out / "SHA256SUMS").read_text().splitlines()
    names = {line[66:] for line in files}
    assert {"VERSION", "deploy/docker-compose.yml", "deploy/.env.example"} <= names
    assert "deploy/.env" not in names and not (out / "deploy" / ".env").exists()  # 비밀값 제외
    r = _run("verify", str(out), "--pub", str(keys / "bundle-signing.pub.pem"))
    assert r.returncode == 0 and "확인 완료" in r.stdout and "버전: t1" in r.stdout, r.stderr

    # 공개키 없이 확인하지 않는다
    assert _run("verify", str(out)).returncode != 0


def test_verify_detects_tampering(tmp_path: Path, keys: Path) -> None:
    out = tmp_path / "bundle"
    assert (
        _run("build", str(out), "--key", str(keys / "bundle-signing.pem"), "--no-images").returncode
        == 0
    )
    pub = str(keys / "bundle-signing.pub.pem")

    compose = out / "deploy" / "docker-compose.yml"
    original = compose.read_bytes()
    compose.write_bytes(original + b"\n# changed\n")
    r = _run("verify", str(out), "--pub", pub)
    assert r.returncode != 0 and "해시가 맞지 않는" in r.stderr
    compose.write_bytes(original)

    (out / "extra.sh").write_text("echo hi")
    r = _run("verify", str(out), "--pub", pub)
    assert r.returncode != 0 and "목록에 없는 파일" in r.stderr
    (out / "extra.sh").unlink()

    sums = out / "SHA256SUMS"
    sums.write_text(sums.read_text().replace("VERSION", "VERSION2", 1))
    r = _run("verify", str(out), "--pub", pub)
    assert r.returncode != 0 and "서명이 맞지 않습니다" in r.stderr

    # 다른 발행자의 키
    other = tmp_path / "other"
    assert _run("keygen", str(other)).returncode == 0
    sums.write_text(sums.read_text().replace("VERSION2", "VERSION", 1))
    r = _run("verify", str(out), "--pub", str(other / "bundle-signing.pub.pem"))
    assert r.returncode != 0 and "서명이 맞지 않습니다" in r.stderr
    assert _run("verify", str(out), "--pub", pub).returncode == 0
