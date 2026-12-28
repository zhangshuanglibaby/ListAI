"""工作台范围、演示实例与幂等记录的持久化（任务 03）。

- 普通范围固定为 ``normal``，不保存任何样例，也不允许被重置；
- 每个演示实例拥有独立的 ``scope_id``，样例清单与范围数据都按范围隔离；
- 幂等记录保存首次响应的状态码与响应体，重放时原样返回；
- 表结构与迁移 ``0003_workspace_scopes`` 一致；缺失时按需补建，
  避免尚未执行迁移的部署直接失败。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.workspace")

NORMAL_SCOPE_ID = "normal"
NORMAL_SCOPE_NAME = "普通范围"
NORMAL_SCOPE_KIND = "normal"
DEMO_SCOPE_KIND = "demo"

PRIVATE_DATA_DIR_ENV = "LISTAI_PRIVATE_DATA_DIR"
DEFAULT_PRIVATE_DATA_DIR = "/data/private"

# 演示实例的本地样例清单：只是导入任务的输入样例，不写入任何已审批商品。
SAMPLE_FILE_NAMES: tuple[str, ...] = (
    "supplier-quote-backpack.csv",
    "supplier-quote-tote.csv",
    "product-notes.md",
)

SAMPLE_FILE_CONTENTS: dict[str, str] = {
    "supplier-quote-backpack.csv": (
        "sku,name_cn,unit_price_cny,moq\n"
        "BP-001,双肩背包 20L,58.00,100\n"
        "BP-002,双肩背包 30L,72.50,80\n"
    ),
    "supplier-quote-tote.csv": (
        "sku,name_cn,unit_price_cny,moq\n"
        "TT-001,帆布托特包,23.00,200\n"
    ),
    "product-notes.md": (
        "# 演示样例说明\n\n"
        "这些文件只作为导入任务的输入样例，不包含任何已审批商品、刊登或价格结论。\n"
    ),
}

# 工作台固定八个模块；任务 03 只启用工作台与设置，其余标明未启用。
MODULES: tuple[dict[str, Any], ...] = (
    {
        "key": "workspace",
        "name": "工作台",
        "enabled": True,
        "description": "当前范围、待办与演示实例管理",
    },
    {
        "key": "products",
        "name": "商品",
        "enabled": False,
        "description": "商品与 SKU 管理（未启用）",
    },
    {
        "key": "ai",
        "name": "模型与助手",
        "enabled": False,
        "description": "模型模式与助手能力（未启用）",
    },
    {
        "key": "review",
        "name": "审核",
        "enabled": False,
        "description": "证据与事实审核（未启用）",
    },
    {
        "key": "listings",
        "name": "刊登",
        "enabled": False,
        "description": "刊登草稿与本地预览（未启用）",
    },
    {
        "key": "knowledge",
        "name": "知识库",
        "enabled": False,
        "description": "知识文档与检索（未启用）",
    },
    {
        "key": "lab",
        "name": "评测实验室",
        "enabled": False,
        "description": "评测运行与对比（未启用）",
    },
    {
        "key": "settings",
        "name": "设置",
        "enabled": True,
        "description": "模拟站点、模型模式与规则来源",
    },
)

# 影响范围计数字段；任务 03 之前的数据类别固定为 0，不虚构数量。
IMPACT_FIELDS: tuple[str, ...] = (
    "sample_files",
    "imports",
    "products",
    "approved_products",
    "reviews",
    "listings",
    "evaluations",
)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS demo_instances (
        demo_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        reset_count INTEGER NOT NULL DEFAULT 0,
        last_reset_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS demo_samples (
        id BIGSERIAL PRIMARY KEY,
        scope_id TEXT NOT NULL,
        file_name TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, file_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_records (
        id BIGSERIAL PRIMARY KEY,
        namespace TEXT NOT NULL,
        idem_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        status_code INTEGER NOT NULL,
        response_body TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (namespace, idem_key)
    )
    """,
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class WorkspaceStoreError(RuntimeError):
    """工作台存储不可用；调用方应返回通用错误，不泄漏细节。"""


@dataclass(frozen=True)
class ScopeRecord:
    """一个数据范围：普通范围或某个演示实例的独立范围。"""

    scope_id: str
    kind: str
    name: str
    demo_id: str | None = None


@dataclass(frozen=True)
class DemoRecord:
    """新建演示实例的摘要。"""

    demo_id: str
    scope_id: str
    name: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class IdempotencyRecord:
    """首次请求保存的响应摘要。"""

    fingerprint: str
    status_code: int
    body: dict[str, Any]


def modules_payload() -> list[dict[str, Any]]:
    """返回模块清单的副本，避免调用方修改模块定义。"""
    return [dict(item) for item in MODULES]


def normal_scope() -> ScopeRecord:
    return ScopeRecord(
        scope_id=NORMAL_SCOPE_ID,
        kind=NORMAL_SCOPE_KIND,
        name=NORMAL_SCOPE_NAME,
        demo_id=None,
    )


def _private_root() -> Path:
    return Path(os.environ.get(PRIVATE_DATA_DIR_ENV) or DEFAULT_PRIVATE_DATA_DIR)


def _sample_directory(scope_id: str) -> Path:
    return _private_root() / "demo" / scope_id


def _prepare_schema() -> None:
    """按需补建表结构；每个进程只执行一次，失败时不缓存成功状态。"""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        engine = create_database_engine()
        try:
            with engine.begin() as connection:
                for statement in SCHEMA_STATEMENTS:
                    connection.execute(text(statement))
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise WorkspaceStoreError("workspace storage unavailable") from exc
        finally:
            engine.dispose()
        _SCHEMA_READY = True


@contextmanager
def _connection(*, write: bool) -> Iterator[Any]:
    _prepare_schema()
    engine = create_database_engine()
    try:
        if write:
            with engine.begin() as connection:
                yield connection
        else:
            with engine.connect() as connection:
                yield connection
    except WorkspaceStoreError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise WorkspaceStoreError("workspace storage unavailable") from exc
    finally:
        engine.dispose()


def _materialize_samples(scope_id: str) -> None:
    """把样例清单写入本地私有目录；目录不可写时只保留清单，不阻断创建。"""
    target = _sample_directory(scope_id)
    try:
        target.mkdir(parents=True, exist_ok=True)
        for file_name in SAMPLE_FILE_NAMES:
            (target / file_name).write_text(
                SAMPLE_FILE_CONTENTS[file_name], encoding="utf-8"
            )
    except OSError as exc:
        LOGGER.warning(
            "demo sample files were not materialized (reason=%s)", type(exc).__name__
        )


def _remove_sample_files(scope_id: str) -> None:
    try:
        shutil.rmtree(_sample_directory(scope_id), ignore_errors=True)
    except OSError as exc:  # pragma: no cover - rmtree 已忽略大部分错误
        LOGGER.warning(
            "demo sample files were not removed (reason=%s)", type(exc).__name__
        )


def resolve_scope(scope_id: str | None) -> ScopeRecord | None:
    """解析范围；空值与普通范围标识都返回普通范围，未知范围返回 None。"""
    candidate = (scope_id or "").strip()
    if not candidate or candidate == NORMAL_SCOPE_ID:
        return normal_scope()
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                "SELECT demo_id, scope_id, name FROM demo_instances "
                "WHERE scope_id = :scope_id"
            ),
            {"scope_id": candidate},
        ).first()
    if row is None:
        return None
    return ScopeRecord(
        scope_id=row[1], kind=DEMO_SCOPE_KIND, name=row[2], demo_id=row[0]
    )


def get_demo(demo_id: str) -> ScopeRecord | None:
    """按演示实例标识读取实例；不存在返回 None。"""
    candidate = (demo_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                "SELECT demo_id, scope_id, name FROM demo_instances "
                "WHERE demo_id = :demo_id"
            ),
            {"demo_id": candidate},
        ).first()
    if row is None:
        return None
    return ScopeRecord(
        scope_id=row[1], kind=DEMO_SCOPE_KIND, name=row[2], demo_id=row[0]
    )


def list_scopes() -> list[ScopeRecord]:
    """普通范围在前，其余按创建顺序返回演示实例范围。"""
    with _connection(write=False) as connection:
        rows = connection.execute(
            text(
                "SELECT demo_id, scope_id, name FROM demo_instances "
                "ORDER BY created_at, demo_id"
            )
        ).all()
    demos = [
        ScopeRecord(scope_id=row[1], kind=DEMO_SCOPE_KIND, name=row[2], demo_id=row[0])
        for row in rows
    ]
    return [normal_scope(), *demos]


def create_demo(name: str) -> DemoRecord:
    """创建带独立范围标识的演示实例，并登记本地样例清单。"""
    demo_id = f"demo-{uuid.uuid4().hex[:16]}"
    scope_id = f"scope-{uuid.uuid4().hex[:16]}"
    files = tuple(SAMPLE_FILE_NAMES)
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO demo_instances (demo_id, scope_id, name) "
                "VALUES (:demo_id, :scope_id, :name)"
            ),
            {"demo_id": demo_id, "scope_id": scope_id, "name": name},
        )
        for file_name in files:
            connection.execute(
                text(
                    "INSERT INTO demo_samples (scope_id, file_name, rel_path) "
                    "VALUES (:scope_id, :file_name, :rel_path)"
                ),
                {
                    "scope_id": scope_id,
                    "file_name": file_name,
                    "rel_path": f"demo/{scope_id}/{file_name}",
                },
            )
    _materialize_samples(scope_id)
    return DemoRecord(demo_id=demo_id, scope_id=scope_id, name=name, files=files)


def list_samples(scope_id: str) -> list[str]:
    """返回该范围的本地样例清单；普通范围恒为空。"""
    if (scope_id or "").strip() == NORMAL_SCOPE_ID:
        return []
    with _connection(write=False) as connection:
        rows = connection.execute(
            text(
                "SELECT file_name FROM demo_samples WHERE scope_id = :scope_id "
                "ORDER BY id"
            ),
            {"scope_id": scope_id},
        ).all()
    return [row[0] for row in rows]


def count_scope_data(scope_id: str) -> dict[str, int]:
    """统计该范围内将被清理的数据量（不执行任何清理）。"""
    impact = {field: 0 for field in IMPACT_FIELDS}
    if (scope_id or "").strip() == NORMAL_SCOPE_ID:
        return impact
    with _connection(write=False) as connection:
        total = connection.execute(
            text("SELECT count(*) FROM demo_samples WHERE scope_id = :scope_id"),
            {"scope_id": scope_id},
        ).scalar()
    impact["sample_files"] = int(total or 0)
    return impact


def reset_scope(scope_id: str) -> dict[str, int]:
    """只清空该演示实例范围内的数据，实例本身保留。"""
    candidate = (scope_id or "").strip()
    if not candidate or candidate == NORMAL_SCOPE_ID:
        raise ValueError("normal scope cannot be reset")
    impact = count_scope_data(candidate)
    with _connection(write=True) as connection:
        connection.execute(
            text("DELETE FROM demo_samples WHERE scope_id = :scope_id"),
            {"scope_id": candidate},
        )
        connection.execute(
            text(
                "UPDATE demo_instances "
                "SET reset_count = reset_count + 1, last_reset_at = now() "
                "WHERE scope_id = :scope_id"
            ),
            {"scope_id": candidate},
        )
    _remove_sample_files(candidate)
    return impact


def load_idempotency(namespace: str, idem_key: str) -> IdempotencyRecord | None:
    """读取已保存的响应摘要；不存在返回 None。"""
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                "SELECT request_fingerprint, status_code, response_body "
                "FROM idempotency_records "
                "WHERE namespace = :namespace AND idem_key = :idem_key"
            ),
            {"namespace": namespace, "idem_key": idem_key},
        ).first()
    if row is None:
        return None
    try:
        body = json.loads(row[2])
    except (TypeError, ValueError) as exc:
        raise WorkspaceStoreError("workspace storage unavailable") from exc
    if not isinstance(body, dict):
        raise WorkspaceStoreError("workspace storage unavailable")
    return IdempotencyRecord(
        fingerprint=row[0], status_code=int(row[1]), body=body
    )


def save_idempotency(
    namespace: str,
    idem_key: str,
    fingerprint: str,
    status_code: int,
    body: dict[str, Any],
) -> IdempotencyRecord:
    """保存首次响应摘要；同键并发写入时保留先写入的记录。"""
    payload = json.dumps(body, ensure_ascii=False, sort_keys=True)
    with _connection(write=True) as connection:
        connection.execute(
            text(
                "INSERT INTO idempotency_records "
                "(namespace, idem_key, request_fingerprint, status_code, response_body) "
                "VALUES (:namespace, :idem_key, :fingerprint, :status_code, :response_body) "
                "ON CONFLICT (namespace, idem_key) DO NOTHING"
            ),
            {
                "namespace": namespace,
                "idem_key": idem_key,
                "fingerprint": fingerprint,
                "status_code": status_code,
                "response_body": payload,
            },
        )
    stored = load_idempotency(namespace, idem_key)
    if stored is None:
        raise WorkspaceStoreError("workspace storage unavailable")
    return stored
