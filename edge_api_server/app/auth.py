from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
import hashlib
import hmac
import json
import re
import secrets
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool

from .browser_support import BROWSER_POLICY_TEXT, with_browser_support_notice
from .config import Settings
from .database import Database
from .errors import ApiException, error_response
from .lims_sso import LimsSsoClient
from .posco_sso import (
    PoscoSsoClient,
    PoscoSsoConfigurationError,
    PoscoSsoProtocolError,
    PoscoSsoUnavailableError,
)
from .preview_report import PreviewReportSendRequest
from . import sso_policy


SESSION_COOKIE = "rist_session"
AUTH_FORM_COOKIE = "rist_auth_form"
AUTH_FORM_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
AUTH_FORM_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}
PROJECT_CODES = ("FTIR", "RAMAN", "XRD", "TEM")
ROLE_CODES = ("ADMIN", "REPORT_SENDER")
USER_STATUSES = ("PENDING", "ACTIVE", "SUSPENDED")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
LOGIN_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


@dataclass(frozen=True)
class AuthContext:
    user_id: str
    login_id: str
    email: str | None
    display_name: str
    status: str
    session_id: str
    session_expires_at: datetime
    sso_authenticated_at: datetime | None  # Latest completed SSO proof for this account/provider.
    projects: frozenset[str]
    roles: frozenset[str]
    sso_identity: dict[str, Any] | None
    sso_valid_minutes: int | None = None
    sso_reset_generation: int = 0

    @property
    def is_admin(self) -> bool:
        return "ADMIN" in self.roles


class SignupRequest(BaseModel):
    login_id: str = Field(alias="loginId", min_length=3, max_length=64)
    email: str | None = Field(default=None, max_length=255)
    password: str = Field(min_length=10, max_length=200)
    display_name: str = Field(alias="displayName", min_length=1, max_length=100)

    @field_validator("login_id")
    @classmethod
    def validate_login_id(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not LOGIN_ID_RE.fullmatch(normalized):
            raise ValueError("로그인 ID는 영문, 숫자, 점, 밑줄, 하이픈만 사용할 수 있습니다.")
        return normalized

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().lower()
        if not EMAIL_RE.fullmatch(normalized):
            raise ValueError("올바른 이메일 형식이 아닙니다.")
        return normalized

    @field_validator("display_name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("이름을 입력하세요.")
        return normalized


class LoginRequest(BaseModel):
    login_id: str = Field(alias="loginId", min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=200)
    return_to: str = Field(default="/", alias="returnTo", max_length=512)

    @field_validator("login_id")
    @classmethod
    def normalize_login_id(cls, value: str) -> str:
        return value.strip().lower()


class ProfileUpdateRequest(BaseModel):
    display_name: str = Field(alias="displayName", min_length=1, max_length=100)
    email: str | None = Field(default=None, max_length=255)

    @field_validator("display_name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        return value.strip()

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().lower()
        if not EMAIL_RE.fullmatch(normalized):
            raise ValueError("올바른 이메일 형식이 아닙니다.")
        return normalized


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(alias="currentPassword", min_length=1, max_length=200)
    new_password: str = Field(alias="newPassword", min_length=10, max_length=200)


class PoscoSsoVerifyRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)
    return_to: str = Field(default="/account", alias="returnTo", max_length=512)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        normalized = value.strip()
        if not LOGIN_ID_RE.fullmatch(normalized):
            raise ValueError("SSO ID는 영문, 숫자, 점, 밑줄, 하이픈만 사용할 수 있습니다.")
        return normalized


class SsoPolicyUpdate(BaseModel):
    valid_minutes: int = Field(alias="validMinutes", strict=True, ge=1, le=sso_policy.MAX_SSO_VALID_MINUTES)


class AdminUserUpdate(BaseModel):
    status: str
    projects: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in USER_STATUSES:
            raise ValueError("지원하지 않는 회원 상태입니다.")
        return normalized

    @field_validator("projects")
    @classmethod
    def validate_projects(cls, value: list[str]) -> list[str]:
        normalized = sorted({item.strip().upper() for item in value})
        if any(item not in PROJECT_CODES for item in normalized):
            raise ValueError("지원하지 않는 프로젝트 권한입니다.")
        return normalized

    @field_validator("roles")
    @classmethod
    def validate_roles(cls, value: list[str]) -> list[str]:
        normalized = sorted({item.strip().upper() for item in value})
        if any(item not in ROLE_CODES for item in normalized):
            raise ValueError("지원하지 않는 역할입니다.")
        return normalized


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _token_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32
    )
    return f"scrypt$16384$8$1${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = encoded.split("$", 5)
        if algorithm != "scrypt":
            return False
        salt_bytes = base64.urlsafe_b64decode(salt + "=" * (-len(salt) % 4))
        expected_bytes = base64.urlsafe_b64decode(
            expected + "=" * (-len(expected) % 4)
        )
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt_bytes,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected_bytes),
        )
        return hmac.compare_digest(actual, expected_bytes)
    except (TypeError, ValueError):
        return False


def safe_return_to(value: str | None, default: str = "/") -> str:
    candidate = str(value or "").strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return default
    if "\\" in candidate or any(ord(char) < 32 or ord(char) == 127 for char in candidate):
        return default
    return candidate[:512]


def project_for_path(path: str) -> str | None:
    lowered = path.lower()
    for prefix, project in (
        ("/api/v1/ftir", "FTIR"),
        ("/ftir", "FTIR"),
        ("/api/v1/raman", "RAMAN"),
        ("/raman", "RAMAN"),
        ("/api/v1/xrd", "XRD"),
        ("/xrd", "XRD"),
        ("/api/v1/tem", "TEM"),
        ("/tem", "TEM"),
    ):
        if lowered == prefix or lowered.startswith(prefix + "/"):
            return project
    return None


def is_bootstrap_admin(
    login_id: str,
    *,
    first_user: bool,
    configured_ids: tuple[str, ...],
) -> bool:
    normalized_id = login_id.strip().lower()
    configured = {item.strip().lower() for item in configured_ids if item.strip()}
    return normalized_id in configured or (first_user and not configured)


def _request_ip(request: Request) -> str | None:
    forwarded = request.headers.get("X-Forwarded-For", "").split(",", 1)[0].strip()
    return forwarded or (request.client.host if request.client else None)


def _sso_mode(settings: Settings) -> str:
    return str(settings.sso_mode or "").strip().lower()


def _edge_public_https(settings: Settings) -> bool:
    try:
        return httpx.URL(settings.edge_public_base_url).scheme == "https"
    except (TypeError, ValueError):
        return False


def _request_is_https(request: Request) -> bool:
    return request.url.scheme.lower() == "https"


def _posco_sso_account_url(return_to: str) -> str:
    return (
        "/account?"
        + urlencode({"ssoReturnTo": safe_return_to(return_to, "/account")})
        + "#sso-auth"
    )


class AuthService:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        posco_sso_client: PoscoSsoClient | None = None,
        lims_sso_client: LimsSsoClient | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.posco_sso_client = posco_sso_client or PoscoSsoClient(
            validation_url=settings.sso_validation_url,
            sid=settings.sso_sid,
            ca_bundle=settings.sso_ca_bundle,
            connect_timeout_seconds=settings.sso_connect_timeout_seconds,
            read_timeout_seconds=settings.sso_read_timeout_seconds,
        )
        self.lims_sso_client = lims_sso_client or LimsSsoClient(
            validation_url=settings.sso_lims_url,
            internal_key=settings.sso_lims_internal_key,
            ca_bundle=settings.sso_lims_ca_bundle,
            allow_loopback_http=settings.sso_lims_allow_loopback_http,
            connect_timeout_seconds=settings.sso_connect_timeout_seconds,
            read_timeout_seconds=settings.sso_read_timeout_seconds,
        )

    def _audit(
        self,
        event_type: str,
        success: bool,
        *,
        user_id: str | None = None,
        request: Request | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO auth_audit_events (
                    user_id, event_type, success, details_json, remote_ip
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    event_type,
                    success,
                    json.dumps(details or {}, ensure_ascii=False),
                    _request_ip(request) if request else None,
                ),
            )

    def signup(self, payload: SignupRequest, request: Request) -> dict[str, Any]:
        user_id = str(uuid4())
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT user_id FROM app_users WHERE login_id = ?", (payload.login_id,)
            ).fetchone()
            if existing:
                raise ApiException(409, "LOGIN_ID_ALREADY_REGISTERED", "이미 사용 중인 로그인 ID입니다.")
            if payload.email:
                existing_email = connection.execute(
                    "SELECT user_id FROM app_users WHERE email = ?", (payload.email,)
                ).fetchone()
                if existing_email:
                    raise ApiException(409, "EMAIL_ALREADY_REGISTERED", "이미 등록된 이메일입니다.")
            count = connection.execute(
                "SELECT COUNT(*) AS count FROM app_users"
            ).fetchone()
            first_user = int((count or {}).get("count") or 0) == 0
            bootstrap_admin = is_bootstrap_admin(
                payload.login_id,
                first_user=first_user,
                configured_ids=self.settings.auth_bootstrap_admin_ids,
            )
            status = "ACTIVE" if bootstrap_admin else "PENDING"
            connection.execute(
                """
                INSERT INTO app_users (
                    user_id, login_id, email, password_hash, display_name, status
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    payload.login_id,
                    payload.email,
                    hash_password(payload.password),
                    payload.display_name,
                    status,
                ),
            )
            if bootstrap_admin:
                for role in ROLE_CODES:
                    connection.execute(
                        "INSERT INTO user_roles (user_id, role_code) VALUES (?, ?)",
                        (user_id, role),
                    )
                for project in PROJECT_CODES:
                    connection.execute(
                        """
                        INSERT INTO user_project_permissions (user_id, project_code)
                        VALUES (?, ?)
                        """,
                        (user_id, project),
                    )
        self._audit(
            "SIGNUP",
            True,
            user_id=user_id,
            request=request,
            details={
                "loginId": payload.login_id,
                "status": status,
                "bootstrapAdmin": bootstrap_admin,
            },
        )
        return {"userId": user_id, "status": status}

    def login(
        self, payload: LoginRequest, request: Request
    ) -> tuple[AuthContext, str]:
        with self.database.transaction() as connection:
            user = connection.execute(
                "SELECT * FROM app_users WHERE login_id = ?", (payload.login_id,)
            ).fetchone()

        if not user or not verify_password(payload.password, user["password_hash"]):
            self._audit(
                "LOGIN",
                False,
                request=request,
                details={"loginId": payload.login_id},
            )
            raise ApiException(401, "LOGIN_FAILED", "로그인 ID 또는 비밀번호를 확인하세요.")
        if user["status"] != "ACTIVE":
            self._audit(
                "LOGIN",
                False,
                user_id=user["user_id"],
                request=request,
                details={"status": user["status"]},
            )
            raise ApiException(
                403,
                "ACCOUNT_NOT_ACTIVE",
                "관리자 승인 대기 중이거나 사용이 중지된 계정입니다.",
                details={"status": user["status"]},
            )

        with self.database.transaction() as connection:
            raw_token = secrets.token_urlsafe(48)
            session_id = str(uuid4())
            expires_at = _utc_now() + timedelta(hours=self.settings.auth_session_hours)
            connection.execute(
                """
                INSERT INTO auth_sessions (
                    session_id, user_id, token_hash, expires_at,
                    user_agent, remote_ip
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    user["user_id"],
                    _token_hash(raw_token),
                    expires_at,
                    request.headers.get("User-Agent", "")[:512],
                    _request_ip(request),
                ),
            )
            connection.execute(
                "UPDATE app_users SET last_login_at = ? WHERE user_id = ?",
                (_utc_now(), user["user_id"]),
            )
        context = self.context_from_token(raw_token)
        if context is None:
            raise ApiException(500, "SESSION_CREATE_FAILED", "로그인 세션 생성에 실패했습니다.")
        self._audit("LOGIN", True, user_id=context.user_id, request=request)
        return context, raw_token

    def context_from_token(self, raw_token: str | None) -> AuthContext | None:
        if not raw_token:
            return None
        now = _utc_now()
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT u.user_id, u.login_id, u.email, u.display_name, u.status,
                       s.session_id, s.expires_at, s.sso_authenticated_at
                  FROM auth_sessions s
                  JOIN app_users u ON u.user_id = s.user_id
                 WHERE s.token_hash = ?
                   AND s.revoked_at IS NULL
                   AND s.expires_at > ?
                """,
                (_token_hash(raw_token), now),
            ).fetchone()
            if not row:
                return None
            projects = connection.execute(
                "SELECT project_code FROM user_project_permissions WHERE user_id = ?",
                (row["user_id"],),
            ).fetchall()
            roles = connection.execute(
                "SELECT role_code FROM user_roles WHERE user_id = ?",
                (row["user_id"],),
            ).fetchall()
            identity = connection.execute(
                """
                SELECT provider, subject, employee_id, email, display_name,
                       active, last_authenticated_at
                  FROM sso_identities
                 WHERE user_id = ? AND provider = ? AND active = TRUE
                 ORDER BY updated_at DESC LIMIT 1
                """,
                (row["user_id"], self.settings.sso_provider_name),
            ).fetchone()
            validity = sso_policy.valid_minutes(connection, self.settings.auth_recent_sso_minutes)
            generation = sso_policy.reset_generation(connection, row["user_id"])
            # Only post-upgrade, freshly verified grants can be reused. Legacy session
            # and identity timestamps never bootstrap an account-wide grant.
            authenticated_at = sso_policy.authenticated_at(
                connection, row["user_id"], identity, generation,
            )
            connection.execute(
                "UPDATE auth_sessions SET last_seen_at = ? WHERE session_id = ?",
                (now, row["session_id"]),
            )
        return AuthContext(
            user_id=row["user_id"],
            login_id=row["login_id"],
            email=row["email"],
            display_name=row["display_name"],
            status=row["status"],
            session_id=row["session_id"],
            session_expires_at=row["expires_at"],
            sso_authenticated_at=authenticated_at,
            projects=frozenset(item["project_code"] for item in projects),
            roles=frozenset(item["role_code"] for item in roles),
            sso_identity=identity,
            sso_valid_minutes=validity,
            sso_reset_generation=generation,
        )

    def get_sso_policy(self) -> dict[str, int]:
        with self.database.transaction() as connection:
            minutes = sso_policy.valid_minutes(connection, self.settings.auth_recent_sso_minutes)
        return {"validMinutes": minutes, "minMinutes": 1, "maxMinutes": sso_policy.MAX_SSO_VALID_MINUTES}

    def update_sso_policy(self, payload: SsoPolicyUpdate, actor: AuthContext, request: Request) -> dict:
        if not actor.is_admin:
            raise ApiException(403, "ADMIN_REQUIRED", "관리자 권한이 필요합니다.")
        with self.database.transaction() as connection:
            old = sso_policy.change_validity(connection, payload.valid_minutes,
                                            self.settings.auth_recent_sso_minutes, actor.user_id)
        self._audit("SSO_POLICY_UPDATE", True, user_id=actor.user_id, request=request,
                    details={"oldMinutes": old, "validMinutes": payload.valid_minutes})
        return self.get_sso_policy()

    def reset_sso(self, target_user_id: str, actor: AuthContext, request: Request) -> dict:
        if target_user_id != actor.user_id and not actor.is_admin:
            raise ApiException(403, "ADMIN_REQUIRED", "다른 회원의 SSO 초기화에는 관리자 권한이 필요합니다.")
        with self.database.transaction() as connection:
            sso_policy.reset_authentication(connection, target_user_id, actor.user_id)
        self._audit("SSO_RESET", True, user_id=target_user_id, request=request,
                    details={"actorUserId": actor.user_id, "allSessions": True})
        return {"reset": True, "userId": target_user_id, "allSessions": True}

    def revoke_session(self, context: AuthContext) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE auth_sessions SET revoked_at = ? WHERE session_id = ?",
                (_utc_now(), context.session_id),
            )

    def update_profile(
        self,
        context: AuthContext,
        payload: ProfileUpdateRequest,
        request: Request,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self.database.transaction() as connection:
            if payload.email:
                existing = connection.execute(
                    "SELECT user_id FROM app_users WHERE email = ? AND user_id <> ?",
                    (payload.email, context.user_id),
                ).fetchone()
                if existing:
                    raise ApiException(
                        409,
                        "EMAIL_ALREADY_REGISTERED",
                        "이미 등록된 이메일입니다.",
                    )
            connection.execute(
                """
                UPDATE app_users
                   SET display_name = ?, email = ?, updated_at = ?
                 WHERE user_id = ?
                """,
                (payload.display_name, payload.email, now, context.user_id),
            )
        self._audit(
            "PROFILE_UPDATE",
            True,
            user_id=context.user_id,
            request=request,
            details={"emailChanged": payload.email != context.email},
        )
        return {
            "updated": True,
            "displayName": payload.display_name,
            "email": payload.email,
        }

    def change_password(
        self,
        context: AuthContext,
        payload: PasswordChangeRequest,
        request: Request,
    ) -> dict[str, bool]:
        with self.database.transaction() as connection:
            user = connection.execute(
                "SELECT password_hash FROM app_users WHERE user_id = ?",
                (context.user_id,),
            ).fetchone()
        if not user or not verify_password(
            payload.current_password, user["password_hash"]
        ):
            self._audit(
                "PASSWORD_CHANGE",
                False,
                user_id=context.user_id,
                request=request,
                details={"reason": "current_password_invalid"},
            )
            raise ApiException(
                400,
                "CURRENT_PASSWORD_INVALID",
                "현재 비밀번호가 일치하지 않습니다.",
            )

        now = _utc_now()
        with self.database.transaction() as connection:
            sso_policy.reset_authentication(connection, context.user_id, context.user_id)
            connection.execute(
                "UPDATE app_users SET password_hash = ?, updated_at = ? WHERE user_id = ?",
                (hash_password(payload.new_password), now, context.user_id),
            )
            connection.execute(
                """
                UPDATE auth_sessions SET revoked_at = ?
                 WHERE user_id = ? AND revoked_at IS NULL
                """,
                (now, context.user_id),
            )
        self._audit(
            "PASSWORD_CHANGE",
            True,
            user_id=context.user_id,
            request=request,
        )
        return {"changed": True, "loginRequired": True}

    def list_users(self) -> list[dict[str, Any]]:
        with self.database.transaction() as connection:
            users = connection.execute(
                """
                SELECT user_id, login_id, email, display_name, status, last_login_at,
                       created_at, updated_at
                  FROM app_users ORDER BY created_at DESC
                """
            ).fetchall()
            for user in users:
                user["projects"] = [
                    row["project_code"]
                    for row in connection.execute(
                        """
                        SELECT project_code FROM user_project_permissions
                         WHERE user_id = ? ORDER BY project_code
                        """,
                        (user["user_id"],),
                    ).fetchall()
                ]
                user["roles"] = [
                    row["role_code"]
                    for row in connection.execute(
                        """
                        SELECT role_code FROM user_roles
                         WHERE user_id = ? ORDER BY role_code
                        """,
                        (user["user_id"],),
                    ).fetchall()
                ]
                identity = connection.execute(
                    """
                    SELECT provider, employee_id, email, display_name,
                           active, last_authenticated_at
                      FROM sso_identities WHERE user_id = ? LIMIT 1
                    """,
                    (user["user_id"],),
                ).fetchone()
                user["sso"] = identity
        return users

    def update_user(
        self,
        target_user_id: str,
        payload: AdminUserUpdate,
        admin: AuthContext,
        request: Request,
    ) -> dict[str, Any]:
        if target_user_id == admin.user_id and (
            payload.status != "ACTIVE" or "ADMIN" not in payload.roles
        ):
            raise ApiException(
                409,
                "ADMIN_SELF_LOCKOUT",
                "현재 로그인한 관리자 자신의 활성 상태와 관리자 역할은 해제할 수 없습니다.",
            )
        with self.database.transaction() as connection:
            target = connection.execute(
                "SELECT user_id FROM app_users WHERE user_id = ?", (target_user_id,)
            ).fetchone()
            if not target:
                raise ApiException(404, "USER_NOT_FOUND", "회원을 찾을 수 없습니다.")
            if payload.status != "ACTIVE":
                sso_policy.reset_authentication(connection, target_user_id, admin.user_id)
            connection.execute(
                "UPDATE app_users SET status = ? WHERE user_id = ?",
                (payload.status, target_user_id),
            )
            connection.execute(
                "DELETE FROM user_project_permissions WHERE user_id = ?",
                (target_user_id,),
            )
            for project in payload.projects:
                connection.execute(
                    """
                    INSERT INTO user_project_permissions (
                        user_id, project_code, granted_by
                    ) VALUES (?, ?, ?)
                    """,
                    (target_user_id, project, admin.user_id),
                )
            connection.execute(
                "DELETE FROM user_roles WHERE user_id = ?", (target_user_id,)
            )
            for role in payload.roles:
                connection.execute(
                    """
                    INSERT INTO user_roles (user_id, role_code, granted_by)
                    VALUES (?, ?, ?)
                    """,
                    (target_user_id, role, admin.user_id),
                )
            if payload.status != "ACTIVE":
                connection.execute(
                    """
                    UPDATE auth_sessions SET revoked_at = ?
                     WHERE user_id = ? AND revoked_at IS NULL
                    """,
                    (_utc_now(), target_user_id),
                )
        self._audit(
            "PERMISSION_CHANGE",
            True,
            user_id=target_user_id,
            request=request,
            details={
                "adminUserId": admin.user_id,
                "status": payload.status,
                "projects": payload.projects,
                "roles": payload.roles,
            },
        )
        return {"updated": True, "userId": target_user_id}

    def verify_posco_sso(
        self,
        context: AuthContext,
        payload: PoscoSsoVerifyRequest,
        request: Request,
    ) -> dict[str, Any]:
        mode = _sso_mode(self.settings)
        if mode not in {"posco", "lims"}:
            raise ApiException(
                409,
                "SSO_MODE_MISMATCH",
                "현재 서버는 SSO ID/PW 검증 방식으로 설정되어 있지 않습니다.",
            )
        client = self.lims_sso_client if mode == "lims" else self.posco_sso_client
        try:
            valid = client.validate(
                payload.username,
                payload.password,
            )
        except PoscoSsoConfigurationError as exc:
            self._audit(
                "SSO_VERIFY",
                False,
                user_id=context.user_id,
                request=request,
                details={"reason": "configuration"},
            )
            raise ApiException(
                503,
                "SSO_NOT_CONFIGURED",
                "SSO 중계 URL, 내부 인증 키 또는 인증서 설정을 확인해 주세요."
                if mode == "lims" else "POSCO SSO 서버 URL, SID 또는 인증서 설정을 확인해 주세요.",
            ) from exc
        except PoscoSsoUnavailableError as exc:
            self._audit(
                "SSO_VERIFY",
                False,
                user_id=context.user_id,
                request=request,
                details={"reason": "unavailable"},
            )
            raise ApiException(
                503,
                "SSO_UNAVAILABLE",
                "SSO 검증 서버에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.",
                retryable=True,
            ) from exc
        except PoscoSsoProtocolError as exc:
            self._audit(
                "SSO_VERIFY",
                False,
                user_id=context.user_id,
                request=request,
                details={"reason": "protocol"},
            )
            raise ApiException(
                502,
                "SSO_RESPONSE_INVALID",
                "SSO 검증 서버 응답이 올바르지 않습니다.",
                retryable=True,
            ) from exc

        if not valid:
            self._audit(
                "SSO_VERIFY",
                False,
                user_id=context.user_id,
                request=request,
                details={"reason": "rejected"},
            )
            raise ApiException(
                401,
                "SSO_VALIDATION_REJECTED",
                "SSO ID/PW가 올바르지 않거나 사용이 제한된 계정입니다."
                if mode == "lims" else "SSO ID/PW가 올바르지 않거나 현재 Edge 서버 IP가 허용되지 않았습니다.",
            )

        now = _utc_now()
        subject = payload.username.casefold()
        with self.database.transaction() as connection:
            sso_policy.lock_policy(connection, self.settings.auth_recent_sso_minutes)
            sso_policy.require_generation(connection, context.user_id, context.sso_reset_generation)
            sso_policy.require_active_session(connection, context.user_id, context.session_id)
            owned = connection.execute(
                """
                SELECT user_id FROM sso_identities
                 WHERE provider = ? AND subject = ?
                """,
                (self.settings.sso_provider_name, subject),
            ).fetchone()
            if owned and owned["user_id"] != context.user_id:
                raise ApiException(
                    409,
                    "SSO_ALREADY_LINKED",
                    "이 SSO 계정은 다른 회원과 연결되어 있습니다.",
                )
            connection.execute(
                "DELETE FROM sso_identities WHERE user_id = ? AND provider = ?",
                (context.user_id, self.settings.sso_provider_name),
            )
            connection.execute(
                """
                INSERT INTO sso_identities (
                    identity_id, user_id, provider, subject, employee_id,
                    email, display_name, active, last_authenticated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL, TRUE, ?)
                """,
                (
                    str(uuid4()),
                    context.user_id,
                    self.settings.sso_provider_name,
                    subject,
                    payload.username,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE auth_sessions SET sso_authenticated_at = ?
                 WHERE session_id = ? AND user_id = ? AND revoked_at IS NULL
                """,
                (now, context.session_id, context.user_id),
            )
            sso_policy.record_authentication(
                connection, context.user_id, self.settings.sso_provider_name,
                subject, context.sso_reset_generation, now,
            )
        self._audit(
            "SSO_VERIFY",
            True,
            user_id=context.user_id,
            request=request,
            details={"provider": self.settings.sso_provider_name},
        )
        return {
            "authenticated": True,
            "ssoLinked": True,
            "employeeId": payload.username,
            "returnTo": safe_return_to(payload.return_to, "/account"),
        }

    def start_sso(self, context: AuthContext, return_to: str) -> str:
        mode = _sso_mode(self.settings)
        if mode in {"posco", "lims"}:
            return _posco_sso_account_url(return_to)
        if mode != "oidc":
            raise ApiException(
                503,
                "SSO_MODE_INVALID",
                "지원하지 않는 SSO 연동 방식이 설정되어 있습니다.",
            )
        if not (
            self.settings.sso_issuer_url
            and self.settings.sso_client_id
            and self.settings.sso_client_secret
        ):
            raise ApiException(
                503,
                "SSO_NOT_CONFIGURED",
                "사내 SSO 연결 설정이 아직 완료되지 않았습니다.",
            )
        discovery_url = (
            self.settings.sso_issuer_url + "/.well-known/openid-configuration"
        )
        try:
            discovery = httpx.get(discovery_url, timeout=10.0).raise_for_status().json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ApiException(503, "SSO_DISCOVERY_FAILED", "SSO 설정 조회에 실패했습니다.") from exc
        authorization_endpoint = str(discovery.get("authorization_endpoint") or "")
        if not authorization_endpoint:
            raise ApiException(503, "SSO_DISCOVERY_INVALID", "SSO 인증 주소가 없습니다.")
        state = secrets.token_urlsafe(32)
        verifier = f"g{context.sso_reset_generation}." + secrets.token_urlsafe(64)
        challenge = _b64(hashlib.sha256(verifier.encode("ascii")).digest())
        with self.database.transaction() as connection:
            connection.execute(
                "DELETE FROM auth_oidc_states WHERE expires_at <= ?", (_utc_now(),)
            )
            connection.execute(
                """
                INSERT INTO auth_oidc_states (
                    state_hash, user_id, session_id, code_verifier,
                    return_to, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    _token_hash(state),
                    context.user_id,
                    context.session_id,
                    verifier,
                    safe_return_to(return_to, "/account"),
                    _utc_now() + timedelta(minutes=10),
                ),
            )
        params = {
            "response_type": "code",
            "client_id": self.settings.sso_client_id,
            "redirect_uri": self.settings.edge_public_base_url.rstrip("/")
            + "/auth/sso/callback",
            "scope": self.settings.sso_scopes,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return authorization_endpoint + "?" + urlencode(params)

    def finish_sso(self, state: str, code: str, request: Request) -> str:
        state_hash = _token_hash(state)
        with self.database.transaction() as connection:
            oidc_state = connection.execute(
                """
                SELECT * FROM auth_oidc_states
                 WHERE state_hash = ? AND expires_at > ?
                """,
                (state_hash, _utc_now()),
            ).fetchone()
            if not oidc_state:
                raise ApiException(400, "SSO_STATE_INVALID", "SSO 인증 요청이 만료되었거나 유효하지 않습니다.")
            connection.execute(
                "DELETE FROM auth_oidc_states WHERE state_hash = ?", (state_hash,)
            )
        try:
            discovery = httpx.get(
                self.settings.sso_issuer_url + "/.well-known/openid-configuration",
                timeout=10.0,
            ).raise_for_status().json()
            token = httpx.post(
                discovery["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.settings.edge_public_base_url.rstrip("/")
                    + "/auth/sso/callback",
                    "client_id": self.settings.sso_client_id,
                    "client_secret": self.settings.sso_client_secret,
                    "code_verifier": oidc_state["code_verifier"],
                },
                timeout=15.0,
            ).raise_for_status().json()
            userinfo = httpx.get(
                discovery["userinfo_endpoint"],
                headers={"Authorization": f"Bearer {token['access_token']}"},
                timeout=10.0,
            ).raise_for_status().json()
        except (KeyError, httpx.HTTPError, ValueError) as exc:
            self._audit(
                "SSO_LINK",
                False,
                user_id=oidc_state["user_id"],
                request=request,
            )
            raise ApiException(502, "SSO_AUTH_FAILED", "사내 SSO 인증에 실패했습니다.") from exc
        subject = str(userinfo.get("sub") or "").strip()
        if not subject:
            raise ApiException(502, "SSO_USERINFO_INVALID", "SSO 사용자 식별자를 확인할 수 없습니다.")
        employee_id = str(
            userinfo.get("employee_id")
            or userinfo.get("employeeId")
            or userinfo.get("preferred_username")
            or ""
        ).strip()[:100]
        now = _utc_now()
        with self.database.transaction() as connection:
            match = re.match(r"^g([0-9]+)\.", oidc_state["code_verifier"])
            generation = int(match[1]) if match else 0
            sso_policy.lock_policy(connection, self.settings.auth_recent_sso_minutes)
            sso_policy.require_generation(connection, oidc_state["user_id"], generation)
            sso_policy.require_active_session(connection, oidc_state["user_id"], oidc_state["session_id"])
            owned = connection.execute(
                """
                SELECT user_id FROM sso_identities
                 WHERE provider = ? AND subject = ?
                """,
                (self.settings.sso_provider_name, subject),
            ).fetchone()
            if owned and owned["user_id"] != oidc_state["user_id"]:
                raise ApiException(409, "SSO_ALREADY_LINKED", "이 SSO 계정은 다른 회원과 연결되어 있습니다.")
            connection.execute(
                "DELETE FROM sso_identities WHERE user_id = ? AND provider = ?",
                (oidc_state["user_id"], self.settings.sso_provider_name),
            )
            connection.execute(
                """
                INSERT INTO sso_identities (
                    identity_id, user_id, provider, subject, employee_id,
                    email, display_name, active, last_authenticated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, TRUE, ?)
                """,
                (
                    str(uuid4()),
                    oidc_state["user_id"],
                    self.settings.sso_provider_name,
                    subject,
                    employee_id or None,
                    str(userinfo.get("email") or "")[:255] or None,
                    str(userinfo.get("name") or userinfo.get("preferred_username") or "")[:100]
                    or None,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE auth_sessions SET sso_authenticated_at = ?
                 WHERE session_id = ? AND user_id = ? AND revoked_at IS NULL
                """,
                (now, oidc_state["session_id"], oidc_state["user_id"]),
            )
            sso_policy.record_authentication(
                connection, oidc_state["user_id"], self.settings.sso_provider_name,
                subject, generation, now,
            )
        self._audit(
            "SSO_LINK",
            True,
            user_id=oidc_state["user_id"],
            request=request,
            details={"provider": self.settings.sso_provider_name},
        )
        return safe_return_to(oidc_state["return_to"], "/account")


def _context_payload(context: AuthContext, settings: Settings) -> dict[str, Any]:
    minutes = context.sso_valid_minutes if context.sso_valid_minutes is not None else settings.auth_recent_sso_minutes
    now = _utc_now()
    expires_at = context.sso_authenticated_at + timedelta(minutes=minutes) if context.sso_authenticated_at else None
    recent_sso = bool(context.status == "ACTIVE" and context.sso_identity and expires_at
                      and context.sso_authenticated_at <= now < expires_at
                      and now < context.session_expires_at)
    return {
        "userId": context.user_id,
        "loginId": context.login_id,
        "email": context.email,
        "displayName": context.display_name,
        "status": context.status,
        "projects": sorted(context.projects),
        "roles": sorted(context.roles),
        "ssoLinked": bool(context.sso_identity),
        "ssoRecentlyAuthenticated": recent_sso,
        "ssoProvider": settings.sso_provider_name,
        "ssoValidMinutes": minutes,
        "ssoAuthenticatedAt": context.sso_authenticated_at.isoformat() + "Z" if context.sso_authenticated_at else None,
        "ssoExpiresAt": expires_at.isoformat() + "Z" if expires_at else None,
    }


def _is_api(path: str) -> bool:
    return path.startswith("/api/")


def _xrd_browser_document(request: Request) -> bool:
    """Legacy PPT links open private HTML/files in a browser, not an API client.

    Keep JSON 401s for fetch/XHR and all writes. Only these read-only document
    destinations may enter the normal login/return flow; authorization still
    runs before the requested document or original source is served.
    """
    if request.method not in {"GET", "HEAD"} or request.headers.get("x-requested-with"):
        return False
    base = "/api/v1/xrd/workbench"
    path = request.url.path
    if path not in {base, base + "/", base + "/index.html", base + "/report.html", base + "/analysis.html"} and not re.fullmatch(
        re.escape(base) + r"/api/files/[^/]+/[^/]+", path
    ):
        return False
    mode = request.headers.get("sec-fetch-mode")
    if mode:
        return mode == "navigate" and request.headers.get("sec-fetch-dest", "document") in {"document", "iframe", "frame"}
    # Fetch Metadata is absent on old browsers and non-secure intranet HTTP.
    for accepted in request.headers.get("accept", "").lower().split(","):
        parts = [part.strip() for part in accepted.split(";")]
        if parts[0] not in {"text/html", "application/xhtml+xml"}:
            continue
        try:
            quality = next((float(part[2:]) for part in parts[1:] if part.startswith("q=")), 1)
        except ValueError:
            continue
        if quality > 0:
            return True
    return False


def _admin_path(path: str) -> bool:
    return path in {"/operations", "/errors", "/report-management", "/admin/users"} or path.startswith(
        ("/api/v1/usage-events", "/api/v1/report-management")
    ) or (path.startswith("/api/v1/errors") and not path.endswith("/comments"))


def _public_path(request: Request) -> bool:
    path = request.url.path
    if path.startswith("/assets/browser-compat/"):
        return True  # Static, content-addressed compatibility assets, no user data.
    if path in {"/login", "/signup", "/health", "/health/llm", "/openapi.json", "/docs", "/redoc"}:
        return True
    if path.startswith(("/auth/sso/callback", "/api/v1/auth/signup", "/api/v1/auth/login")):
        return True
    if path.startswith("/error-feedback/"):
        return True
    if path.startswith("/api/v1/errors/") and path.endswith("/comments") and request.method == "POST":
        return True
    # 실험 PC/C# 인터페이스는 브라우저 회원 인증과 분리한다.
    if path == "/api/v1/jobs" or path == "/api/v1/requests" or path.startswith("/api/v1/jobs/"):
        return True
    # 동일 Edge 호스트의 Spring Boot가 호출하는 기계 간 재생성 신호 API.
    if (
        path.startswith("/api/v1/reports/")
        and path.endswith("/regenerate")
        and request.method == "POST"
    ):
        return True
    return False


def require_context(request: Request) -> AuthContext:
    context = getattr(request.state, "auth_context", None)
    if not isinstance(context, AuthContext):
        raise ApiException(401, "AUTHENTICATION_REQUIRED", "로그인이 필요합니다.")
    return context


def authenticated_transfer_payload(
    request: Request,
    payload: PreviewReportSendRequest,
    project_code: str,
    *,
    return_to: str | None = None,
) -> PreviewReportSendRequest:
    settings = getattr(request.app.state, "settings", None)
    if not settings or not getattr(settings, "auth_enabled", False):
        return payload
    context = require_context(request)
    # A reset or policy update must also affect a request that was already open.
    service = getattr(request.app.state, "auth_service", None)
    if service is not None:
        context = service.context_from_token(request.cookies.get(SESSION_COOKIE))
        if context is None or context.status != "ACTIVE":
            raise ApiException(401, "AUTHENTICATION_REQUIRED", "로그인이 필요합니다.")
    project = project_code.strip().upper().replace("-", "")
    reauth_return_to = safe_return_to(return_to or f"/{project.lower()}")
    if not context.is_admin and project not in context.projects:
        raise ApiException(403, "PROJECT_ACCESS_DENIED", "이 프로젝트의 보고서 전송 권한이 없습니다.")
    if "REPORT_SENDER" not in context.roles:
        raise ApiException(403, "REPORT_SEND_PERMISSION_REQUIRED", "관리자에게 보고서 전송 권한을 요청하세요.")
    if not context.sso_identity:
        raise ApiException(
            403,
            "SSO_LINK_REQUIRED",
            "보고서 전송 전에 사내 SSO 계정을 연결해야 합니다.",
            details={"reauthUrl": "/auth/sso/start?" + urlencode({"returnTo": reauth_return_to})},
        )
    if not _context_payload(context, settings)["ssoRecentlyAuthenticated"]:
        raise ApiException(
            401,
            "SSO_REAUTH_REQUIRED",
            "보고서 전송을 위해 사내 SSO 인증을 다시 진행하세요.",
            details={"reauthUrl": "/auth/sso/start?" + urlencode({"returnTo": reauth_return_to})},
        )
    identity = context.sso_identity
    operator_id = str(
        identity.get("employee_id") or identity.get("subject") or context.login_id
    )[:100]
    return payload.model_copy(update={"operator_id": operator_id})


def _page(title: str, body: str, *, wide: bool = False, auth_form: bool = False) -> str:
    main_class = ' class="wide"' if wide else ""
    # IE8 cannot style HTML5 main/section without a script-based HTML5 shim.
    opening = '<div class="auth-shell">' if auth_form else f'<main{main_class}>'
    closing = '</div>' if auth_form else '</main>'
    html = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta http-equiv="X-UA-Compatible" content="IE=edge"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title><style>
*{{box-sizing:border-box}} body{{margin:0;background:#f5f7fa;color:#172b4d;font:15px/1.5 system-ui,-apple-system,sans-serif;letter-spacing:0}}
main{{max-width:1080px;margin:0 auto;padding:40px 20px}} main.wide{{max-width:none;margin:0;padding:0}} .panel{{background:#fff;border:1px solid #d7dee8;border-radius:8px;padding:24px}}
h1{{font-size:28px;margin:0 0 8px}} h2{{font-size:18px;margin:22px 0 10px}} p{{color:#526277}}
label{{display:block;font-weight:650;margin:14px 0 5px}} input,select{{width:100%;min-height:42px;border:1px solid #aebbd0;border-radius:6px;padding:9px 11px;font:inherit}}
button,.button{{display:inline-flex;align-items:center;justify-content:center;min-height:42px;border:1px solid #1769aa;border-radius:6px;background:#1769aa;color:#fff;padding:8px 15px;font-weight:700;text-decoration:none;cursor:pointer}}
.secondary{{background:#fff;color:#1769aa}} .row{{display:flex;gap:10px;align-items:center;flex-wrap:wrap}} .muted{{color:#6b778c}} .error{{color:#b42318;white-space:pre-wrap}}
.success{{color:#166534;white-space:pre-wrap}} .settings-grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px;margin-top:20px}} .settings-card{{border:1px solid #e0e6ee;border-radius:7px;padding:18px}} .settings-card h2{{margin-top:0}}
.user{{border-top:1px solid #e2e7ef;padding:16px 0}} .checks{{display:flex;gap:14px;flex-wrap:wrap}} .checks label{{font-weight:500;margin:0}} .checks input{{width:auto;min-height:auto}}
.auth-shell{{max-width:1080px;margin:0 auto;padding:40px 20px}} .auth-shell .row{{display:block}} .auth-shell button,.auth-shell .button{{display:inline-block;vertical-align:middle;margin-right:10px;margin-bottom:6px}} .auth-shell label{{font-weight:bold}}
@media(max-width:640px){{main{{padding:22px 14px}}main.wide{{padding:0}}.panel{{padding:18px}}h1{{font-size:23px}}.settings-grid{{grid-template-columns:1fr}}}}
@media(max-width:640px){{.auth-shell{{padding:22px 14px}}}}
</style></head><body>{opening}{body}{closing}</body></html>"""
    from .ui_controls import with_ui_controls
    return with_ui_controls(html) if auth_form else with_browser_support_notice(html)


_AUTH_BROWSER_NOTICE = (
    f'<p class="muted">{BROWSER_POLICY_TEXT}</p>'
    '<p class="muted">로그인·회원가입의 기본 제출은 JavaScript 없이도 가능합니다. '
    '이는 구형 환경의 분석·그래프·SSO 지원이나 HTTPS 연결을 보장하지 않습니다.</p>'
)


def _auth_hidden_fields(return_to: str, csrf_token: str) -> str:
    return (
        f'<input type="hidden" name="returnTo" value="{escape(safe_return_to(return_to))}">'
        f'<input type="hidden" name="csrfToken" value="{escape(csrf_token)}">'
    )


def _login_page(
    return_to: str,
    *,
    csrf_token: str = "",
    message: str = "",
    success: bool = False,
    values: dict[str, str] | None = None,
) -> str:
    login_id = (values or {}).get("loginId", "")
    signup_url = "/signup?" + urlencode({"returnTo": safe_return_to(return_to)})
    body = f"""<div class="panel"><h1>RIST Edge 로그인</h1><p>승인받은 프로젝트에서 분석하고 보고서를 생성할 수 있습니다.</p>
<p id="message" class="{'success' if success else 'error'}" role="status">{escape(message)}</p>
<form id="form" method="post" action="/login" accept-charset="UTF-8">
{_auth_hidden_fields(return_to, csrf_token)}
<label for="login-id">로그인 ID</label><input id="login-id" name="loginId" autocomplete="username" minlength="3" maxlength="255" value="{escape(login_id)}" required>
<label for="login-password">비밀번호</label><input id="login-password" name="password" type="password" autocomplete="current-password" maxlength="200" required>
<p class="muted">쿠키를 허용해야 로그인 상태가 유지됩니다.</p>
<div class="row"><button type="submit">로그인</button><a class="button secondary" href="{escape(signup_url)}">회원가입</a></div></form>
{_AUTH_BROWSER_NOTICE}</div>"""
    return _page("RIST Edge 로그인", body, auth_form=True)


def _signup_page(
    return_to: str = "/",
    *,
    csrf_token: str = "",
    message: str = "",
    values: dict[str, str] | None = None,
) -> str:
    values = values or {}
    login_url = "/login?" + urlencode({"returnTo": safe_return_to(return_to)})
    body = f"""<div class="panel"><h1>회원가입</h1><p>가입 후 관리자가 FTIR, Raman, XRD, TEM 접근 권한을 승인합니다. SSO 연결 전에도 승인된 프로젝트의 보고서 생성은 가능합니다.</p>
<p id="message" class="error" role="status">{escape(message)}</p>
<form id="form" method="post" action="/signup" accept-charset="UTF-8">
{_auth_hidden_fields(return_to, csrf_token)}
<label for="signup-name">이름</label><input id="signup-name" name="displayName" maxlength="100" value="{escape(values.get('displayName', ''))}" required>
<label for="signup-id">로그인 ID</label><input id="signup-id" name="loginId" minlength="3" maxlength="64" pattern="[A-Za-z0-9._-]+" autocomplete="username" value="{escape(values.get('loginId', ''))}" required><p class="muted">영문, 숫자, 점, 밑줄, 하이픈을 사용할 수 있습니다.</p>
<label for="signup-email">이메일 (선택)</label><input id="signup-email" name="email" type="email" maxlength="255" autocomplete="email" value="{escape(values.get('email', ''))}">
<label for="signup-password">비밀번호</label><input id="signup-password" name="password" type="password" autocomplete="new-password" minlength="10" maxlength="200" required><p class="muted">10자 이상으로 입력하세요.</p>
<div class="row"><button type="submit">가입 신청</button><a class="button secondary" href="{escape(login_url)}">로그인</a></div></form>
{_AUTH_BROWSER_NOTICE}</div>"""
    return _page("RIST Edge 회원가입", body, auth_form=True)


def _auth_form_origin(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None or "\\" in value:
            return None
        return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


async def _read_auth_form(request: Request, settings: Settings) -> dict[str, str]:
    if settings.auth_cookie_secure and not _request_is_https(request):
        raise ApiException(426, "AUTH_HTTPS_REQUIRED", "보안 쿠키 설정을 사용 중입니다. HTTPS 주소로 접속하세요.")
    # Old IE does not send Origin on form POST. Require same-origin Referer then;
    # do not rely on SameSite, which those browsers also do not implement.
    source = request.headers.get("Origin")
    if source is None:
        source = request.headers.get("Referer", "")
    if _auth_form_origin(source) != _auth_form_origin(str(request.url)):
        raise ApiException(403, "CSRF_CHECK_FAILED", "요청 출처를 확인할 수 없습니다. 이 사이트의 로그인·가입 화면에서 다시 제출하세요.")
    if request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        raise ApiException(415, "AUTH_FORM_INVALID", "로그인·가입 양식으로 다시 제출하세요.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8192:
            raise ApiException(413, "AUTH_FORM_TOO_LARGE", "입력 내용이 너무 깁니다.")
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=12, errors="strict")
    except (UnicodeError, ValueError):
        raise ApiException(400, "AUTH_FORM_INVALID", "입력 내용을 확인하고 다시 제출하세요.") from None
    if any(len(items) != 1 for items in fields.values()):
        raise ApiException(400, "AUTH_FORM_INVALID", "중복된 입력 항목이 있습니다. 화면을 새로 열어 주세요.")
    values = {key: items[0] for key, items in fields.items()}
    cookie = request.cookies.get(AUTH_FORM_COOKIE, "")
    token = values.pop("csrfToken", "")
    if not AUTH_FORM_TOKEN_RE.fullmatch(cookie) or not AUTH_FORM_TOKEN_RE.fullmatch(token) or not hmac.compare_digest(cookie, token):
        raise ApiException(403, "CSRF_CHECK_FAILED", "인증 화면이 만료되었거나 쿠키가 차단되어 있습니다. 쿠키를 허용하고 다시 입력하세요.")
    return values


def _auth_form_validation_message(exc: ValidationError, *, signup: bool) -> str:
    # Never echo Pydantic's input/context: it may include the submitted password.
    field = exc.errors(include_input=False, include_context=False)[0]["loc"][0]
    return {
        "loginId": "로그인 ID를 확인하세요. 가입 ID는 영문·숫자·점·밑줄·하이픈 3~64자입니다." if signup else "로그인 ID를 3~255자로 입력하세요.",
        "password": "비밀번호를 10~200자로 입력하세요." if signup else "비밀번호를 1~200자로 입력하세요.",
        "displayName": "이름을 1~100자로 입력하세요.",
        "email": "올바른 이메일 주소를 입력하거나 비워 두세요.",
        "returnTo": "이동할 주소가 올바르지 않습니다. 로그인 화면을 다시 열어 주세요.",
    }.get(str(field), "입력 내용을 확인하고 다시 제출하세요.")


def _account_page(context: AuthContext, settings: Settings) -> str:
    data = _context_payload(context, settings)
    project_links = "".join(
        f'<a class="button secondary" href="/{project.lower() if project != "FTIR" else "ftir"}">{escape(project)}</a>'
        for project in PROJECT_CODES
        if context.is_admin or project in context.projects
    ) or '<span class="muted">아직 승인된 프로젝트가 없습니다.</span>'
    sso_text = "연결됨" if data["ssoLinked"] else "연결 안 됨"
    mode = _sso_mode(settings)
    if mode in {"posco", "lims"} and (settings.sso_allow_http or _edge_public_https(settings)):
        current_employee_id = str(
            (context.sso_identity or {}).get("employee_id") or context.login_id
        )
        sso_control = f"""<form class="settings-card" id="sso-form" method="post" action="/account" accept-charset="UTF-8">
<h2>{escape(settings.sso_provider_name)} 연결 / 재인증</h2>
<p class="muted">입력한 SSO 비밀번호는 인증 서버로 즉시 검증하며 저장하거나 감사 로그에 남기지 않습니다.</p>
<label for="sso-username">SSO ID</label><input id="sso-username" name="username" maxlength="100" pattern="[A-Za-z0-9._-]+" autocomplete="username" value="{escape(current_employee_id)}" required>
<label for="sso-password">SSO 비밀번호</label><input id="sso-password" name="password" type="password" maxlength="200" autocomplete="current-password" required>
<p id="sso-message"></p><button type="submit">SSO 인증</button></form>"""
    elif mode in {"posco", "lims"}:
        sso_control = '<p class="error">SSO 비밀번호 보호를 위해 Edge HTTPS 적용 후 인증할 수 있습니다.</p>'
    elif mode == "oidc":
        sso_control = f'<a class="button" href="/auth/sso/start?returnTo=/account">{escape(settings.sso_provider_name)} 연결 / 재인증</a>'
    else:
        sso_control = '<p class="error">지원하지 않는 SSO 연동 방식이 설정되어 있습니다.</p>'
    body = f"""<section class="panel"><div class="row" style="justify-content:space-between"><div><h1>회원정보 관리</h1><p><strong>{escape(context.display_name)}</strong> · 로그인 ID {escape(context.login_id)}</p></div><nav class="row" aria-label="회원정보 메뉴"><a class="button secondary" id="account-dashboard" href="/" data-rist-nav="dashboard">대시보드</a><a class="button secondary" href="/my/reports" data-rist-nav="history">내 보고서 이력</a><button class="secondary" id="logout" type="button">로그아웃</button></nav></div>
<div class="settings-grid"><form class="settings-card" id="profile-form" method="post" action="/account" accept-charset="UTF-8"><h2>회원정보 수정</h2><label>로그인 ID</label><input value="{escape(context.login_id)}" disabled><label>이름</label><input name="displayName" maxlength="100" value="{escape(context.display_name)}" required><label>이메일 (선택)</label><input name="email" type="email" maxlength="255" value="{escape(context.email or '')}"><p id="profile-message"></p><button type="submit">회원정보 저장</button></form>
<form class="settings-card" id="password-form" method="post" action="/account" accept-charset="UTF-8"><h2>비밀번호 변경</h2><label>현재 비밀번호</label><input name="currentPassword" type="password" autocomplete="current-password" required><label>새 비밀번호</label><input name="newPassword" type="password" autocomplete="new-password" minlength="10" required><label>새 비밀번호 확인</label><input name="confirmPassword" type="password" autocomplete="new-password" minlength="10" required><p class="muted">변경 후 모든 기기에서 로그아웃되며 SSO 인증도 다시 필요합니다.</p><p id="password-message"></p><button type="submit">비밀번호 변경</button></form></div>
<h2>승인된 프로젝트</h2><div class="row">{project_links}</div><section id="sso-auth"><h2>보고서 전송 인증</h2><p class="muted">다른 기기에서도 같은 회원으로 다시 로그인하면 유효기간이 남은 SSO 인증을 이어서 사용합니다. 재접속만으로 인증 유효기간이 늘어나지는 않습니다.</p><p>사내 SSO: <strong id="sso-link-state">{sso_text}</strong><br>최근 전송 인증: <strong id="sso-valid-state">{'유효' if data['ssoRecentlyAuthenticated'] else '재인증 필요'}</strong><br>인증 유효기간: <span id="sso-valid-minutes">{data['ssoValidMinutes']}</span>분<br>현재 인증 만료: <span id="sso-expires-at">{escape(data['ssoExpiresAt'] or '인증 필요')}</span></p>
{sso_control}<p class="muted">SSO 인증을 초기화하면 모든 기기에서 다시 인증해야 합니다. 현재 로컬 로그인과 작성 중인 보고서는 유지됩니다.</p><button class="secondary" id="sso-reset" type="button">내 SSO 인증 초기화</button><p id="sso-reset-message" role="status" aria-live="polite"></p></section>
{'<h2>관리</h2><div class="row"><a class="button secondary" href="/admin/users">회원·권한 관리</a><a class="button secondary" href="/operations" data-rist-nav="operations">운영 관리</a></div>' if context.is_admin else ''}
</section><script>
const profileForm=document.getElementById('profile-form'),passwordForm=document.getElementById('password-form'),ssoForm=document.getElementById('sso-form');
async function jsonRequest(url,body){{const response=await fetch(url,{{method:url.endsWith('/password')?'POST':'PATCH',headers:{{'Content-Type':'application/json','X-Requested-With':'RIST-Account'}},body:JSON.stringify(body)}});const data=await response.json().catch(()=>({{}}));if(!response.ok)throw new Error(data.message||'요청을 처리하지 못했습니다.');return data}}
profileForm.onsubmit=async event=>{{event.preventDefault();const message=document.getElementById('profile-message'),button=profileForm.querySelector('button');button.disabled=true;try{{const form=new FormData(profileForm);await jsonRequest('/api/v1/auth/me',{{displayName:form.get('displayName'),email:form.get('email')||null}});message.className='success';message.textContent='회원정보를 저장했습니다.'}}catch(error){{message.className='error';message.textContent=error.message}}finally{{button.disabled=false}}}};
passwordForm.onsubmit=async event=>{{event.preventDefault();const form=new FormData(passwordForm),message=document.getElementById('password-message'),button=passwordForm.querySelector('button');if(form.get('newPassword')!==form.get('confirmPassword')){{message.className='error';message.textContent='새 비밀번호 확인이 일치하지 않습니다.';return}}button.disabled=true;try{{await jsonRequest('/api/v1/auth/password',{{currentPassword:form.get('currentPassword'),newPassword:form.get('newPassword')}});message.className='success';message.textContent='비밀번호를 변경했습니다. 다시 로그인해 주세요.';setTimeout(()=>location.href='/login',700)}}catch(error){{message.className='error';message.textContent=error.message;button.disabled=false}}}};
if(ssoForm)ssoForm.onsubmit=async event=>{{event.preventDefault();const form=new FormData(ssoForm),message=document.getElementById('sso-message'),button=ssoForm.querySelector('button'),password=ssoForm.elements.password;button.disabled=true;message.className='muted';message.textContent='SSO 인증 중...';try{{const params=new URLSearchParams(location.search),response=await fetch('/api/v1/auth/sso/verify',{{method:'POST',headers:{{'Content-Type':'application/json','X-Requested-With':'RIST-Account'}},body:JSON.stringify({{username:form.get('username'),password:form.get('password'),returnTo:params.get('ssoReturnTo')||'/account'}})}}),data=await response.json().catch(()=>({{}}));if(!response.ok)throw new Error(data.message||'SSO 인증에 실패했습니다.');message.className='success';message.textContent='SSO 인증을 완료했습니다.';await refreshSsoStatus();const target=data.returnTo||'/account';if(target.split('?')[0]!=='/account')location.href=target}}catch(error){{message.className='error';message.textContent=error.message;button.disabled=false}}finally{{password.value='';button.disabled=false}}}};
async function refreshSsoStatus(){{const response=await fetch('/api/v1/auth/me',{{cache:'no-store'}});if(!response.ok)return;const user=await response.json();document.getElementById('sso-link-state').textContent=user.ssoLinked?'연결됨':'연결 안 됨';document.getElementById('sso-valid-state').textContent=user.ssoRecentlyAuthenticated?'유효':'재인증 필요';document.getElementById('sso-valid-minutes').textContent=user.ssoValidMinutes;document.getElementById('sso-expires-at').textContent=user.ssoExpiresAt?new Date(user.ssoExpiresAt).toLocaleString('ko-KR'):'인증 필요'}}
document.getElementById('sso-reset').onclick=async()=>{{if(!confirm('모든 기기의 내 SSO 인증을 초기화하시겠습니까? 로컬 로그인은 유지됩니다.'))return;const button=document.getElementById('sso-reset'),message=document.getElementById('sso-reset-message');button.disabled=true;try{{const response=await fetch('/api/v1/auth/sso/reset',{{method:'POST',headers:{{'X-Requested-With':'RIST-Account'}}}}),data=await response.json();if(!response.ok)throw new Error(data.message||'초기화하지 못했습니다.');if(ssoForm)ssoForm.elements.password.value='';await refreshSsoStatus();message.className='success';message.textContent='모든 기기의 SSO 인증을 초기화했습니다. 전송 전에 다시 인증해 주세요.'}}catch(error){{message.className='error';message.textContent=error.message}}finally{{button.disabled=false}}}};
refreshSsoStatus().catch(()=>{{}});window.addEventListener('focus',()=>refreshSsoStatus().catch(()=>{{}}));setInterval(()=>{{if(!document.hidden)refreshSsoStatus().catch(()=>{{}})}},30000);
document.getElementById('logout').onclick=async()=>{{await fetch('/api/v1/auth/logout',{{method:'POST',headers:{{'X-Requested-With':'RIST-Account'}}}});location.href='/login';}};
</script>"""
    return _page("회원정보 관리", body)


def _admin_page() -> str:
    body = """
<style>
.admin-shell{width:100%;max-width:none;margin:0}.admin-top{min-height:64px;background:#fff;border-bottom:1px solid #d8dee8;display:flex;justify-content:space-between;gap:16px;align-items:center;flex-wrap:wrap;padding:0 24px}.admin-top h1{font-size:21px;margin:0}.admin-content{width:100%;padding:20px 24px 40px}.top-actions{display:flex;align-items:center;justify-content:flex-end;gap:8px;flex-wrap:wrap}.top-actions a,.logout-button{display:inline-flex;align-items:center;justify-content:center;min-height:38px;border:1px solid #bcc7d6;border-radius:6px;background:#fff;color:#42526b;padding:7px 12px;text-decoration:none;font:inherit;font-weight:700;cursor:pointer}.logout-button:disabled{opacity:.55;cursor:wait}.admin-tabs{display:flex;gap:4px;overflow-x:auto;border-bottom:1px solid #d8e0e8;margin:0 0 16px}.admin-tab{padding:11px 16px;color:#657286;text-decoration:none;font-weight:700;white-space:nowrap;border-bottom:3px solid transparent}.admin-tab.active{color:#183153;border-color:#2563eb}.admin-panel{background:#fff;border:1px solid #d8e0e8;border-radius:8px;padding:18px}.admin-summary{display:grid;grid-template-columns:repeat(5,minmax(100px,1fr));gap:9px;margin:16px 0}.summary-card{background:#f6f8fb;border:1px solid #d8e0e8;border-radius:6px;padding:12px}.summary-card strong{display:block;font-size:21px}.summary-card span{font-size:12px;color:#687587}.admin-filter{display:grid;grid-template-columns:minmax(240px,1fr) 180px auto;gap:8px}.admin-note{background:#f2f7fc;border-left:4px solid #2879bd;padding:12px;margin:14px 0;color:#405069}.message{border-radius:6px;padding:10px 12px;background:#ecfdf3;color:#166534}.message.error{background:#fef2f2;color:#b42318}.bulk-toolbar{display:grid;grid-template-columns:minmax(150px,1fr) auto minmax(160px,220px) auto auto;gap:8px;align-items:center;padding:10px 12px;border:1px solid #c9d5e5;border-radius:7px;background:#f8fafc;margin:12px 0}.bulk-toolbar strong{font-size:16px}.bulk-toolbar button:disabled,.bulk-toolbar select:disabled{opacity:.5;cursor:not-allowed}.member-table-wrap{position:relative;border:1px solid #d8e0e8;border-radius:7px;overflow:auto}.member-table{width:100%;min-width:1266px;table-layout:fixed;border-collapse:collapse}.member-table th{background:#f5f7fa;color:#526277;font-size:12px;text-align:left;white-space:nowrap}.member-table th,.member-table td{min-width:0;border-bottom:1px solid #e5eaf0;padding:11px 12px;vertical-align:middle;overflow-wrap:anywhere}.member-table tbody tr{cursor:pointer}.member-table tbody tr:hover{background:#f6f9fd}.member-table tbody tr:last-child td{border-bottom:0}.member-name{font-weight:750;color:#172b4d}.member-id{font-size:12px;color:#687587;overflow-wrap:anywhere}.badges{display:flex;max-width:100%;min-width:0;gap:5px;flex-wrap:wrap}.badge{display:inline-flex;box-sizing:border-box;max-width:100%;align-items:center;justify-content:center;min-height:24px;font-size:12px;line-height:1.25;padding:3px 7px;border-radius:999px;background:#edf2f7;color:#405069;text-align:center;white-space:normal;overflow-wrap:anywhere}.badge.active,.badge.sso{background:#dcfce7;color:#166534}.badge.pending{background:#fef3c7;color:#92400e}.badge.suspended{background:#fee2e2;color:#9b1c1c}.badge.project{border:1px solid #cdd8e6;background:#fff;color:#34435a}.member-select,#select-all-members,input.project,input.role{width:18px;min-height:18px;height:18px;margin:0;accent-color:#1769aa}.row-edit{min-height:34px;padding:5px 10px;background:#fff;color:#1769aa}.empty{text-align:center;padding:30px;color:#687587}.drawer-backdrop{position:fixed;inset:0;z-index:200;background:rgba(15,23,42,.34);display:flex;justify-content:flex-end}.drawer-backdrop[hidden]{display:none}.member-drawer{width:min(520px,100%);height:100%;overflow-y:auto;background:#fff;box-shadow:-8px 0 24px rgba(15,23,42,.18);padding:20px}.drawer-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;border-bottom:1px solid #e1e7ef;padding-bottom:14px}.drawer-head h2{margin:0}.icon-button{width:38px;min-height:38px;padding:0;background:#fff;color:#42526b;border-color:#b9c4d3;font-size:24px;line-height:1}.drawer-section{border:0;border-bottom:1px solid #e1e7ef;margin:0;padding:16px 0}.drawer-section legend{font-weight:750;padding:0;margin-bottom:9px}.checks{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.checks label{display:flex;align-items:center;gap:7px;margin:0;font-weight:550}.sso-detail{background:#f8fafc;border:1px solid #e1e7ef;border-radius:6px;padding:12px;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.sso-detail b{display:block;font-size:11px;color:#687587;margin-bottom:3px}.drawer-actions{position:sticky;bottom:-20px;background:#fff;border-top:1px solid #d8e0e8;margin:18px -20px -20px;padding:14px 20px;display:flex;justify-content:flex-end;gap:8px}.drawer-actions .secondary{background:#fff;color:#1769aa}.busy{cursor:wait}.busy button{pointer-events:none}.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.sso-policy-controls{display:flex;align-items:center;flex-wrap:wrap;gap:8px}.sso-policy-controls input{width:130px;max-width:100%}.sso-policy-controls select{width:100px;max-width:100%}.sso-policy-controls button{width:auto;white-space:nowrap}
@media(max-width:900px){.admin-top{padding:12px 14px;align-items:flex-start}.admin-top .top-actions{width:100%}.admin-top h1{font-size:19px}.admin-content{padding:14px}.admin-summary{grid-template-columns:repeat(2,1fr)}.admin-filter{grid-template-columns:1fr}.bulk-toolbar{grid-template-columns:1fr 1fr}.bulk-selection{grid-column:1/-1}.bulk-toolbar select{grid-column:1/-1}.admin-panel{padding:13px}.member-drawer{padding:16px}.drawer-actions{bottom:-16px;margin:18px -16px -16px;padding:12px 16px}}
</style>
<div class="admin-shell">
  <header class="admin-top"><div><h1>RIST 운영 관리</h1><span class="muted">회원 승인과 접근·전송 권한 관리</span></div><div class="top-actions"><a href="/" data-rist-nav="dashboard">대시보드</a><a href="/account" data-rist-nav="account">회원정보 관리</a><button class="logout-button" id="logout-button" type="button">로그아웃</button></div></header>
  <div class="admin-content">
  <nav class="admin-tabs" aria-label="운영 관리 메뉴"><a class="admin-tab" href="/operations">사용 기록</a><a class="admin-tab" href="/errors">오류 기록</a><a class="admin-tab" href="/report-management">보고서·파일 관리</a><a class="admin-tab active" href="/admin/users" aria-current="page">회원 관리</a><a class="admin-tab" href="/voc">VOC 게시판</a></nav>
  <section class="admin-panel">
    <h2>회원 관리</h2><p class="muted">가입 승인, 프로젝트 접근권한, 관리자·보고서 전송 역할과 SSO 인증 상태를 확인하고 변경합니다.</p>
    <p id="message" class="message" hidden></p>
    <form id="sso-policy-form" class="admin-note"><label for="sso-policy-duration">SSO 인증 유효기간</label><div class="sso-policy-controls"><input id="sso-policy-duration" type="number" min="1" max="43200" step="1" required aria-describedby="sso-policy-help"><select id="sso-policy-unit" aria-label="SSO 인증 유효기간 단위"><option value="minutes">분</option><option value="hours">시간</option><option value="days">일</option></select><button id="sso-policy-save" type="submit">유효기간 저장</button></div><p id="sso-policy-help">숫자와 단위를 선택하세요. 예: 7일 또는 24시간. 1분~30일 범위의 정수로 설정할 수 있습니다. 저장 즉시 적용되며 이미 만료되거나 초기화된 인증은 다시 살아나지 않습니다. 같은 회원으로 다시 로그인해도 마지막 SSO 인증부터 유효기간 동안 유지됩니다. 비밀번호 변경·계정 중지·SSO 초기화 시에는 다시 인증해야 합니다.</p><p id="sso-policy-message" role="status" aria-live="polite"></p></form>
    <div class="admin-summary"><div class="summary-card"><strong id="total-count">0</strong><span>전체 회원</span></div><div class="summary-card"><strong id="pending-count">0</strong><span>승인 대기</span></div><div class="summary-card"><strong id="active-count">0</strong><span>사용 가능</span></div><div class="summary-card"><strong id="sso-count">0</strong><span>SSO 연결·활성</span></div><div class="summary-card"><strong id="sender-count">0</strong><span>전송 역할 보유</span></div></div>
    <div class="admin-filter"><input id="member-search" type="search" placeholder="로그인 ID, 이름, 사번 검색"><select id="status-filter"><option value="">모든 승인 상태</option><option value="PENDING">승인 대기</option><option value="ACTIVE">사용 가능</option><option value="SUSPENDED">사용 중지</option></select><button id="reload" type="button">새로고침</button></div>
    <div class="admin-note"><strong>권한 기준:</strong> 보고서 생성은 <code>ACTIVE</code>와 프로젝트 접근권한이 필요합니다. 보고서 전송은 <code>REPORT_SENDER</code>, 활성 SSO 연결, 해당 회원의 유효기간 내 SSO 인증까지 필요합니다.</div>
    <div class="bulk-toolbar" id="bulk-toolbar"><div class="bulk-selection"><strong><span id="selected-count">0</span>명 선택</strong><div class="muted">목록의 체크박스로 일괄 작업할 회원을 선택하세요.</div></div><button id="bulk-approve" type="button" disabled>선택 회원 승인</button><label class="sr-only" for="bulk-project">일괄 프로젝트 권한</label><select id="bulk-project" disabled><option value="">프로젝트 선택</option><option value="FTIR">FTIR</option><option value="RAMAN">RAMAN</option><option value="XRD">XRD</option><option value="TEM">TEM</option></select><button id="bulk-grant" type="button" disabled>권한 부여</button><button id="bulk-sso-reset" type="button" disabled>선택 회원 SSO 초기화</button><button id="bulk-revoke" class="secondary" type="button" disabled>권한 회수</button></div>
    <div class="member-table-wrap"><table class="member-table"><colgroup><col style="width:46px"><col style="width:250px"><col style="width:110px"><col style="width:220px"><col style="width:190px"><col style="width:170px"><col style="width:180px"><col style="width:100px"></colgroup><thead><tr><th><input id="select-all-members" type="checkbox" aria-label="검색 결과 전체 선택"></th><th>회원</th><th>승인 상태</th><th>프로젝트 권한</th><th>역할</th><th>SSO 인증</th><th>최근 로그인</th><th><span class="sr-only">편집</span></th></tr></thead><tbody id="users"><tr><td colspan="8" class="empty">회원 목록을 불러오는 중입니다.</td></tr></tbody></table></div>
  </section>
  </div>
</div>
<div class="drawer-backdrop" id="drawer-backdrop" hidden><aside class="member-drawer" id="member-drawer" aria-labelledby="drawer-title"><div class="drawer-head"><div><h2 id="drawer-title">회원 권한 편집</h2><div id="drawer-member-id" class="muted"></div></div><button class="icon-button" id="drawer-close" type="button" aria-label="닫기">&times;</button></div><label for="drawer-status">승인 상태</label><select id="drawer-status"><option value="PENDING">승인 대기</option><option value="ACTIVE">사용 가능</option><option value="SUSPENDED">사용 중지</option></select><fieldset class="drawer-section"><legend>프로젝트 접근 및 보고서 생성</legend><div class="checks" id="drawer-projects"></div></fieldset><fieldset class="drawer-section"><legend>운영·전송 역할</legend><div class="checks" id="drawer-roles"></div></fieldset><h2>SSO 인증 정보</h2><div class="sso-detail" id="drawer-sso"></div><p>초기화하면 이 회원의 모든 기기에서 다시 SSO 인증해야 합니다. 로컬 로그인은 유지됩니다.</p><button class="secondary" id="drawer-sso-reset" type="button">이 회원의 SSO 인증 즉시 초기화</button><div class="drawer-actions"><button class="secondary" id="drawer-cancel" type="button">취소</button><button id="drawer-save" type="button">변경사항 저장</button></div></aside></div>
<script>
const projects=['FTIR','RAMAN','XRD','TEM'],roles=['ADMIN','REPORT_SENDER'];
const roleLabel={ADMIN:'운영 관리자',REPORT_SENDER:'보고서 전송 권한'},statusLabel={PENDING:'승인 대기',ACTIVE:'사용 가능',SUSPENDED:'사용 중지'};
const usersEl=document.getElementById('users'),message=document.getElementById('message'),search=document.getElementById('member-search'),statusFilter=document.getElementById('status-filter'),selectAll=document.getElementById('select-all-members'),backdrop=document.getElementById('drawer-backdrop');let members=[],selected=new Set(),editingId=null;
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const date=v=>{if(!v)return '-';const d=new Date(v);return Number.isNaN(d.getTime())?esc(v):esc(d.toLocaleString('ko-KR'))};
function badgeClass(status){return status==='ACTIVE'?'active':status==='PENDING'?'pending':'suspended'}
function updateSummary(){document.getElementById('total-count').textContent=members.length;document.getElementById('pending-count').textContent=members.filter(x=>x.status==='PENDING').length;document.getElementById('active-count').textContent=members.filter(x=>x.status==='ACTIVE').length;document.getElementById('sso-count').textContent=members.filter(x=>x.sso&&x.sso.active).length;document.getElementById('sender-count').textContent=members.filter(x=>(x.roles||[]).includes('REPORT_SENDER')).length}
function visibleMembers(){const term=search.value.trim().toLowerCase(),filter=statusFilter.value;return members.filter(u=>{const text=[u.loginId,u.displayName,u.email,u.sso?.employee_id,u.sso?.display_name].filter(Boolean).join(' ').toLowerCase();return(!term||text.includes(term))&&(!filter||u.status===filter)})}
function permissionBadges(values,kind=''){return values.length?values.map(x=>`<span class="badge ${kind}">${esc(kind==='role'?(roleLabel[x]||x):x)}</span>`).join(''):'<span class="muted">없음</span>'}
function render(){const visible=visibleMembers();if(!visible.length){usersEl.innerHTML='<tr><td colspan="8" class="empty">조건에 맞는 회원이 없습니다.</td></tr>';syncSelection();return}usersEl.innerHTML=visible.map(u=>{const ssoActive=Boolean(u.sso&&u.sso.active),ssoText=!u.sso?'미연결':ssoActive?'인증됨':'연결 중지';return `<tr data-member-row data-id="${esc(u.userId)}" tabindex="0"><td><input class="member-select" type="checkbox" aria-label="${esc(u.displayName||u.loginId)} 선택" ${selected.has(u.userId)?'checked':''}></td><td><div class="member-name">${esc(u.displayName||u.loginId)}</div><div class="member-id">${esc(u.loginId)}${u.email?' · '+esc(u.email):''}</div></td><td><span class="badge ${badgeClass(u.status)}">${esc(statusLabel[u.status]||u.status)}</span></td><td><div class="badges">${permissionBadges(u.projects||[],'project')}</div></td><td><div class="badges">${permissionBadges(u.roles||[],'role')}</div></td><td><span class="badge ${ssoActive?'sso':'suspended'}">${esc(ssoText)}</span><div class="member-id">${date(u.sso?.last_authenticated_at)}</div></td><td>${date(u.lastLoginAt)}</td><td><button class="row-edit" type="button">권한 편집</button></td></tr>`}).join('');syncSelection()}
function syncSelection(){const visible=visibleMembers(),visibleSelected=visible.filter(u=>selected.has(u.userId)).length;selectAll.checked=Boolean(visible.length)&&visibleSelected===visible.length;selectAll.indeterminate=visibleSelected>0&&visibleSelected<visible.length;document.getElementById('selected-count').textContent=selected.size;const any=selected.size>0,project=Boolean(document.getElementById('bulk-project').value);document.getElementById('bulk-approve').disabled=!any;document.getElementById('bulk-project').disabled=!any;document.getElementById('bulk-grant').disabled=!any||!project;document.getElementById('bulk-revoke').disabled=!any||!project;document.getElementById('bulk-sso-reset').disabled=!any}
function showNotice(text,error=false){message.textContent=text;message.className=error?'message error':'message';message.hidden=false;message.scrollIntoView({block:'nearest'})}
async function load(){message.hidden=true;usersEl.innerHTML='<tr><td colspan="8" class="empty">회원 목록을 불러오는 중입니다.</td></tr>';const r=await fetch('/api/v1/auth/admin/users');const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.message||'회원 목록을 불러오지 못했습니다.');members=d.items||[];selected=new Set([...selected].filter(id=>members.some(u=>u.userId===id)));updateSummary();render()}
async function updateMember(user,body){const r=await fetch('/api/v1/auth/admin/users/'+encodeURIComponent(user.userId),{method:'PATCH',headers:{'Content-Type':'application/json','X-Requested-With':'RIST-Admin'},body:JSON.stringify(body)});const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(`${user.displayName||user.loginId}: ${d.message||'저장하지 못했습니다.'}`);return d}
function openEditor(id){const user=members.find(u=>u.userId===id);if(!user)return;editingId=id;document.getElementById('drawer-title').textContent=user.displayName||user.loginId;document.getElementById('drawer-member-id').textContent=`로그인 ID ${user.loginId}${user.email?' · '+user.email:''}`;document.getElementById('drawer-status').value=user.status;document.getElementById('drawer-projects').innerHTML=projects.map(x=>`<label><input class="project" type="checkbox" value="${x}" ${(user.projects||[]).includes(x)?'checked':''}> ${x}</label>`).join('');document.getElementById('drawer-roles').innerHTML=roles.map(x=>`<label><input class="role" type="checkbox" value="${x}" ${(user.roles||[]).includes(x)?'checked':''}> ${roleLabel[x]}</label>`).join('');const ssoText=!user.sso?'미연결 · 보고서 전송 불가':user.sso.active?'연결·활성':'연결 중지 · 보고서 전송 불가';document.getElementById('drawer-sso').innerHTML=`<div><b>SSO 상태</b>${esc(ssoText)}</div><div><b>제공자 / 사번</b>${esc(user.sso?.provider||'-')} / ${esc(user.sso?.employee_id||'-')}</div><div><b>SSO 사용자</b>${esc(user.sso?.display_name||user.sso?.email||'-')}</div><div><b>최근 SSO 인증</b>${date(user.sso?.last_authenticated_at)}</div>`;backdrop.hidden=false;document.body.style.overflow='hidden';document.getElementById('drawer-close').focus()}
function closeEditor(){backdrop.hidden=true;document.body.style.overflow='';editingId=null}
const ssoPolicyUnits={minutes:{factor:1,label:'분'},hours:{factor:60,label:'시간'},days:{factor:1440,label:'일'}};
const policyDuration=document.getElementById('sso-policy-duration'),policyUnit=document.getElementById('sso-policy-unit');
function updateSsoPolicyBounds(){policyDuration.max=String(43200/ssoPolicyUnits[policyUnit.value].factor)}
function displaySsoPolicy(minutes){
  policyUnit.value=minutes%1440===0?'days':minutes%60===0?'hours':'minutes';
  updateSsoPolicyBounds();policyDuration.value=minutes/ssoPolicyUnits[policyUnit.value].factor;
}
policyUnit.addEventListener('change',updateSsoPolicyBounds);
async function loadSsoPolicy(){const response=await fetch('/api/v1/auth/admin/sso-policy',{cache:'no-store'}),data=await response.json();if(!response.ok)throw new Error(data.message||'SSO 정책을 불러오지 못했습니다.');displaySsoPolicy(data.validMinutes)}
document.getElementById('sso-policy-form').onsubmit=async event=>{
  event.preventDefault();const button=document.getElementById('sso-policy-save'),notice=document.getElementById('sso-policy-message');
  if(!policyDuration.reportValidity())return;
  const validMinutes=Number(policyDuration.value)*ssoPolicyUnits[policyUnit.value].factor;
  button.disabled=true;policyDuration.disabled=true;policyUnit.disabled=true;
  try{
    const response=await fetch('/api/v1/auth/admin/sso-policy',{method:'PATCH',headers:{'Content-Type':'application/json','X-Requested-With':'RIST-Admin'},body:JSON.stringify({validMinutes})}),data=await response.json();
    if(!response.ok)throw new Error(data.message||'SSO 정책을 저장하지 못했습니다.');
    displaySsoPolicy(data.validMinutes);notice.className='success';notice.textContent='SSO 인증 유효기간을 '+policyDuration.value+ssoPolicyUnits[policyUnit.value].label+'로 저장했습니다.';await load();
  }catch(error){notice.className='error';notice.textContent=error.message}
  finally{button.disabled=false;policyDuration.disabled=false;policyUnit.disabled=false}
};
async function resetMemberSso(id){const response=await fetch('/api/v1/auth/admin/users/'+encodeURIComponent(id)+'/sso/reset',{method:'POST',headers:{'X-Requested-With':'RIST-Admin'}}),data=await response.json();if(!response.ok)throw new Error(data.message||'SSO 인증을 초기화하지 못했습니다.')}
document.getElementById('drawer-sso-reset').onclick=async()=>{if(!editingId)return;const id=editingId,user=members.find(u=>u.userId===id);if(!confirm((user?.displayName||user?.loginId||'이 회원')+'의 모든 기기 SSO 인증을 즉시 초기화하시겠습니까?'))return;const button=document.getElementById('drawer-sso-reset');button.disabled=true;try{await resetMemberSso(id);await load();openEditor(id);showNotice('이 회원의 모든 기기 SSO 인증을 초기화했습니다.')}catch(error){showError(error)}finally{button.disabled=false}};
document.getElementById('bulk-sso-reset').onclick=async()=>{const ids=[...selected];if(!ids.length||!confirm(ids.length+'명의 모든 기기 SSO 인증을 즉시 초기화하시겠습니까?'))return;const button=document.getElementById('bulk-sso-reset');button.disabled=true;let done=0;try{for(const id of ids){await resetMemberSso(id);done++}await load();showNotice(done+'명의 SSO 인증을 초기화했습니다.')}catch(error){await load().catch(()=>{});showNotice(done+'명 초기화 후 오류: '+error.message,true)}finally{syncSelection()}};
loadSsoPolicy().catch(error=>{const notice=document.getElementById('sso-policy-message');notice.className='error';notice.textContent=error.message;document.getElementById('sso-policy-save').disabled=true});

async function saveEditor(){const user=members.find(u=>u.userId===editingId);if(!user)return;const button=document.getElementById('drawer-save'),body={status:document.getElementById('drawer-status').value,projects:[...document.querySelectorAll('#drawer-projects .project:checked')].map(x=>x.value),roles:[...document.querySelectorAll('#drawer-roles .role:checked')].map(x=>x.value)};button.disabled=true;button.textContent='저장 중...';try{await updateMember(user,body);closeEditor();await load();showNotice(`${user.displayName||user.loginId} 회원의 권한을 저장했습니다.`)}catch(e){showNotice(e.message,true)}finally{button.disabled=false;button.textContent='변경사항 저장'}}
async function bulkUpdate(transform,successText,confirmText=''){const targets=members.filter(u=>selected.has(u.userId));if(!targets.length)return;if(confirmText&&!confirm(confirmText))return;const toolbar=document.getElementById('bulk-toolbar');toolbar.classList.add('busy');try{const results=await Promise.allSettled(targets.map(user=>updateMember(user,transform(user))));const failures=results.filter(x=>x.status==='rejected');await load();if(failures.length){showNotice(`${targets.length-failures.length}명 처리, ${failures.length}명 실패: ${failures[0].reason.message}`,true)}else{selected.clear();render();showNotice(`${targets.length}명에게 ${successText}`)}}catch(e){showNotice(e.message||'일괄 권한 처리 중 오류가 발생했습니다.',true)}finally{toolbar.classList.remove('busy')}}
async function logout(){const button=document.getElementById('logout-button');button.disabled=true;try{const response=await fetch('/api/v1/auth/logout',{method:'POST',headers:{'X-Requested-With':'RIST-Operations'}});if(!response.ok)throw new Error('로그아웃하지 못했습니다.');location.href='/login'}catch(error){button.disabled=false;showError(error)}}
usersEl.addEventListener('change',e=>{const checkbox=e.target.closest('.member-select');if(!checkbox)return;const id=checkbox.closest('tr').dataset.id;checkbox.checked?selected.add(id):selected.delete(id);syncSelection()});usersEl.addEventListener('click',e=>{const row=e.target.closest('[data-member-row]');if(row&&!e.target.closest('input,button,a,label,select'))openEditor(row.dataset.id);const edit=e.target.closest('.row-edit');if(edit)openEditor(edit.closest('tr').dataset.id)});usersEl.addEventListener('keydown',e=>{if((e.key==='Enter'||e.key===' ')&&!e.target.closest('input,button')){e.preventDefault();openEditor(e.target.closest('tr')?.dataset.id)}});selectAll.addEventListener('change',()=>{visibleMembers().forEach(u=>selectAll.checked?selected.add(u.userId):selected.delete(u.userId));render()});search.addEventListener('input',render);statusFilter.addEventListener('change',render);document.getElementById('bulk-project').addEventListener('change',syncSelection);document.getElementById('bulk-approve').addEventListener('click',()=>bulkUpdate(u=>({status:'ACTIVE',projects:u.projects||[],roles:u.roles||[]}), '사용 승인을 적용했습니다.'));document.getElementById('bulk-grant').addEventListener('click',()=>{const project=document.getElementById('bulk-project').value;if(project)bulkUpdate(u=>({status:u.status,projects:[...new Set([...(u.projects||[]),project])].sort(),roles:u.roles||[]}),`${project} 프로젝트 권한을 부여했습니다.`)});document.getElementById('bulk-revoke').addEventListener('click',()=>{const project=document.getElementById('bulk-project').value;if(project)bulkUpdate(u=>({status:u.status,projects:(u.projects||[]).filter(x=>x!==project),roles:u.roles||[]}),`${project} 프로젝트 권한을 회수했습니다.`,`${selected.size}명의 ${project} 권한을 회수하시겠습니까?`)});document.getElementById('drawer-save').addEventListener('click',saveEditor);document.getElementById('drawer-close').addEventListener('click',closeEditor);document.getElementById('drawer-cancel').addEventListener('click',closeEditor);backdrop.addEventListener('click',e=>{if(e.target===backdrop)closeEditor()});document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!backdrop.hidden)closeEditor()});document.getElementById('reload').addEventListener('click',()=>load().catch(showError));document.getElementById('logout-button').addEventListener('click',logout);function showError(e){showNotice(e.message,true)}load().catch(showError);
</script>"""
    return _page("회원·권한 관리", body, wide=True)


def install_auth(app: FastAPI, settings: Settings, database: Database) -> None:
    service = AuthService(settings, database)
    app.state.auth_service = service
    router = APIRouter()

    def form_response(
        request: Request,
        *,
        signup: bool = False,
        return_to: str = "/",
        message: str = "",
        success: bool = False,
        values: dict[str, str] | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        token = request.cookies.get(AUTH_FORM_COOKIE, "")
        if not AUTH_FORM_TOKEN_RE.fullmatch(token):
            token = secrets.token_urlsafe(32)
        if settings.auth_cookie_secure and not _request_is_https(request):
            message = "보안 쿠키 설정을 사용 중입니다. HTTPS 주소로 접속하세요."
            success = False
        options = dict(csrf_token=token, message=message, values=values)
        html = _signup_page(return_to, **options) if signup else _login_page(return_to, success=success, **options)
        response = HTMLResponse(html, status_code=status_code, headers=AUTH_FORM_HEADERS)
        response.set_cookie(
            AUTH_FORM_COOKIE,
            token,
            httponly=True,
            secure=settings.auth_cookie_secure,
            samesite="lax",
            max_age=3600,
            expires=3600,
            path="/",
        )
        return response

    def set_session_cookie(response: Response, raw_token: str) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            raw_token,
            httponly=True,
            secure=settings.auth_cookie_secure,
            samesite="lax",
            max_age=settings.auth_session_hours * 3600,
            expires=settings.auth_session_hours * 3600,
            path="/",
        )

    @app.middleware("http")
    async def authentication_middleware(request: Request, call_next: Any) -> Response:
        if (
            request.url.path == "/api/v1/auth/sso/verify"
            and not settings.sso_allow_http
            and not _request_is_https(request)
        ):
            return error_response(
                request,
                ApiException(
                    426,
                    "SSO_HTTPS_REQUIRED",
                    "SSO 비밀번호 보호를 위해 HTTPS로 접속해 주세요.",
                ),
            )
        if not settings.auth_enabled:
            return await call_next(request)
        context = service.context_from_token(request.cookies.get(SESSION_COOKIE))
        request.state.auth_context = context
        if _public_path(request):
            return await call_next(request)
        api_response = _is_api(request.url.path) and not _xrd_browser_document(request)
        if context is None or context.status != "ACTIVE":
            if api_response:
                return error_response(request, ApiException(401, "AUTHENTICATION_REQUIRED", "로그인이 필요합니다."))
            return RedirectResponse(
                "/login?" + urlencode({"returnTo": safe_return_to(
                    request.url.path + ("?" + request.url.query if request.url.query else "")
                )}),
                status_code=303,
                headers=AUTH_FORM_HEADERS,
            )
        if _admin_path(request.url.path) and not context.is_admin:
            if api_response:
                return error_response(request, ApiException(403, "ADMIN_REQUIRED", "관리자 권한이 필요합니다."))
            return HTMLResponse(_page("접근 거부", '<section class="panel"><h1>접근 권한이 없습니다.</h1><a class="button" href="/account" data-rist-nav="account">회원정보 관리</a></section>'), status_code=403)
        project = project_for_path(request.url.path)
        if project and not context.is_admin and project not in context.projects:
            if api_response:
                return error_response(request, ApiException(403, "PROJECT_ACCESS_DENIED", "관리자에게 프로젝트 접근 권한을 요청하세요."))
            return HTMLResponse(_page("승인 필요", '<section class="panel"><h1>프로젝트 승인이 필요합니다.</h1><p>관리자에게 접근 권한을 요청하세요.</p><a class="button" href="/account" data-rist-nav="account">회원정보 관리</a></section>'), status_code=403)
        return await call_next(request)

    @router.get("/login", response_class=HTMLResponse, include_in_schema=False)
    def login_page(request: Request, returnTo: str = "/", registered: str = "") -> Response:
        context = getattr(request.state, "auth_context", None)
        if context and context.status == "ACTIVE":
            return RedirectResponse(safe_return_to(returnTo), status_code=303, headers=AUTH_FORM_HEADERS)
        message = {
            "PENDING": "가입 신청이 완료되었습니다. 관리자 승인을 기다려 주세요.",
            "ACTIVE": "가입되었습니다. 로그인하세요.",
        }.get(registered, "")
        return form_response(request, return_to=returnTo, message=message, success=bool(message))

    @router.get("/signup", response_class=HTMLResponse, include_in_schema=False)
    def signup_page(request: Request, returnTo: str = "/") -> HTMLResponse:
        return form_response(request, signup=True, return_to=returnTo)

    @router.post("/login", response_class=HTMLResponse, include_in_schema=False)
    @router.post("/signup", response_class=HTMLResponse, include_in_schema=False)
    async def submit_auth_form(request: Request) -> Response:
        signup = request.url.path == "/signup"
        values: dict[str, str] = {}
        return_to = "/"
        try:
            values = await _read_auth_form(request, settings)
            return_to = safe_return_to(values.get("returnTo"))
            if signup:
                payload = SignupRequest.model_validate(values)
                result = await run_in_threadpool(service.signup, payload, request)
                # POST/Redirect/GET prevents a refresh from submitting signup twice.
                return RedirectResponse(
                    "/login?" + urlencode({"registered": result["status"], "returnTo": return_to}),
                    status_code=303,
                    headers=AUTH_FORM_HEADERS,
                )
            payload = LoginRequest.model_validate(values)
            _, raw_token = await run_in_threadpool(service.login, payload, request)
            response = RedirectResponse(return_to, status_code=303, headers=AUTH_FORM_HEADERS)
            set_session_cookie(response, raw_token)
            return response
        except ValidationError as exc:
            message = _auth_form_validation_message(exc, signup=signup)
            status_code = 400
        except ApiException as exc:
            message, status_code = exc.message, exc.status_code
        return form_response(
            request, signup=signup, return_to=return_to, values=values,
            message=message, status_code=status_code,
        )

    @router.get("/account", response_class=HTMLResponse, include_in_schema=False)
    def account_page(request: Request) -> HTMLResponse:
        return HTMLResponse(_account_page(require_context(request), settings))

    @router.post("/account", response_class=HTMLResponse, include_in_schema=False)
    def unsupported_account_form(request: Request) -> HTMLResponse:
        # Failed/disabled JS must not send account/SSO passwords in a GET URL.
        # This fallback deliberately makes no account changes and ignores the body.
        require_context(request)
        return HTMLResponse(
            _page(
                "브라우저 확인 필요",
                '<div class="panel"><h1>브라우저 확인이 필요합니다.</h1>'
                '<p>회원정보·비밀번호 변경과 SSO 인증에는 최신 브라우저와 JavaScript가 필요합니다. '
                '요청한 변경이나 인증은 처리하지 않았습니다.</p>'
                '<a class="button" href="/account">회원정보 관리로 돌아가기</a></div>',
                auth_form=True,
            ),
            status_code=409,
            headers=AUTH_FORM_HEADERS,
        )

    @router.get("/admin/users", response_class=HTMLResponse, include_in_schema=False)
    def admin_page() -> HTMLResponse:
        return HTMLResponse(_admin_page())

    @router.post("/api/v1/auth/signup", tags=["auth"])
    def signup(payload: SignupRequest, request: Request) -> dict[str, Any]:
        return service.signup(payload, request)

    @router.post("/api/v1/auth/login", tags=["auth"])
    def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        context, raw_token = service.login(payload, request)
        set_session_cookie(response, raw_token)
        return {
            "authenticated": True,
            "returnTo": safe_return_to(payload.return_to),
            "user": _context_payload(context, settings),
        }

    @router.post("/api/v1/auth/logout", tags=["auth"])
    def logout(request: Request, response: Response) -> dict[str, bool]:
        context = require_context(request)
        service.revoke_session(context)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"loggedOut": True}

    @router.get("/api/v1/auth/me", tags=["auth"])
    def me(request: Request) -> dict[str, Any]:
        return _context_payload(require_context(request), settings)

    @router.patch("/api/v1/auth/me", tags=["auth"])
    def update_me(
        payload: ProfileUpdateRequest, request: Request
    ) -> dict[str, Any]:
        if request.headers.get("X-Requested-With") != "RIST-Account":
            raise ApiException(403, "CSRF_CHECK_FAILED", "계정 요청을 확인할 수 없습니다.")
        return service.update_profile(require_context(request), payload, request)

    @router.post("/api/v1/auth/password", tags=["auth"])
    def change_password(
        payload: PasswordChangeRequest, request: Request, response: Response
    ) -> dict[str, bool]:
        if request.headers.get("X-Requested-With") != "RIST-Account":
            raise ApiException(403, "CSRF_CHECK_FAILED", "계정 요청을 확인할 수 없습니다.")
        result = service.change_password(require_context(request), payload, request)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return result

    @router.post("/api/v1/auth/sso/reset", tags=["auth"])
    def reset_my_sso(request: Request) -> dict:
        if request.headers.get("X-Requested-With") != "RIST-Account":
            raise ApiException(403, "CSRF_CHECK_FAILED", "계정 요청을 확인할 수 없습니다.")
        context = require_context(request)
        return service.reset_sso(context.user_id, context, request)

    @router.get("/api/v1/auth/admin/sso-policy", tags=["auth"])
    def get_sso_policy(request: Request) -> dict:
        if not require_context(request).is_admin:
            raise ApiException(403, "ADMIN_REQUIRED", "관리자 권한이 필요합니다.")
        return service.get_sso_policy()

    @router.patch("/api/v1/auth/admin/sso-policy", tags=["auth"])
    def update_sso_policy(payload: SsoPolicyUpdate, request: Request) -> dict:
        context = require_context(request)
        if not context.is_admin:
            raise ApiException(403, "ADMIN_REQUIRED", "관리자 권한이 필요합니다.")
        if request.headers.get("X-Requested-With") != "RIST-Admin":
            raise ApiException(403, "CSRF_CHECK_FAILED", "관리 화면 요청을 확인할 수 없습니다.")
        return service.update_sso_policy(payload, context, request)

    @router.post("/api/v1/auth/admin/users/{user_id}/sso/reset", tags=["auth"])
    def reset_member_sso(user_id: str, request: Request) -> dict:
        context = require_context(request)
        if not context.is_admin:
            raise ApiException(403, "ADMIN_REQUIRED", "관리자 권한이 필요합니다.")
        if request.headers.get("X-Requested-With") != "RIST-Admin":
            raise ApiException(403, "CSRF_CHECK_FAILED", "관리 화면 요청을 확인할 수 없습니다.")
        return service.reset_sso(user_id, context, request)

    @router.get("/api/v1/auth/admin/users", tags=["auth"])
    def admin_users(request: Request) -> dict[str, Any]:
        context = require_context(request)
        if not context.is_admin:
            raise ApiException(403, "ADMIN_REQUIRED", "관리자 권한이 필요합니다.")
        items = []
        for user in service.list_users():
            items.append(
                {
                    "userId": user["user_id"],
                    "loginId": user["login_id"],
                    "email": user["email"],
                    "displayName": user["display_name"],
                    "status": user["status"],
                    "projects": user["projects"],
                    "roles": user["roles"],
                    "sso": user["sso"],
                    "lastLoginAt": user["last_login_at"],
                    "createdAt": user["created_at"],
                    "updatedAt": user["updated_at"],
                }
            )
        return {"items": items}

    @router.patch("/api/v1/auth/admin/users/{user_id}", tags=["auth"])
    def update_admin_user(
        user_id: str, payload: AdminUserUpdate, request: Request
    ) -> dict[str, Any]:
        context = require_context(request)
        if not context.is_admin:
            raise ApiException(403, "ADMIN_REQUIRED", "관리자 권한이 필요합니다.")
        if request.headers.get("X-Requested-With") != "RIST-Admin":
            raise ApiException(403, "CSRF_CHECK_FAILED", "관리 화면 요청을 확인할 수 없습니다.")
        return service.update_user(user_id, payload, context, request)

    @router.post("/api/v1/auth/sso/verify", tags=["auth"])
    def sso_verify(
        payload: PoscoSsoVerifyRequest,
        request: Request,
    ) -> dict[str, Any]:
        if not settings.sso_allow_http and not _request_is_https(request):
            raise ApiException(
                426,
                "SSO_HTTPS_REQUIRED",
                "SSO 비밀번호 보호를 위해 HTTPS로 접속해 주세요.",
            )
        if request.headers.get("X-Requested-With") != "RIST-Account":
            raise ApiException(
                403,
                "CSRF_CHECK_FAILED",
                "계정 요청을 확인할 수 없습니다.",
            )
        return service.verify_posco_sso(require_context(request), payload, request)

    @router.get("/auth/sso/start", include_in_schema=False)
    def sso_start(request: Request, returnTo: str = "/account") -> RedirectResponse:
        context = require_context(request)
        return RedirectResponse(service.start_sso(context, returnTo), status_code=303)

    @router.get("/auth/sso/callback", include_in_schema=False)
    def sso_callback(request: Request, state: str = "", code: str = "", error: str = "") -> RedirectResponse:
        if error:
            raise ApiException(401, "SSO_AUTH_CANCELLED", "SSO 인증이 취소되었거나 실패했습니다.")
        if not state or not code:
            raise ApiException(400, "SSO_CALLBACK_INVALID", "SSO 인증 응답이 올바르지 않습니다.")
        return RedirectResponse(service.finish_sso(state, code, request), status_code=303)

    app.include_router(router)
