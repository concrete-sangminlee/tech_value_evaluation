"""C3: 백신 연동(clamd), 개인정보 탐지·마스킹, 마스터 키 교체."""

from __future__ import annotations

import base64
import contextlib
import secrets
import socket
import struct
import threading
from datetime import date
from pathlib import Path

import pytest

from tve_core import policy
from tve_core.auth import Role
from tve_core.scanning import ClamdScanner, find_pii, mask_pii
from tve_core.service import ProjectService, Settings, StateError

from .test_workbench import PASSWORD, _database_url

EICAR_MARK = b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE"


class FakeClamd:
    """clamd INSTREAM을 흉내 낸다: EICAR 표식이 있으면 FOUND."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        self.received: list[bytes] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while not buf.startswith(b"zINSTREAM\0") or len(buf) < 10:
                    buf += conn.recv(4096)
                buf = buf[len(b"zINSTREAM\0") :]
                data = b""
                while True:
                    while len(buf) < 4:
                        buf += conn.recv(65536)
                    (n,) = struct.unpack(">I", buf[:4])
                    buf = buf[4:]
                    if n == 0:
                        break
                    while len(buf) < n:
                        buf += conn.recv(65536)
                    data, buf = data + buf[:n], buf[n:]
                self.received.append(data)
                reply = (
                    b"stream: Eicar-Test-Signature FOUND\0"
                    if EICAR_MARK in data
                    else b"stream: OK\0"
                )
                conn.sendall(reply)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)  # accept 대기를 풀고 새 연결을 거부
        self.sock.close()


def _service(tmp_path: Path, **kw: object) -> ProjectService:
    return ProjectService(
        Settings(
            database_url=_database_url(tmp_path),
            blob_dir=str(tmp_path / "blobs"),
            secret_key="test",
            profile="A",
            mfa_required_roles=[],
            force_password_change=False,
            **kw,  # type: ignore[arg-type]
        )
    )


def test_clamd_scanner_protocol() -> None:
    fake = FakeClamd()
    scanner = ClamdScanner("127.0.0.1", fake.port)
    big = b"x" * 200_000  # 여러 조각으로 나뉘어 전송
    assert scanner.scan(big).clean and fake.received[-1] == big
    infected = scanner.scan(b"..." + EICAR_MARK + b"...")
    assert not infected.clean and infected.signature == "Eicar-Test-Signature"
    fake.close()
    down = ClamdScanner("127.0.0.1", fake.port, timeout=1).scan(b"x")
    assert not down.clean and down.error and "연결 실패" in down.error
    with pytest.raises(ValueError):
        ClamdScanner.from_url("http://av:3310")


def test_upload_blocked_when_infected_or_scanner_down(tmp_path: Path) -> None:
    fake = FakeClamd()
    svc = _service(tmp_path, av_url=f"clamd://127.0.0.1:{fake.port}")
    kim = svc.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR, Role.ADMIN])
    pid = svc.create_project(kim, "백신", date(2026, 12, 31))
    svc.upload(kim, pid, "ok.txt", "회사명: 정상\n본문".encode())
    with pytest.raises(ValueError, match="악성코드"):
        svc.upload(kim, pid, "bad.txt", b"x" + EICAR_MARK)
    assert len(svc.documents(kim, pid)) == 1
    assert any(e.action == "upload.infected" for e in svc.audit.events)
    fake.close()
    with pytest.raises(StateError, match="백신 검사를 할 수 없어"):
        svc.upload(kim, pid, "later.txt", b"text")
    # 실패 허용 설정이면 경고만 남기고 받는다
    open_svc = _service(
        tmp_path / "open", av_url=f"clamd://127.0.0.1:{fake.port}", av_fail_open=True
    )
    lee = open_svc.create_user("lee", "lee", PASSWORD, [Role.EVALUATOR])
    pid2 = open_svc.create_project(lee, "실패 허용", date(2026, 12, 31))
    open_svc.upload(lee, pid2, "a.txt", b"text")
    assert any(e.action == "upload.scan_error" for e in open_svc.audit.events)


def test_pii_detection_and_masking(tmp_path: Path) -> None:
    text = (
        "담당 홍길동 800101-1234567, 연락처 010-1234-5678, kim@example.com, 주문번호 991399-1234567"
    )
    found = find_pii(text)
    assert found == {"rrn": 1, "phone": 1, "email": 1}  # 991399는 생년월일이 아니다
    masked = mask_pii(text)
    assert "1234567" not in masked.split("주문번호")[0] and "800101-1******" in masked
    assert "010-1234-****" in masked and "k***@example.com" in masked

    plain = _service(tmp_path / "plain")
    kim = plain.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR])
    pid = plain.create_project(kim, "개인정보", date(2026, 12, 31))
    doc = plain.upload(kim, pid, "a.txt", f"회사명: 가상\n{text}".encode())
    assert any("개인정보 의심" in w for w in doc.warnings) and "800101-1234567" in doc.text()

    masking = _service(tmp_path / "mask", pii_mask=True)
    lee = masking.create_user("lee", "lee", PASSWORD, [Role.EVALUATOR])
    pid = masking.create_project(lee, "가림", date(2026, 12, 31))
    doc = masking.upload(lee, pid, "a.txt", f"회사명: 가상\n{text}".encode())
    assert "800101-1234567" not in doc.text() and "010-1234-5678" not in doc.text()
    # 원본 파일은 그대로 (암호화 보관)
    with masking.db.session() as s:
        from sqlalchemy import select

        from tve_core.storage import DocumentRow

        key = s.scalars(select(DocumentRow.blob_key)).first()
    assert "800101-1234567" in masking.blobs.get(str(key)).decode()


def test_master_key_rotation(tmp_path: Path) -> None:
    old = base64.b64encode(secrets.token_bytes(32)).decode()
    new = base64.b64encode(secrets.token_bytes(32)).decode()
    svc = _service(tmp_path, blob_key=old)
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN, Role.EVALUATOR])
    pid = svc.create_project(admin, "키 교체", date(2026, 12, 31))
    svc.upload(admin, pid, "a.txt", "회사명: 키\n원문 내용".encode())
    secret, _ = svc.mfa_begin(admin)
    svc.mfa_confirm(admin, policy.totp(secret))

    result = svc.rotate_master_key(admin, new)
    assert result == {"projects": 1, "mfa_secrets": 1}
    assert not list((tmp_path / "blobs").glob("*/.dek.new"))

    # 새 키로 다시 띄워도 원문과 2단계 인증이 동작한다
    restarted = _service(tmp_path, blob_key=new)
    assert (
        "원문 내용"
        in restarted.blobs.get(
            next(
                str(p.relative_to(tmp_path / "blobs"))
                for p in (tmp_path / "blobs").glob(f"{pid}/[0-9a-f]*")
            )
        ).decode()
    )
    import time

    assert restarted.verify_second_factor("admin", policy.totp(secret, at=time.time() + 30))
    # 옛 키로는 더 이상 데이터 키를 풀 수 없다
    stale = _service(tmp_path, blob_key=old)
    with pytest.raises(Exception):  # noqa: B017
        stale.blobs.get(
            next(
                str(p.relative_to(tmp_path / "blobs"))
                for p in (tmp_path / "blobs").glob(f"{pid}/[0-9a-f]*")
            )
        )
    assert any(e.action == "key.rotate" for e in restarted.audit.events)
