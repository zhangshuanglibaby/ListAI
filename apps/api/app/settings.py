"""会话接口的运行配置。

admin 凭据、允许的写操作来源与会话有效期全部来自服务端环境变量；
本模块不读取、不记录任何密钥明文。
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from urllib.parse import urlsplit

from .security import derive_csrf_key

ADMIN_USERNAME_ENV = "LISTAI_ADMIN_USERNAME"
ADMIN_SALT_ENV = "LISTAI_ADMIN_PASSWORD_SALT"
ADMIN_HASH_ENV = "LISTAI_ADMIN_PASSWORD_HASH"
ALLOWED_ORIGIN_ENV = "LISTAI_ALLOWED_ORIGIN"
SESSION_TTL_ENV = "LISTAI_SESSION_TTL_SECONDS"
LOGIN_WINDOW_ENV = "LISTAI_LOGIN_FAILURE_WINDOW_SECONDS"

DEFAULT_SESSION_TTL_SECONDS = 8 * 60 * 60
DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60

# 未注入凭据时登录必然失败，此时使用进程内随机密钥即可。
_PROCESS_CSRF_KEY = secrets.token_bytes(32)


@dataclass(frozen=True)
class AdminCredentials:
    """服务端注入的唯一 admin 凭据。"""

    username: str
    salt: str
    password_hash: str


def load_admin_credentials() -> AdminCredentials | None:
    """读取注入的凭据；任一项缺失时视为未配置，登录一律按失败处理。"""
    username = os.environ.get(ADMIN_USERNAME_ENV, "").strip()
    salt = os.environ.get(ADMIN_SALT_ENV, "").strip()
    password_hash = os.environ.get(ADMIN_HASH_ENV, "").strip().lower()
    if not (username and salt and password_hash):
        return None
    return AdminCredentials(username=username, salt=salt, password_hash=password_hash)


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def session_ttl_seconds() -> int:
    return _positive_int(SESSION_TTL_ENV, DEFAULT_SESSION_TTL_SECONDS)


def login_failure_window_seconds() -> int:
    return _positive_int(LOGIN_WINDOW_ENV, DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS)


def normalize_origin(value: str | None) -> str:
    """把来源规范化为 scheme://host[:port]；无法解析时返回空串。"""
    candidate = (value or "").strip()
    if not candidate:
        return ""
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return ""
    if not parsed.scheme or not parsed.netloc:
        return candidate.rstrip("/").lower()
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    default_port = 443 if scheme == "https" else 80
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    return f"{scheme}://{netloc}"


def allowed_origins() -> tuple[str, ...]:
    """LISTAI_ALLOWED_ORIGIN 支持逗号分隔的多个来源。"""
    raw = os.environ.get(ALLOWED_ORIGIN_ENV, "")
    normalized = [normalize_origin(item) for item in raw.split(",")]
    return tuple(item for item in normalized if item)


def origin_allowed(origin: str | None, fallback_origin: str) -> bool:
    """校验写操作来源。

    已配置允许列表时必须命中列表；未配置时退化为只接受应用自身来源，
    任何情况下缺失 Origin 都视为不通过。
    """
    normalized = normalize_origin(origin)
    if not normalized:
        return False
    configured = allowed_origins()
    if configured:
        return normalized in configured
    return normalized == normalize_origin(fallback_origin)


def csrf_key() -> bytes:
    """CSRF 派生密钥：跟随注入的凭据，保证重启后会话仍可校验。"""
    credentials = load_admin_credentials()
    if credentials is None:
        return _PROCESS_CSRF_KEY
    material = (
        f"{credentials.username}:{credentials.salt}:{credentials.password_hash}"
    )
    return derive_csrf_key(material)
