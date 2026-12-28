"""会话持久化：表 sessions 只保存会话令牌摘要，不保存原始令牌。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.engine import Engine

from .db import create_database_engine

SESSION_TABLE = "sessions"


class SessionStoreError(RuntimeError):
    """会话存储不可用；调用方应返回通用错误，不泄漏细节。"""


@dataclass(frozen=True)
class SessionRecord:
    """有效会话（未撤销且未过期）。"""

    token_digest: str
    username: str
    expires_at: datetime


def _engine() -> Engine:
    return create_database_engine()


def create_session(token_digest: str, username: str, ttl_seconds: int) -> SessionRecord:
    """写入一条会话摘要记录。"""
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
    engine = _engine()
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO sessions (token_digest, username, expires_at) "
                    "VALUES (:token_digest, :username, :expires_at)"
                ),
                {
                    "token_digest": token_digest,
                    "username": username,
                    "expires_at": expires_at,
                },
            )
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise SessionStoreError("session storage unavailable") from exc
    finally:
        engine.dispose()
    return SessionRecord(
        token_digest=token_digest, username=username, expires_at=expires_at
    )


def load_session(token_digest: str) -> SessionRecord | None:
    """读取有效会话；不存在、已撤销或已过期都返回 None。"""
    engine = _engine()
    try:
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT token_digest, username, expires_at FROM sessions "
                    "WHERE token_digest = :token_digest "
                    "AND revoked_at IS NULL AND expires_at > now()"
                ),
                {"token_digest": token_digest},
            ).first()
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise SessionStoreError("session storage unavailable") from exc
    finally:
        engine.dispose()
    if row is None:
        return None
    return SessionRecord(token_digest=row[0], username=row[1], expires_at=row[2])


def revoke_session(token_digest: str) -> bool:
    """撤销会话；重复撤销返回 False，旧 Cookie 随即失效。"""
    engine = _engine()
    try:
        with engine.begin() as connection:
            result = connection.execute(
                text(
                    "UPDATE sessions SET revoked_at = now() "
                    "WHERE token_digest = :token_digest AND revoked_at IS NULL"
                ),
                {"token_digest": token_digest},
            )
            revoked = bool(result.rowcount and result.rowcount > 0)
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise SessionStoreError("session storage unavailable") from exc
    finally:
        engine.dispose()
    return revoked
