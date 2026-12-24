"""기준 데이터 팩 (Phase C C6): 서명된 기준표 묶음과 기관 보유 기준표.

팩 형식 (zip):
    manifest.json   id, title, version, issued, publisher, tables[{file, sha256}]
    manifest.sig    manifest.json 바이트에 대한 Ed25519 서명 (base64)
    tables/*.yaml   엔진 기준표 형식 (tve_engine.reference.ReferenceTable)

설치할 때 신뢰하는 공개키(TVE_REFPACK_TRUSTED_KEYS, base64 원시 키를 쉼표로 구분)로 서명을
확인하고, 표마다 해시를 맞춘다. 폐쇄망에는 팩 파일만 반입하면 된다.

기관 보유 기준표(예: 기관이 라이선스를 가진 산업기술요소표)는 관리자가 YAML로 올린다. 서명이
없으므로 출처를 '기관'으로 표시하고, 평가 결과의 기준표 목록에 그대로 남는다.
"""

from __future__ import annotations

import base64
import hashlib
import io
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import BaseModel, Field
from tve_engine.reference import ReferenceTable

from .clock import today

MAX_PACK_BYTES = 20 * 1024 * 1024


class RefPackError(ValueError):
    pass


class PackEntry(BaseModel):
    file: str
    sha256: str


class Manifest(BaseModel):
    id: str
    title: str
    version: str
    issued: date
    publisher: str
    tables: list[PackEntry] = Field(min_length=1)


def keygen() -> tuple[str, str]:
    """(개인키, 공개키) base64. 개인키는 팩을 만드는 쪽만 보관한다."""
    private = Ed25519PrivateKey.generate()
    raw_private = private.private_bytes_raw()
    raw_public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(raw_private).decode(), base64.b64encode(raw_public).decode()


def build_pack(
    tables_dir: Path,
    *,
    pack_id: str,
    title: str,
    version: str,
    publisher: str,
    private_key_b64: str,
) -> bytes:
    """기준표 YAML 폴더로 서명된 팩을 만든다 (발행자용)."""
    private = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_key_b64))
    entries, files = [], {}
    for path in sorted(tables_dir.glob("*.y*ml")):
        raw = path.read_bytes()
        ReferenceTable.model_validate(yaml.safe_load(raw))  # 형식 확인
        name = f"tables/{path.name}"
        files[name] = raw
        entries.append(PackEntry(file=name, sha256=hashlib.sha256(raw).hexdigest()))
    if not entries:
        raise RefPackError(f"기준표 YAML이 없습니다: {tables_dir}")
    manifest = Manifest(
        id=pack_id,
        title=title,
        version=version,
        issued=today(),
        publisher=publisher,
        tables=entries,
    )
    manifest_bytes = manifest.model_dump_json(indent=2).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", manifest_bytes)
        z.writestr("manifest.sig", base64.b64encode(private.sign(manifest_bytes)))
        for name, raw in files.items():
            z.writestr(name, raw)
    return buf.getvalue()


def trusted_keys(spec: str | None) -> list[Ed25519PublicKey]:
    keys = []
    for item in (spec or "").split(","):
        item = item.strip()
        if item:
            keys.append(Ed25519PublicKey.from_public_bytes(base64.b64decode(item)))
    return keys


def read_pack(data: bytes, keys: list[Ed25519PublicKey]) -> tuple[Manifest, list[ReferenceTable]]:
    """서명·해시를 확인하고 기준표를 돌려준다. 하나라도 맞지 않으면 RefPackError."""
    if len(data) > MAX_PACK_BYTES:
        raise RefPackError("팩 파일이 너무 큽니다")
    if not keys:
        raise RefPackError("신뢰하는 공개키가 없습니다 (TVE_REFPACK_TRUSTED_KEYS)")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise RefPackError("팩 파일 형식이 아닙니다") from exc
    with z:
        names = set(z.namelist())
        if not {"manifest.json", "manifest.sig"} <= names:
            raise RefPackError("manifest.json 또는 manifest.sig가 없습니다")
        manifest_bytes = z.read("manifest.json")
        signature = base64.b64decode(z.read("manifest.sig"))
        if not any(_verifies(k, signature, manifest_bytes) for k in keys):
            raise RefPackError("서명이 맞지 않습니다 (신뢰하지 않는 발행자이거나 변조됨)")
        manifest = Manifest.model_validate_json(manifest_bytes)
        tables = []
        for entry in manifest.tables:
            if entry.file not in names:
                raise RefPackError(f"팩에 없는 파일: {entry.file}")
            raw = z.read(entry.file)
            if hashlib.sha256(raw).hexdigest() != entry.sha256:
                raise RefPackError(f"해시가 맞지 않습니다: {entry.file}")
            tables.append(parse_table(raw))
    return manifest, tables


def _verifies(key: Ed25519PublicKey, signature: bytes, message: bytes) -> bool:
    try:
        key.verify(signature, message)
    except InvalidSignature:
        return False
    return True


def parse_table(raw: bytes | str) -> ReferenceTable:
    try:
        data: Any = yaml.safe_load(raw)
        return ReferenceTable.model_validate(data)
    except Exception as exc:
        raise RefPackError(f"기준표 형식 오류: {exc}") from exc
