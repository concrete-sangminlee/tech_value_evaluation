from __future__ import annotations

import base64
import secrets
from pathlib import Path

import pytest

from tve_core import admin
from tve_core.service import Settings
from tve_core.storage import BLOB_MAGIC, BlobStore


def test_encrypted_blobs_hide_content_and_shred(tmp_path: Path) -> None:
    store = BlobStore(tmp_path, secrets.token_bytes(32))
    data = "회사명: 비밀소재\n핵심 공정 400도".encode()
    key = store.put(data, namespace="prj_a")
    raw = (tmp_path / key).read_bytes()
    assert raw.startswith(BLOB_MAGIC) and "비밀소재".encode() not in raw
    assert (tmp_path / key).stat().st_mode & 0o077 == 0  # 소유자 전용
    assert (tmp_path / "prj_a").stat().st_mode & 0o077 == 0
    assert store.get(key) == data
    assert store.put(data, namespace="prj_a") == key  # 같은 내용은 한 번만 저장
    # 프로젝트가 다르면 데이터 키도, 파일 이름도 다르다
    assert store.put(data, namespace="prj_b").split("/")[1] != key.split("/")[1]

    backup = raw  # 삭제 전 백업에 남은 사본
    assert store.delete_namespace("prj_a") == 1
    (tmp_path / key).parent.mkdir()
    (tmp_path / key).write_bytes(backup)
    with pytest.raises(PermissionError, match="데이터 키"):
        store.get(key)


def test_blob_store_rejects_bad_paths_and_wrong_key(tmp_path: Path) -> None:
    store = BlobStore(tmp_path, secrets.token_bytes(32))
    key = store.put(b"x", namespace="prj")
    with pytest.raises(PermissionError):
        store.get("prj/.dek")
    with pytest.raises(PermissionError):
        store.get("../outside")
    with pytest.raises(ValueError):
        store.put(b"x", namespace="../up")
    with pytest.raises(PermissionError, match="TVE_BLOB_KEY"):
        BlobStore(tmp_path).get(key)
    with pytest.raises(Exception):  # noqa: B017 - 다른 마스터 키로는 데이터 키를 풀 수 없다
        BlobStore(tmp_path, secrets.token_bytes(32)).get(key)
    plain = BlobStore(tmp_path / "plain")
    k = plain.put(b"legacy", namespace="old")
    assert BlobStore(tmp_path / "plain", secrets.token_bytes(32)).get(k) == b"legacy"


def test_settings_key_and_production_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    monkeypatch.setenv("TVE_BLOB_KEY", key)
    monkeypatch.setenv("TVE_SECURE_COOKIES", "1")
    settings = Settings.from_env()
    assert settings.master_key() is not None and len(settings.master_key() or b"") == 32
    warnings = settings.production_warnings()
    assert any("TVE_SECRET_KEY" in w for w in warnings)
    assert any("SQLite" in w for w in warnings)
    assert not any("TVE_BLOB_KEY" in w for w in warnings)
    with pytest.raises(ValueError):
        Settings(blob_key=base64.b64encode(b"short").decode()).master_key()


def test_admin_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TVE_DATABASE_URL", f"sqlite:///{tmp_path}/db.sqlite")
    monkeypatch.setenv("TVE_BLOB_DIR", str(tmp_path / "blobs"))
    monkeypatch.setenv("TVE_ADMIN_PASSWORD", "admin-password-123")
    assert admin.main(["gen-key"]) == 0
    assert "TVE_BLOB_KEY=" in capsys.readouterr().out
    assert admin.main(["create-admin", "root", "관리자"]) == 0
    assert admin.main(["create-admin", "root2", "관리자"]) == 1
    assert admin.main(["verify-audit"]) == 0
    out = tmp_path / "audit.jsonl"
    assert admin.main(["export-audit", str(out)]) == 0
    assert out.read_text(encoding="utf-8").count("\n") >= 1
    assert admin.main(["check"]) == 1  # 개발 설정이므로 경고가 있다
    assert "SQLite" in capsys.readouterr().out
