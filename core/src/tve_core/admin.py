"""운영 관리 명령 (docs/ops/runbook.md).

tve-admin check                     운영 설정 점검 + DB 연결 + 감사 로그 검증
tve-admin gen-key                   TVE_SECRET_KEY·TVE_BLOB_KEY용 무작위 키 출력
tve-admin create-admin <아이디> <이름>   첫 관리자 계정 (비밀번호는 TVE_ADMIN_PASSWORD 또는 입력)
tve-admin verify-audit              감사 로그 해시 체인 검증 (위변조 시 종료 코드 2)
tve-admin export-audit <파일>        감사 로그를 JSON Lines로 내보내기 (외부 보관용)
tve-admin migrate                   DB 스키마를 최신 버전으로 (앱·워커 시작 시에도 자동 실행)
tve-admin purge-expired [--apply]   보존 기한이 지난 프로젝트 삭제 (기본은 목록만)
tve-admin revoke-sessions <아이디>   사용자의 로그인 세션을 모두 끊기
tve-admin live-check [--out 파일]    실제 LLM·공공 데이터 연결 점검 (키 확보 후)
tve-admin usage [프로젝트]            AI 사용량·비용 집계
tve-admin refpack keygen|build|install|list   기준 데이터 팩 (서명 키 생성, 만들기, 설치, 목록)
tve-admin rotate-blob-key           마스터 키 교체 (TVE_BLOB_KEY → TVE_BLOB_KEY_NEW, 앱 중지 후)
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

from .auth import Role, User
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


SYSTEM = User(username="system", display_name="운영 명령", roles=[Role.ADMIN])


def cmd_migrate(_: argparse.Namespace) -> int:
    from sqlalchemy import create_engine

    from . import migrate

    engine = create_engine(Settings.from_env().database_url)
    result = migrate.upgrade(engine)
    note = " (마이그레이션 도입 전 DB를 기준 버전으로 표시)" if result["stamped"] else ""
    print(f"스키마: {result['before'] or '없음'} → {result['after']}{note}")
    return 0


def cmd_purge_expired(args: argparse.Namespace) -> int:
    service = _service()
    expired = service.expired_projects()
    for p in expired:
        print(f"{p['id']}  {p['retain_until']}  {p['name']}")
    if not expired:
        print("보존 기한이 지난 프로젝트가 없습니다")
        return 0
    if not args.apply:
        print(f"{len(expired)}건. 삭제하려면 --apply를 붙이세요")
        return 0
    purged = service.purge_expired(SYSTEM)
    print(f"{len(purged)}건을 삭제했습니다 (데이터 키 파기 포함)")
    return 0


def cmd_revoke_sessions(args: argparse.Namespace) -> int:
    count = _service().revoke_sessions(SYSTEM, args.username, "운영 명령")
    print(f"{args.username}: 세션 {count}개를 끊었습니다")
    return 0


def cmd_rotate_blob_key(_: argparse.Namespace) -> int:
    new = os.environ.get("TVE_BLOB_KEY_NEW")
    if not new:
        print("TVE_BLOB_KEY_NEW에 새 키를 넣으세요 (tve-admin gen-key)", file=sys.stderr)
        return 1
    result = _service().rotate_master_key(SYSTEM, new)
    print(
        f"데이터 키 {result['projects']}개, 2단계 인증 비밀값 {result['mfa_secrets']}개를 "
        "새 키로 바꿨습니다"
    )
    print(
        "이제 TVE_BLOB_KEY를 새 값으로 바꾸고 앱·워커를 다시 시작하세요. "
        "옛 키는 백업 복원용으로 백업 보존 기간 동안 보관합니다"
    )
    return 0


def cmd_live_check(args: argparse.Namespace) -> int:
    from .connectors.base import EgressProxy
    from .livecheck import run_live_check
    from .llm.gateway import GatewayConfig

    service = _service()
    settings = service.settings
    report = run_live_check(
        profile=settings.profile,
        llm_config=GatewayConfig.load(settings.llm_config) if settings.llm_config else None,
        egress=EgressProxy(settings.egress_policy(), audit=service.audit),
    )
    print(report.to_text())
    if args.out:
        Path(args.out).write_text(report.model_dump_json(indent=2), encoding="utf-8")
    service.audit.append(
        SYSTEM.actor,
        "live_check",
        None,
        {r.target: r.status for r in report.results},
    )
    return 1 if report.failed else 0


def cmd_usage(args: argparse.Namespace) -> int:
    usage = _service().usage(SYSTEM, args.project)
    print(json.dumps(usage, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_pilot_report(args: argparse.Namespace) -> int:
    from datetime import date

    from .pilot import to_csv, to_json

    report = _service().pilot_report(
        SYSTEM,
        date.fromisoformat(args.since) if args.since else None,
        date.fromisoformat(args.until) if args.until else None,
        anonymous=args.anonymous,
        audit_format=f"cli-{args.format}",
    )
    text_out = (
        to_csv(report)
        if args.format == "csv"
        else json.dumps(to_json(report), ensure_ascii=False, indent=2)
    )
    if args.out:
        Path(args.out).write_text(text_out, encoding="utf-8", newline="")
        print(f"파일럿 지표 {len(report.projects)}건: {args.out}")
    else:
        sys.stdout.write(text_out.removeprefix("\ufeff") + ("" if args.format == "csv" else "\n"))
    return 0


def cmd_refpack(args: argparse.Namespace) -> int:
    from . import refpack

    if args.action == "keygen":
        private, public = refpack.keygen()
        print(f"개인키 (발행자만 보관): {private}")
        print(f"공개키 (설치 기관의 TVE_REFPACK_TRUSTED_KEYS): {public}")
        return 0
    if args.action == "build":
        key = os.environ.get("TVE_REFPACK_PRIVATE_KEY")
        if not key or not args.path or not args.out:
            print("TVE_REFPACK_PRIVATE_KEY, 기준표 폴더, --out이 필요합니다", file=sys.stderr)
            return 1
        data = refpack.build_pack(
            Path(args.path),
            pack_id=args.id,
            title=args.title,
            version=args.version,
            publisher=args.publisher,
            private_key_b64=key,
        )
        Path(args.out).write_bytes(data)
        print(f"팩을 만들었습니다: {args.out} ({len(data):,}바이트)")
        return 0
    service = _service()
    if args.action == "install":
        result = service.install_reference_pack(SYSTEM, Path(args.path).read_bytes())
        print(f"{result['pack']} {result['version']} 설치: {', '.join(result['tables'])}")
        return 0
    for t in service.reference_tables():
        print(f"{t['id']:28} v{t['version']:10} {t['status']:11} {t['origin']}")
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
    sub.add_parser("migrate", help="DB 스키마 업그레이드").set_defaults(func=cmd_migrate)
    p = sub.add_parser("purge-expired", help="보존 기한 지난 프로젝트 삭제")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_purge_expired)
    p = sub.add_parser("revoke-sessions", help="사용자 세션 모두 끊기")
    p.add_argument("username")
    p.set_defaults(func=cmd_revoke_sessions)
    sub.add_parser("rotate-blob-key", help="마스터 키 교체").set_defaults(func=cmd_rotate_blob_key)
    p = sub.add_parser("live-check", help="실제 외부 연결 점검")
    p.add_argument("--out")
    p.set_defaults(func=cmd_live_check)
    p = sub.add_parser("refpack", help="기준 데이터 팩")
    p.add_argument("action", choices=["keygen", "build", "install", "list"])
    p.add_argument("path", nargs="?", help="build: 기준표 폴더, install: 팩 파일")
    p.add_argument("--out")
    p.add_argument("--id", default="tve-reference")
    p.add_argument("--title", default="기술가치평가 기준표")
    p.add_argument("--version", default="1")
    p.add_argument("--publisher", default="발행자")
    p.set_defaults(func=cmd_refpack)
    p = sub.add_parser("pilot-report", help="파일럿 지표 보고서 (CSV·JSON)")
    p.add_argument("--since", help="시작일 YYYY-MM-DD (프로젝트 생성일, 한국 시각)")
    p.add_argument("--until", help="종료일 YYYY-MM-DD")
    p.add_argument("--format", choices=["json", "csv"], default="json")
    p.add_argument("--anonymous", action="store_true", help="프로젝트 이름 빼기")
    p.add_argument("--out", help="저장할 파일 (없으면 화면에 출력)")
    p.set_defaults(func=cmd_pilot_report)
    p = sub.add_parser("usage", help="AI 사용량·비용 집계")
    p.add_argument("project", nargs="?")
    p.set_defaults(func=cmd_usage)
    args = parser.parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
