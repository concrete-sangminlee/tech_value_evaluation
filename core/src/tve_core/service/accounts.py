"""사용자·계정 보안(로그인 실패 잠금·2단계 인증·통합 로그인·비밀번호·키 교체)·세션·평가자 자격."""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select

from ..auth import AuthorizationError, Role, User, hash_password, require, verify_password
from ..policy import (
    HISTORY,
    hash_recovery,
    new_recovery_codes,
    new_totp_secret,
    otpauth_uri,
    password_problems,
    seal,
    unseal,
    verify_totp,
)
from ..reports.models import strip_control
from ..storage import AuthFailureRow, SessionRow, UserRow, now
from ._common import (
    PRIVILEGED_ROLES,
    NotFoundError,
    Settings,
    StateError,
    _qr_data_uri,
    _token_hash,
    _utc,
)
from .base import ServiceBase


class AccountsLayer(ServiceBase):
    def create_user(
        self,
        username: str,
        display_name: str,
        password: str,
        roles: list[Role],
        *,
        by: User | None = None,
    ) -> User:
        with self.db.session() as s, s.begin():
            has_users = s.scalars(select(UserRow).limit(1)).first() is not None
            if has_users:
                if by is None:
                    raise AuthorizationError("관리자만 사용자를 만들 수 있습니다")
                require(by, Role.ADMIN)
            if s.scalars(select(UserRow).where(UserRow.username == username)).first():
                raise ValueError(f"이미 있는 사용자입니다: {username}")
            problems = password_problems(password, username)
            if problems:
                raise ValueError("비밀번호 규칙: " + "; ".join(problems))
            s.add(
                UserRow(
                    username=username,
                    display_name=display_name,
                    password_hash=hash_password(password),
                    roles=[r.value for r in roles],
                    password_changed_at=now(),
                    # 관리자가 정해 준 임시 비밀번호는 첫 로그인 때 바꾸게 한다
                    must_change_password=bool(by) and self.settings.force_password_change,
                )
            )
        self.audit.append(
            by.actor if by else "system:bootstrap",
            "user.create",
            None,
            {"username": username, "roles": [r.value for r in roles]},
        )
        return User(username=username, display_name=display_name, roles=roles)

    def _failure_key(self, kind: str, username: str) -> str:
        if kind == "login":
            return "login:" + hashlib.sha256(username.encode()).hexdigest()[:40]
        return f"{kind}:{username}"[:128]

    def _recent_failures(self, key: str) -> int:
        since = now() - timedelta(seconds=self.settings.login_lockout_seconds)
        with self.db.session() as s:
            rows = s.scalars(
                select(AuthFailureRow.id).where(
                    AuthFailureRow.key == key, AuthFailureRow.at >= since
                )
            )
            return len(list(rows))

    def _record_failure(self, key: str) -> None:
        cutoff = now() - timedelta(seconds=max(self.settings.login_lockout_seconds, 86400))
        with self.db.session() as s, s.begin():
            s.add(AuthFailureRow(key=key, at=now()))
            s.execute(delete(AuthFailureRow).where(AuthFailureRow.at < cutoff))

    def _clear_failures(self, key: str) -> None:
        with self.db.session() as s, s.begin():
            s.execute(delete(AuthFailureRow).where(AuthFailureRow.key == key))

    def _login_actor(self, username: str, exists: bool) -> str:
        # 없는 아이디는 원문을 남기지 않는다
        # (아이디 칸에 잘못 친 비밀번호가 감사 로그에 영구히 남는 것 방지)
        if exists:
            return f"user:{username}"
        return "unknown:" + hashlib.sha256(username.encode()).hexdigest()[:16]

    def authenticate(self, username: str, password: str) -> User | None:
        """로그인. 연속 실패가 한도를 넘으면 일정 시간 잠근다 (DB 기록, 모든 워커 공통).

        통합 로그인(SSO)에 연결된 계정은 로컬 비밀번호로 로그인할 수 없다 (2단계 인증 우회 방지).
        관리자가 연결을 풀면 다시 쓸 수 있다.
        """
        key = self._failure_key("login", username)
        with self.db.session() as s:
            row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            exists = row is not None
            sso_bound = bool(row is not None and row.sso_subject)
            ok = row is not None and row.active and verify_password(password, row.password_hash)
        actor = self._login_actor(username, exists)
        if self._recent_failures(key) >= self.settings.login_max_failures:
            self.audit.append(actor, "auth.locked", None, {})
            return None
        if ok and sso_bound:
            self.audit.append(actor, "auth.local_blocked", None, {"reason": "sso_bound"})
            self._record_failure(key)
            return None
        self.audit.append(actor, "auth.login" if ok else "auth.failed", None, {})
        if ok:
            self._clear_failures(key)
            return self.get_user(username)
        self._record_failure(key)
        return None

    def is_locked(self, username: str) -> bool:
        return self._recent_failures(self._failure_key("login", username)) >= (
            self.settings.login_max_failures
        )

    def is_sso_bound(self, username: str) -> bool:
        with self.db.session() as s:
            row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            return bool(row is not None and row.sso_subject)

    def get_user(self, username: str) -> User:
        with self.db.session() as s:
            row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            if row is None or not row.active:
                raise NotFoundError(f"사용자를 찾을 수 없습니다: {username}")
            return User(
                username=row.username,
                display_name=row.display_name,
                roles=[Role(r) for r in row.roles],
            )

    def has_users(self) -> bool:
        with self.db.session() as s:
            return s.scalars(select(UserRow).limit(1)).first() is not None

    def _mfa_master(self) -> bytes:
        return (
            self.settings.master_key() or hashlib.sha256(self.settings.secret_key.encode()).digest()
        )

    def _user_row(self, s: Any, username: str) -> UserRow:
        row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
        if row is None:
            raise NotFoundError(f"사용자를 찾을 수 없습니다: {username}")
        return row  # type: ignore[no-any-return]

    def login(self, username: str, password: str) -> tuple[User | None, str]:
        """비밀번호 확인. 결과: ok(바로 로그인), mfa(2단계 인증 필요), invalid, locked."""
        user = self.authenticate(username, password)
        if user is None:
            return None, "locked" if self.is_locked(username) else "invalid"
        with self.db.session() as s:
            mfa = self._user_row(s, username).mfa_enabled
        return user, "mfa" if mfa else "ok"

    def verify_second_factor(self, username: str, code: str) -> bool:
        """TOTP 코드(재사용 불가) 또는 1회용 복구 코드 확인."""
        key = self._failure_key("mfa", username)
        if self._recent_failures(key) >= self.settings.login_max_failures:
            self.audit.append(f"user:{username}", "auth.mfa_locked", None, {})
            return False
        ok, method = False, "totp"
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            if row.mfa_enabled and row.mfa_secret:
                step = verify_totp(unseal(row.mfa_secret, self._mfa_master()), code)
                if step is not None and (row.mfa_last_step is None or step > row.mfa_last_step):
                    row.mfa_last_step, ok = step, True
                elif step is None and hash_recovery(code) in (row.recovery_codes or []):
                    row.recovery_codes = [c for c in row.recovery_codes if c != hash_recovery(code)]
                    ok, method = True, "recovery"
        self.audit.append(
            f"user:{username}", "auth.mfa" if ok else "auth.mfa_failed", None, {"method": method}
        )
        if ok:
            self._clear_failures(key)
        else:
            self._record_failure(key)
        return ok

    def mfa_begin(self, user: User) -> tuple[str, str]:
        """2단계 인증 등록 시작: 새 비밀값과 인증 앱용 URI (확인 전에는 켜지지 않는다)."""
        secret = new_totp_secret()
        with self.db.session() as s, s.begin():
            row = self._user_row(s, user.username)
            if row.mfa_enabled:
                raise StateError("이미 2단계 인증을 쓰고 있습니다")
            row.mfa_secret = seal(secret, self._mfa_master())
        return secret, otpauth_uri(secret, user.username)

    def mfa_pending(self, user: User) -> dict[str, str] | None:
        """등록을 시작했지만 아직 확인하지 않은 2단계 인증 (인증 앱에 넣을 키·주소).
        코드를 잘못 넣어도 같은 키로 다시 시도할 수 있다."""
        with self.db.session() as s:
            row = self._user_row(s, user.username)
            if row.mfa_enabled or not row.mfa_secret:
                return None
            secret = unseal(row.mfa_secret, self._mfa_master())
        uri = otpauth_uri(secret, user.username)
        return {"secret": secret, "uri": uri, "qr": _qr_data_uri(uri)}

    def mfa_confirm(self, user: User, code: str) -> list[str]:
        """인증 앱 코드로 등록을 마친다. 복구 코드(한 번만 보여 줌)를 돌려준다."""
        codes = new_recovery_codes()
        with self.db.session() as s, s.begin():
            row = self._user_row(s, user.username)
            if not row.mfa_secret or row.mfa_enabled:
                raise StateError("먼저 2단계 인증 등록을 시작하세요")
            step = verify_totp(unseal(row.mfa_secret, self._mfa_master()), code)
            if step is None:
                raise ValueError("코드가 맞지 않습니다. 인증 앱의 현재 코드를 넣으세요")
            row.mfa_enabled, row.mfa_last_step = True, step
            row.recovery_codes = [hash_recovery(c) for c in codes]
        self.audit.append(user.actor, "mfa.enable", None, {})
        return codes

    def mfa_reset(self, by: User, username: str) -> None:
        """관리자가 2단계 인증을 초기화한다 (기기 분실 등). 세션도 끊는다."""
        require(by, Role.ADMIN)
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            row.mfa_enabled, row.mfa_secret, row.recovery_codes = False, None, []
        self.audit.append(by.actor, "mfa.reset", None, {"user": username})
        self.revoke_sessions(by, username, "2단계 인증 초기화")

    def change_password(self, user: User, current: str, new: str) -> None:
        with self.db.session() as s:
            row = self._user_row(s, user.username)
            if not verify_password(current, row.password_hash):
                raise ValueError("현재 비밀번호가 맞지 않습니다")
        self._set_password(user.username, new, by=user, must_change=False)

    def reset_password(self, by: User, username: str, temporary: str) -> None:
        """관리자가 임시 비밀번호로 초기화한다. 첫 로그인 때 바꾸게 하고 세션을 끊는다.

        로그인 실패 잠금도 푼다. 2단계 인증의 실패 기록은 건드리지 않는다.
        """
        require(by, Role.ADMIN)
        self._set_password(
            username, temporary, by=by, must_change=self.settings.force_password_change
        )
        self._clear_failures(self._failure_key("login", username))
        self.revoke_sessions(by, username, "비밀번호 초기화")

    def _set_password(self, username: str, new: str, *, by: User, must_change: bool) -> None:
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            history = [*(row.password_history or []), row.password_hash]
            problems = password_problems(new, username, history)
            if problems:
                raise ValueError("비밀번호 규칙: " + "; ".join(problems))
            row.password_hash = hash_password(new)
            row.password_history = history[-HISTORY:]
            row.password_changed_at = now()
            row.must_change_password = must_change
        self.audit.append(
            by.actor,
            "password.change",
            None,
            {"user": username, "by_admin": by.username != username},
        )

    def sso_login(
        self, claims: dict[str, Any], username_claim: str, *, auto_link: bool = False
    ) -> User:
        """검증된 OIDC 클레임으로 계정을 찾는다. 계정은 관리자가 미리 만들어 둬야 한다.

        계정은 IdP 식별자(iss|sub)로만 찾는다. 관리자가 미리 연결하거나(`link_sso`),
        auto_link를 켠 경우에만 첫 로그인 때 username_claim으로 연결한다. 이 값은 IdP에서
        바뀔 수 있어, 검토·승인·감사·관리자 역할 계정은 자동 연결하지 않는다.
        """
        subject = f"{claims['iss']}|{claims['sub']}"
        with self.db.session() as s, s.begin():
            row = s.scalars(select(UserRow).where(UserRow.sso_subject == subject)).first()
            if row is None:
                username = str(claims.get(username_claim) or "")
                cand = (
                    s.scalars(select(UserRow).where(UserRow.username == username)).first()
                    if auto_link and username
                    else None
                )
                privileged = {r.value for r in PRIVILEGED_ROLES}
                if cand is None or cand.sso_subject is not None or privileged & set(cand.roles):
                    self.audit.append(
                        f"sso:{subject}",
                        "auth.sso_unknown",
                        None,
                        {"username_len": len(username)},
                    )
                    raise AuthorizationError(
                        "워크벤치 계정에 연결되지 않은 통합 로그인입니다. 관리자에게 이 식별자로 "
                        f"계정 연결을 요청하세요: {subject}"
                    )
                cand.sso_subject = subject
                row = cand
                self.audit.append(
                    f"user:{row.username}", "auth.sso_link", None, {"issuer": claims["iss"]}
                )
            if not row.active:
                raise AuthorizationError("비활성 계정입니다")
            username = row.username
        self.audit.append(f"user:{username}", "auth.sso", None, {"issuer": claims["iss"]})
        return self.get_user(username)

    def link_sso(self, by: User, username: str, subject: str | None) -> None:
        """관리자가 계정에 IdP 식별자(iss|sub)를 연결하거나 푼다. 연결된 계정은 로컬 비밀번호
        로그인이 막힌다."""
        require(by, Role.ADMIN)
        if subject is not None:
            subject = subject.strip()
            if "|" not in subject or len(subject) > 255:
                raise ValueError("식별자는 '발급자|sub' 형식이어야 합니다")
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            if subject is not None:
                other = s.scalars(select(UserRow).where(UserRow.sso_subject == subject)).first()
                if other is not None and other.username != username:
                    raise ValueError("이미 다른 계정에 연결된 식별자입니다")
            row.sso_subject = subject or None
        self.audit.append(
            by.actor, "user.sso_link" if subject else "user.sso_unlink", None, {"user": username}
        )
        if subject:
            self.revoke_sessions(by, username, "통합 로그인 연결")

    def account_actions(self, user: User) -> list[str]:
        """로그인 후 먼저 해야 할 일: change_password, enroll_mfa."""
        actions = []
        with self.db.session() as s:
            row = self._user_row(s, user.username)
            expired = False
            if self.settings.password_max_days and row.password_changed_at is not None:
                age = now() - _utc(row.password_changed_at)
                expired = age > timedelta(days=self.settings.password_max_days)
            if (row.must_change_password or expired) and not row.sso_subject:
                actions.append("change_password")
            required = set(self.settings.mfa_required_roles) & set(row.roles)
            if required and not row.mfa_enabled and not row.sso_subject:
                actions.append("enroll_mfa")
        return actions

    def rotate_master_key(self, by: User, new_key_b64: str) -> dict[str, int]:
        """마스터 키 교체: 프로젝트 데이터 키를 다시 감싸고 2단계 인증 비밀값을 다시 봉인한다.

        원문 파일은 다시 암호화하지 않는다 (데이터 키가 그대로이므로). 끝나면 TVE_BLOB_KEY를 새
        값으로 바꾸고 재시작해야 한다.
        """
        require(by, Role.ADMIN)
        new = Settings(blob_key=new_key_b64).master_key()
        if new is None:
            raise ValueError("새 마스터 키가 필요합니다")
        old_master = self._mfa_master()
        staged = self.blobs.rewrap(new)
        with self.db.session() as s, s.begin():
            rows = list(s.scalars(select(UserRow).where(UserRow.mfa_secret.is_not(None))))
            for row in rows:
                assert row.mfa_secret is not None
                row.mfa_secret = seal(unseal(row.mfa_secret, old_master), new)
            self.blobs.commit_rewrap(staged, new)
        self.settings = self.settings.model_copy(update={"blob_key": new_key_b64})
        result = {"projects": len(staged), "mfa_secrets": len(rows)}
        self.audit.append(by.actor, "key.rotate", None, result)
        return result

    def list_users(self, by: User) -> list[dict[str, Any]]:
        require(by, Role.ADMIN)
        with self.db.session() as s:
            return [
                {
                    "username": r.username,
                    "display_name": r.display_name,
                    "roles": [Role(x).label for x in r.roles],
                    "role_values": list(r.roles),
                    "active": r.active,
                    "mfa": r.mfa_enabled,
                    "sso": bool(r.sso_subject),
                    "must_change": r.must_change_password,
                }
                for r in s.scalars(select(UserRow).order_by(UserRow.username))
            ]

    def users_with_role(self, role: Role) -> list[tuple[str, str]]:
        """활성 사용자 중 이 역할이 있는 사람 (아이디, 이름). 결재선 지정 화면에 쓴다."""
        with self.db.session() as s:
            return [
                (r.username, r.display_name)
                for r in s.scalars(select(UserRow).order_by(UserRow.username))
                if r.active and role.value in (r.roles or [])
            ]

    def set_user_roles(self, by: User, username: str, roles: list[Role]) -> None:
        """역할을 바꾼다. 마지막 활성 관리자의 관리자 역할은 뺄 수 없다."""
        require(by, Role.ADMIN)
        if not roles:
            raise ValueError("역할을 하나 이상 고르세요")
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            before = list(row.roles)
            new = [r.value for r in roles]
            if Role.ADMIN.value in before and Role.ADMIN.value not in new:
                self._keep_an_admin(s, username)
            row.roles = new
        self.revoke_sessions(by, username, "역할 변경")
        self.audit.append(
            by.actor, "user.roles", None, {"user": username, "before": before, "after": new}
        )

    def set_user_active(self, by: User, username: str, active: bool) -> None:
        """계정을 비활성화(퇴사·휴직)하거나 되살린다. 기록은 지우지 않는다."""
        require(by, Role.ADMIN)
        if not active and username == by.username:
            raise ValueError("자기 계정은 비활성화할 수 없습니다")
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            if not active and Role.ADMIN.value in row.roles:
                self._keep_an_admin(s, username)
            row.active = active
        if not active:
            self.revoke_sessions(by, username, "계정 비활성화")
        self.audit.append(by.actor, "user.active", None, {"user": username, "active": active})

    @staticmethod
    def _keep_an_admin(s: Any, losing: str) -> None:
        others = [
            r
            for r in s.scalars(select(UserRow).where(UserRow.active.is_(True)))
            if r.username != losing and Role.ADMIN.value in r.roles
        ]
        if not others:
            raise ValueError("활성 관리자가 한 명은 있어야 합니다")

    def account(self, user: User) -> dict[str, Any]:
        with self.db.session() as s:
            row = self._user_row(s, user.username)
            return {
                "mfa_enabled": row.mfa_enabled,
                "mfa_pending": bool(row.mfa_secret) and not row.mfa_enabled,
                "recovery_left": len(row.recovery_codes or []),
                "password_changed_at": _utc(row.password_changed_at)
                if row.password_changed_at
                else None,
                "sso": bool(row.sso_subject),
            }

    def create_session(self, username: str, client: str | None = None) -> str:
        """로그인 세션을 만든다. 돌려주는 토큰은 쿠키에만 두고 DB에는 해시만 저장한다."""
        token = secrets.token_urlsafe(32)
        with self.db.session() as s, s.begin():
            s.add(
                SessionRow(
                    id=_token_hash(token),
                    username=username,
                    expires_at=now() + timedelta(hours=self.settings.session_max_hours),
                    client=(client or "")[:256] or None,
                )
            )
        return token

    def resolve_session(self, token: str | None) -> User | None:
        """세션 토큰 → 사용자. 만료·유휴 초과·강제 종료·비활성 계정이면 None."""
        if not token:
            return None
        current = now()
        with self.db.session() as s, s.begin():
            row = s.get(SessionRow, _token_hash(token))
            if row is None or row.revoked_at is not None:
                return None
            idle = timedelta(minutes=self.settings.session_idle_minutes)
            if _utc(row.expires_at) < current or _utc(row.last_seen_at) + idle < current:
                row.revoked_at = current
                return None
            user = s.scalars(select(UserRow).where(UserRow.username == row.username)).first()
            if user is None or not user.active:
                row.revoked_at = current
                return None
            row.last_seen_at = current
            username = row.username
        return self.get_user(username)

    def end_session(self, token: str | None) -> None:
        if not token:
            return
        with self.db.session() as s, s.begin():
            row = s.get(SessionRow, _token_hash(token))
            if row is None or row.revoked_at is not None:
                return
            row.revoked_at = now()
            username = row.username
        self.audit.append(f"user:{username}", "auth.logout", None, {})

    def revoke_sessions(self, by: User | None, username: str, reason: str) -> int:
        """사용자의 모든 세션을 끊는다 (관리자 또는 본인, 비밀번호 변경 시 자동)."""
        if by is not None and by.username != username:
            require(by, Role.ADMIN)
        with self.db.session() as s, s.begin():
            rows = s.scalars(
                select(SessionRow).where(
                    SessionRow.username == username, SessionRow.revoked_at.is_(None)
                )
            ).all()
            for row in rows:
                row.revoked_at = now()
        actor = by.actor if by else "system"
        self.audit.append(
            actor, "session.revoke", None, {"user": username, "count": len(rows), "reason": reason}
        )
        return len(rows)

    def active_sessions(self, user: User) -> list[dict[str, Any]]:
        require(user, Role.ADMIN)
        current = now()
        idle = timedelta(minutes=self.settings.session_idle_minutes)
        with self.db.session() as s:
            rows = s.scalars(
                select(SessionRow)
                .where(SessionRow.revoked_at.is_(None))
                .order_by(SessionRow.last_seen_at.desc())
            ).all()
            return [
                {
                    "username": r.username,
                    "created_at": _utc(r.created_at),
                    "last_seen_at": _utc(r.last_seen_at),
                    "client": r.client,
                }
                for r in rows
                if _utc(r.expires_at) >= current and _utc(r.last_seen_at) + idle >= current
            ]

    def _set_qualification(self, user: User, text: str, username: str | None = None) -> None:
        """평가자 자격·경력 (보고서 '평가자의 적격성'). 본인이나 관리자가 적는다."""
        target = username or user.username
        if target != user.username:
            require(user, Role.ADMIN)
        text = strip_control(text).strip()
        if len(text) > 1000:
            raise ValueError("자격·경력은 1000자 이하로 적으세요")
        with self.db.session() as s, s.begin():
            row = self._user_row(s, target)
            row.qualification = text or None
        self.audit.append(user.actor, "user.qualification", None, {"username": target})

    def qualification(self, username: str) -> str:
        with self.db.session() as s:
            row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            return (row.qualification or "") if row is not None else ""
