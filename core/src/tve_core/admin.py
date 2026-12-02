"""운영 관리 명령 (docs/ops/runbook.md).

tve-admin check                     운영 설정 점검 + DB 연결 + 감사 로그 검증
tve-admin gen-key                   TVE_SECRET_KEY·TVE_BLOB_KEY용 무작위 키 출력
tve-admin create-admin <아이디> <이름>   첫 관리자 계정 (비밀번호는 TVE_ADMIN_PASSWORD 또는 입력)
tve-admin verify-audit              감사 로그 해시 체인 검증 (위변조 시 종료 코드 2)
tve-admin export-audit <파일>        감사 로그를 JSON Lines로 내보내기 (외부 보관용)
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import secrets
import sys
from pathlib import Path

from sqlalchemy import text

from .auth import Role
from .service import ProjectService, Settings


def _service() -> ProjectService:
    return ProjectService(Settings.from_env())


def cmd_gen_key(_: argparse.Namespace) -> int:
    print(f"TVE_SECRET_KEY={secrets.token_hex(32)}")
    print(f"TVE_BLOB_KEY={base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()}")
    return 0


def cmd_check(_: argparse.Namespace) -> int:
    settings = Settings.from_env()
    problems = settings.production_warnings()
    service = ProjectService(settings)
    with service.db.session() as s:
        s.execute(text("select 1"))
    print("DB 연결: 정상")
    result = service.audit.verify()
    print(f"감사 로그: {'정상' if result.ok else '오류'} ({result.checked}건)")
    if not result.ok:
        problems.append(f"감사 로그 체인 오류: seq {result.broken_at}: {result.reason}")
    for p in problems:
        print(f"[경고] {p}")
    if not problems:
        print("운영 설정 점검: 통과")
    return 1 if problems else 0


def cmd_create_admin(args: argparse.Namespace) -> int:
    service = _service()
    if service.has_users():
        print("이미 계정이 있습니다. 추가 계정은 관리자 화면에서 만드세요", file=sys.stderr)
        return 1
    password = os.environ.get("TVE_ADMIN_PASSWORD") or getpass.getpass("비밀번호: ")
    service.create_user(args.username, args.name, password, [Role.ADMIN])
    print(f"관리자 계정을 만들었습니다: {args.username}")
    return 0


def cmd_verify_audit(_: argparse.Namespace) -> int:
    result = _service().audit.verify()
    print(
        f"{'정상' if result.ok else '오류'}: {result.checked}건 확인"
        + (f", seq {result.broken_at}: {result.reason}" if not result.ok else "")
    )
    return 0 if result.ok else 2


def cmd_export_audit(args: argparse.Namespace) -> int:
    events = _service().audit.events
    with Path(args.path).open("w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e.model_dump(mode="json"), ensure_ascii=False) + "\n")
    print(f"{len(events)}건을 내보냈습니다: {args.path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tve-admin", description="기술가치평가 워크벤치 운영 명령"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="운영 설정 점검").set_defaults(func=cmd_check)
    sub.add_parser("gen-key", help="무작위 키 생성").set_defaults(func=cmd_gen_key)
    p = sub.add_parser("create-admin", help="첫 관리자 계정")
    p.add_argument("username")
    p.add_argument("name")
    p.set_defaults(func=cmd_create_admin)
    sub.add_parser("verify-audit", help="감사 로그 검증").set_defaults(func=cmd_verify_audit)
    p = sub.add_parser("export-audit", help="감사 로그 내보내기")
    p.add_argument("path")
    p.set_defaults(func=cmd_export_audit)
    args = parser.parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
