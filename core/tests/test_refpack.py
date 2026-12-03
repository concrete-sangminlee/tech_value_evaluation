"""C6 기준 데이터 팩: 서명 확인 설치, 변조 거부, 기관 기준표, 산정에 반영."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tve_core import refpack
from tve_core.auth import Role
from tve_core.service import ProjectService, Settings
from tve_core.web.app import create_app

from .test_workbench import PASSWORD, _csrf, _database_url, _login

TABLE = """id: kr-debt-spread-2021
title: 비상장 기업 규모별 추가위험 스프레드 (기관 검증본)
version: "2021-v2"
status: verified
source: 2021 실무가이드 표 26 (원문 대조)
data:
  spreads:
    large_unlisted: 0.00926
    medium: 0.01996
    small: 0.03234
    startup: 0.04666
"""


def _pack(tmp_path: Path, private: str, body: str = TABLE) -> bytes:
    d = tmp_path / "tables"
    d.mkdir(exist_ok=True)
    (d / "spread.yaml").write_text(body, encoding="utf-8")
    return refpack.build_pack(
        d,
        pack_id="kr-guide-2021",
        title="실무가이드 기준표",
        version="1.0",
        publisher="발행자",
        private_key_b64=private,
    )


@pytest.fixture
def keys() -> tuple[str, str]:
    return refpack.keygen()


def _service(tmp_path: Path, public: str | None) -> ProjectService:
    return ProjectService(
        Settings(
            database_url=_database_url(tmp_path),
            blob_dir=str(tmp_path / "blobs"),
            secret_key="t",
            profile="A",
            mfa_required_roles=[],
            force_password_change=False,
            refpack_trusted_keys=public,
        )
    )


def test_signed_pack_installs_and_overrides_builtin(tmp_path: Path, keys: tuple[str, str]) -> None:
    private, public = keys
    svc = _service(tmp_path, public)
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN, Role.EVALUATOR])
    before = svc.reference_store().get("kr-debt-spread-2021")
    assert before.status.value == "secondary"
    result = svc.install_reference_pack(admin, _pack(tmp_path, private))
    assert result == {"pack": "kr-guide-2021", "version": "1.0", "tables": ["kr-debt-spread-2021"]}
    after = svc.reference_store().get("kr-debt-spread-2021")
    assert after.version == "2021-v2" and after.status.value == "verified"
    row = next(t for t in svc.reference_tables() if t["id"] == "kr-debt-spread-2021")
    assert row["origin"] == "pack:kr-guide-2021@1.0" and row["installed_by"] == "admin"
    # 산정 결과의 기준표 목록에 설치한 버전이 남는다
    from tve_engine.io import read_document

    pid = svc.create_project(admin, "기준표", date(2026, 12, 31))
    data = read_document(
        Path(__file__).parents[2] / "engine" / "examples" / "ip_collateral_example.yaml"
    )
    svc.set_input(admin, pid, data)
    svc.confirm_parameters(admin, pid)
    used = {r.id: r.version for r in svc.run_valuation(admin, pid).references}
    assert used.get("kr-debt-spread-2021") == "2021-v2" or "kr-debt-spread-2021" not in used
    assert any(e.action == "reference.install" for e in svc.audit.events)


def test_pack_rejections(tmp_path: Path, keys: tuple[str, str]) -> None:
    private, public = keys
    good = _pack(tmp_path, private)
    other_private, _ = refpack.keygen()
    with pytest.raises(refpack.RefPackError, match="공개키가 없습니다"):
        refpack.read_pack(good, [])
    trusted = refpack.trusted_keys(public)
    with pytest.raises(refpack.RefPackError, match="서명"):
        refpack.read_pack(_pack(tmp_path, other_private), trusted)  # 신뢰하지 않는 발행자
    # 표 내용 변조
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(good)) as src, zipfile.ZipFile(buf, "w") as dst:
        for item in src.infolist():
            raw = src.read(item.filename)
            if item.filename.startswith("tables/"):
                raw = raw.replace(b"0.03234", b"0.01000")
            dst.writestr(item, raw)
    with pytest.raises(refpack.RefPackError, match="해시"):
        refpack.read_pack(buf.getvalue(), trusted)
    with pytest.raises(refpack.RefPackError, match="팩 파일 형식"):
        refpack.read_pack(b"not a zip", trusted)
    with pytest.raises(refpack.RefPackError, match="형식 오류"):
        refpack.parse_table("id: x\n")


def test_institution_table_and_admin_page(tmp_path: Path, keys: tuple[str, str]) -> None:
    private, public = keys
    svc = _service(tmp_path, public)
    svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    admin = svc.get_user("admin")
    # 서명 없는 기관 표는 '원문 확인'으로 올릴 수 없다
    svc.add_institution_table(admin, TABLE)
    row = next(t for t in svc.reference_tables() if t["id"] == "kr-debt-spread-2021")
    assert row["origin"] == "institution" and row["status"] == "secondary"

    client = TestClient(create_app(svc), follow_redirects=False)
    _login(client, "admin")
    page = client.get("/admin/references").text
    assert "kr-corporate-tax-2026" in page and "institution" in page
    token = _csrf(client, "/admin/references")
    r = client.post(
        "/admin/references/pack",
        data={"csrf": token},
        files={"file": ("pack.zip", _pack(tmp_path, private), "application/zip")},
    )
    assert r.status_code == 303
    assert "pack:kr-guide-2021@1.0" in client.get("/admin/references").text
    token = _csrf(client, "/admin/references")
    r = client.post(
        "/admin/references/pack",
        data={"csrf": token},
        files={"file": ("bad.zip", b"junk", "application/zip")},
    )
    assert "팩 파일 형식" in client.get("/admin/references").text


def test_tax_table_follows_valuation_date(tmp_path: Path) -> None:
    svc = _service(tmp_path, None)
    kim = svc.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR])
    new = svc.create_project(kim, "2026", date(2026, 12, 31))
    old = svc.create_project(kim, "2024", date(2024, 6, 30))
    assert svc.input_draft(kim, new)[0]["tax"]["table"] == "kr-corporate-tax-2026"
    assert svc.input_draft(kim, old)[0]["tax"]["table"] == "kr-corporate-tax-2023"


def test_refpack_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tve_core import admin as cli

    private, public = refpack.keygen()
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "spread.yaml").write_text(TABLE, encoding="utf-8")
    monkeypatch.setenv("TVE_DATABASE_URL", _database_url(tmp_path))
    monkeypatch.setenv("TVE_BLOB_DIR", str(tmp_path / "blobs"))
    monkeypatch.setenv("TVE_REFPACK_PRIVATE_KEY", private)
    monkeypatch.setenv("TVE_REFPACK_TRUSTED_KEYS", public)
    assert cli.main(["refpack", "keygen"]) == 0 and "공개키" in capsys.readouterr().out
    out = tmp_path / "pack.zip"
    assert (
        cli.main(["refpack", "build", str(tmp_path / "t"), "--out", str(out), "--version", "2"])
        == 0
    )
    assert cli.main(["refpack", "install", str(out)]) == 0
    assert cli.main(["refpack", "list"]) == 0
    listing = capsys.readouterr().out
    assert "pack:tve-reference@2" in listing and "kr-corporate-tax-2026" in listing
