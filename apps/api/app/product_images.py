# -*- coding: utf-8 -*-
"""商品图片关联持久化（任务 10）。

- 关联记录的身份是服务端生成的 ``image_id``；同一素材可以分别关联到商品或多个规格，
  各自产生一条记录，移除其中一条不影响其他关联与原图本身；
- 关联只登记"素材与规格的关系"：不新增规格、不改写任何商品事实，
  关键参数无法从图片辨认时保持未知；
- 记录同时给出 ``asset_id`` 与 ``is_thumbnail``，缩略图与原始素材分别标识；
  缩略图不得替代原始素材，原图始终按身份从受控内容流读取；
- 重复与分辨率问题只作为警告随记录保存，不因此拒绝关联；
- 读取、写入与删除都限定在请求的数据范围内，跨范围一律查不到。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import text

from .db import create_database_engine

LOGGER = logging.getLogger("listai.product_images")

TARGET_PRODUCT = "product"
TARGET_SKU = "sku"
VALID_TARGET_TYPES: tuple[str, ...] = (TARGET_PRODUCT, TARGET_SKU)

PURPOSE_MAIN = "main"
PURPOSE_DETAIL = "detail"
PURPOSE_SIZE_CHART = "size_chart"
VALID_PURPOSES: tuple[str, ...] = (PURPOSE_MAIN, PURPOSE_DETAIL, PURPOSE_SIZE_CHART)

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_ORIGINAL_FILENAME_LENGTH = 255

SELECT_COLUMNS = (
    "image_id, scope_id, product_id, target_type, sku_id, asset_id, purpose, "
    "digest, mime_type, original_filename, width, height, is_thumbnail, "
    "warnings_json, created_at"
)

# 与迁移 0011_product_images 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS product_images (
        image_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        target_type TEXT NOT NULL CHECK (target_type IN ('product', 'sku')),
        sku_id TEXT,
        asset_id TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK (purpose IN ('main', 'detail', 'size_chart')),
        digest TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        original_filename TEXT NOT NULL,
        width INTEGER NOT NULL DEFAULT 0 CHECK (width >= 0),
        height INTEGER NOT NULL DEFAULT 0 CHECK (height >= 0),
        is_thumbnail BOOLEAN NOT NULL DEFAULT FALSE,
        warnings_json TEXT NOT NULL DEFAULT '[]',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CHECK (
            (target_type = 'sku' AND sku_id IS NOT NULL)
            OR (target_type = 'product' AND sku_id IS NULL)
        )
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_product_images_product_created "
    "ON product_images (product_id, created_at, image_id)",
    "CREATE INDEX IF NOT EXISTS ix_product_images_scope_created "
    "ON product_images (scope_id, created_at, image_id)",
    "CREATE INDEX IF NOT EXISTS ix_product_images_asset "
    "ON product_images (scope_id, asset_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ImageStoreError(RuntimeError):
    """图片关联存储不可用；调用方应返回通用错误，不泄漏细节。"""


class InvalidCursorError(ValueError):
    """分页游标无法解析；调用方应返回参数错误。"""


@dataclass(frozen=True)
class ImageRecord:
    """一条图片关联；身份是 image_id，素材身份是 asset_id。"""

    image_id: str
    scope_id: str
    product_id: str
    target_type: str
    sku_id: str | None
    asset_id: str
    purpose: str
    digest: str
    mime_type: str
    original_filename: str
    width: int
    height: int
    is_thumbnail: bool
    warnings: tuple[dict[str, str], ...]
    created_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "image_id": self.image_id,
            "product_id": self.product_id,
            "target_type": self.target_type,
            "sku_id": self.sku_id,
            "asset_id": self.asset_id,
            "purpose": self.purpose,
            "digest": self.digest,
            "mime_type": self.mime_type,
            "original_filename": self.original_filename,
            "width": int(self.width),
            "height": int(self.height),
            "is_thumbnail": bool(self.is_thumbnail),
            "scope_id": self.scope_id,
            "created_at": _iso_utc(self.created_at),
            "warnings": [dict(item) for item in self.warnings],
        }


def _iso_utc(value: datetime) -> str:
    """统一输出 UTC ISO 8601 时间戳。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _normalize_warnings(raw: Any) -> tuple[dict[str, str], ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    items: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        message = item.get("message")
        if not isinstance(code, str) or not code:
            continue
        if not isinstance(message, str) or not message:
            continue
        items.append({"code": code, "message": message})
    return tuple(items)


def _row_to_record(row: Any) -> ImageRecord:
    try:
        warnings = _normalize_warnings(json.loads(row[13]))
    except (TypeError, ValueError) as exc:
        raise ImageStoreError("image storage unavailable") from exc
    return ImageRecord(
        image_id=row[0],
        scope_id=row[1],
        product_id=row[2],
        target_type=row[3],
        sku_id=row[4],
        asset_id=row[5],
        purpose=row[6],
        digest=row[7],
        mime_type=row[8],
        original_filename=row[9],
        width=int(row[10]),
        height=int(row[11]),
        is_thumbnail=bool(row[12]),
        warnings=warnings,
        created_at=row[14],
    )


def generate_image_id() -> str:
    """服务端生成的不可猜测身份。"""
    return f"img-{uuid.uuid4().hex[:16]}"


def encode_cursor(record: ImageRecord) -> str:
    """把排序位置编码为不透明的游标。"""
    payload = json.dumps(
        {"created_at": _iso_utc(record.created_at), "image_id": record.image_id},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    return encoded.rstrip("=")


def decode_cursor(raw: str) -> tuple[datetime, str]:
    """解析游标；无法解析时抛出 InvalidCursorError。"""
    candidate = (raw or "").strip()
    if not candidate:
        raise InvalidCursorError("empty cursor")
    padding = "=" * (-len(candidate) % 4)
    try:
        decoded = base64.urlsafe_b64decode(candidate + padding).decode("utf-8")
        data = json.loads(decoded)
        created_at = datetime.fromisoformat(str(data["created_at"]))
        image_id = str(data["image_id"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if not image_id:
        raise InvalidCursorError("invalid cursor")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc), image_id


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
            raise ImageStoreError("image storage unavailable") from exc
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
    except (ImageStoreError, InvalidCursorError):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise ImageStoreError("image storage unavailable") from exc
    finally:
        engine.dispose()


class DatabaseImageBackend:
    """基于 PostgreSQL 的图片关联后端。"""

    def insert(self, record: ImageRecord) -> ImageRecord:
        with _connection(write=True) as connection:
            row = connection.execute(
                text(
                    "INSERT INTO product_images (image_id, scope_id, product_id, "
                    "target_type, sku_id, asset_id, purpose, digest, mime_type, "
                    "original_filename, width, height, is_thumbnail, warnings_json, "
                    "created_at) VALUES (:image_id, :scope_id, :product_id, "
                    ":target_type, :sku_id, :asset_id, :purpose, :digest, :mime_type, "
                    ":original_filename, :width, :height, :is_thumbnail, "
                    ":warnings_json, :created_at) "
                    f"RETURNING {SELECT_COLUMNS}"
                ),
                {
                    "image_id": record.image_id,
                    "scope_id": record.scope_id,
                    "product_id": record.product_id,
                    "target_type": record.target_type,
                    "sku_id": record.sku_id,
                    "asset_id": record.asset_id,
                    "purpose": record.purpose,
                    "digest": record.digest,
                    "mime_type": record.mime_type,
                    "original_filename": record.original_filename,
                    "width": int(record.width),
                    "height": int(record.height),
                    "is_thumbnail": bool(record.is_thumbnail),
                    "warnings_json": json.dumps(
                        [dict(item) for item in record.warnings], ensure_ascii=False
                    ),
                    "created_at": record.created_at,
                },
            ).first()
        if row is None:
            raise ImageStoreError("image storage unavailable")
        return _row_to_record(row)

    def get(self, scope_id: str, image_id: str) -> ImageRecord | None:
        with _connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {SELECT_COLUMNS} FROM product_images "
                    "WHERE image_id = :image_id AND scope_id = :scope_id"
                ),
                {"image_id": image_id, "scope_id": scope_id},
            ).first()
        if row is None:
            return None
        return _row_to_record(row)

    def list(
        self,
        scope_id: str,
        product_id: str,
        target_type: str | None = None,
        sku_id: str | None = None,
        purpose: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> tuple[list[ImageRecord], str | None]:
        clauses = ["scope_id = :scope_id", "product_id = :product_id"]
        params: dict[str, Any] = {
            "scope_id": scope_id,
            "product_id": product_id,
            "row_limit": int(limit) + 1,
        }
        if target_type:
            clauses.append("target_type = :target_type")
            params["target_type"] = target_type
        if sku_id:
            clauses.append("sku_id = :sku_id")
            params["sku_id"] = sku_id
        if purpose:
            clauses.append("purpose = :purpose")
            params["purpose"] = purpose
        if cursor:
            cursor_created_at, cursor_image_id = decode_cursor(cursor)
            clauses.append(
                "(created_at, image_id) > (:cursor_created_at, :cursor_image_id)"
            )
            params["cursor_created_at"] = cursor_created_at
            params["cursor_image_id"] = cursor_image_id

        statement = (
            f"SELECT {SELECT_COLUMNS} FROM product_images WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at, image_id LIMIT :row_limit"
        )
        with _connection(write=False) as connection:
            rows = connection.execute(text(statement), params).all()

        records = [_row_to_record(row) for row in rows]
        has_more = len(records) > int(limit)
        page = records[: int(limit)]
        next_cursor = encode_cursor(page[-1]) if has_more and page else None
        return page, next_cursor

    def delete(self, scope_id: str, image_id: str) -> bool:
        """只删除这一条关联记录；素材与其他关联都不受影响。"""
        with _connection(write=True) as connection:
            row = connection.execute(
                text(
                    "DELETE FROM product_images "
                    "WHERE image_id = :image_id AND scope_id = :scope_id "
                    "RETURNING image_id"
                ),
                {"image_id": image_id, "scope_id": scope_id},
            ).first()
        return row is not None

    def delete_for_product(self, scope_id: str, product_id: str) -> int:
        """删除该商品下的全部关联记录；素材本身不受影响。"""
        with _connection(write=True) as connection:
            rows = connection.execute(
                text(
                    "DELETE FROM product_images WHERE scope_id = :scope_id "
                    "AND product_id = :product_id RETURNING image_id"
                ),
                {"scope_id": scope_id, "product_id": product_id},
            ).all()
        return len(rows)

    def digest_exists(self, scope_id: str, product_id: str, digest: str) -> bool:
        with _connection(write=False) as connection:
            row = connection.execute(
                text(
                    "SELECT 1 FROM product_images WHERE scope_id = :scope_id "
                    "AND product_id = :product_id AND digest = :digest LIMIT 1"
                ),
                {
                    "scope_id": scope_id,
                    "product_id": product_id,
                    "digest": digest,
                },
            ).first()
        return row is not None

    def count_asset_links(self, scope_id: str, asset_id: str) -> int:
        with _connection(write=False) as connection:
            total = connection.execute(
                text(
                    "SELECT count(*) FROM product_images "
                    "WHERE scope_id = :scope_id AND asset_id = :asset_id"
                ),
                {"scope_id": scope_id, "asset_id": asset_id},
            ).scalar()
        return int(total or 0)


_DEFAULT_BACKEND: Any = DatabaseImageBackend()
_BACKEND: Any | None = None


def use_backend(backend: Any | None) -> None:
    """替换持久化后端；传入 None 恢复数据库实现（契约测试使用内存替身）。"""
    global _BACKEND
    _BACKEND = backend


def _backend() -> Any:
    return _BACKEND if _BACKEND is not None else _DEFAULT_BACKEND


# --- 业务操作 ---------------------------------------------------------


def create_image_link(
    scope_id: str,
    product_id: str,
    target_type: str,
    sku_id: str | None,
    asset_id: str,
    purpose: str,
    digest: str,
    mime_type: str,
    original_filename: str,
    width: int,
    height: int,
    warnings: list[dict[str, str]] | tuple[dict[str, str], ...],
    is_thumbnail: bool = False,
) -> ImageRecord:
    """写入一条关联记录；不修改任何规格，也不改动素材本身。"""
    record = ImageRecord(
        image_id=generate_image_id(),
        scope_id=scope_id,
        product_id=product_id,
        target_type=target_type,
        sku_id=sku_id,
        asset_id=asset_id,
        purpose=purpose,
        digest=digest,
        mime_type=mime_type,
        original_filename=(original_filename or "")[:MAX_ORIGINAL_FILENAME_LENGTH],
        width=max(0, int(width)),
        height=max(0, int(height)),
        is_thumbnail=bool(is_thumbnail),
        warnings=_normalize_warnings(list(warnings)),
        created_at=datetime.now(timezone.utc),
    )
    return _backend().insert(record)


def get_image(scope_id: str, image_id: Any) -> ImageRecord | None:
    """按身份与范围读取；非法标识、跨范围或不存在都返回 None。"""
    candidate = image_id.strip() if isinstance(image_id, str) else ""
    if not candidate:
        return None
    return _backend().get(scope_id, candidate)


def list_images(
    scope_id: str,
    product_id: str,
    target_type: str | None = None,
    sku_id: str | None = None,
    purpose: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> tuple[list[ImageRecord], str | None]:
    """按范围与商品分页列出关联记录；没有任何关联时返回空列表。"""
    return _backend().list(
        scope_id,
        product_id,
        target_type,
        sku_id,
        purpose,
        cursor,
        limit,
    )


def delete_image(scope_id: str, image_id: Any) -> bool:
    """移除一条关联记录；不存在或不属于该范围时返回 False。"""
    candidate = image_id.strip() if isinstance(image_id, str) else ""
    if not candidate:
        return False
    return bool(_backend().delete(scope_id, candidate))


def product_has_digest(scope_id: str, product_id: str, digest: str) -> bool:
    """同一商品内是否已关联内容相同的图片。"""
    if not digest:
        return False
    return bool(_backend().digest_exists(scope_id, product_id, digest))


def count_asset_links(scope_id: str, asset_id: str) -> int:
    """该范围内仍指向同一素材的关联条数。"""
    if not asset_id:
        return 0
    return int(_backend().count_asset_links(scope_id, asset_id))


def delete_product_images(scope_id: str, product_id: str) -> int:
    """删除某商品下的全部图片关联；只用于导入确认的逐款回滚。

    只删关联记录，不删除素材本身；调用方负责重新同步素材引用状态。
    """
    candidate = (product_id or "").strip()
    if not candidate:
        return 0
    return int(_backend().delete_for_product(scope_id, candidate))
