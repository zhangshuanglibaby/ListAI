"""背包属性模板与属性草稿（任务 07）。

- 模板版本化：字段定义类型、允许单位、枚举、口径、必填性与适用层级；
- 校验只产生草稿，不生成任何已确认事实，也不改变商品档案状态；
- 缺失必填项或缺失单位时保留原始输入并标为 INCOMPLETE，不填零、不猜测单位；
- 非法值整单拒绝，field_errors 准确定位到字段；
- 草稿按自身创建时的模板版本原样保存，切换模板版本不会重解释历史输入。
"""

from __future__ import annotations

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

LOGGER = logging.getLogger("listai.attributes")

TEMPLATE_ID = "backpack"
CURRENT_TEMPLATE_VERSION = "backpack-v1"
KNOWN_TEMPLATE_VERSIONS: tuple[str, ...] = ("backpack-v1", "backpack-v2")

COMPLETE_STATUS = "COMPLETE"
INCOMPLETE_STATUS = "INCOMPLETE"

INVALID_TYPE_CODE = "INVALID_TYPE"
INVALID_UNIT_CODE = "INVALID_UNIT"
INVALID_ENUM_CODE = "INVALID_ENUM"
OUT_OF_RANGE_CODE = "OUT_OF_RANGE"
UNKNOWN_ATTRIBUTE_CODE = "UNKNOWN_ATTRIBUTE"

# 十进制属性允许范围：重量与容量必须为正数，且有上限，零与负数不视为有效值。
MIN_DECIMAL_VALUE = 0.0
MAX_DECIMAL_VALUE = 100_000.0

# 模板内容钉死：fabric_type 与 fiber_content 为两个独立属性；
# net_weight（NET）与 package_weight（PACKAGED）按各自口径分列，不合并、不互相覆盖。
TEMPLATE_FIELDS: tuple[dict[str, Any], ...] = (
    {
        "attribute_code": "fabric_type",
        "value_type": "enum",
        "allowed_units": [],
        "enum_values": ["牛津布", "高密度牛津布", "尼龙", "帆布"],
        "required": True,
        "applicable_level": "product",
        "definition": "FABRIC_TYPE",
    },
    {
        "attribute_code": "fiber_content",
        "value_type": "enum",
        "allowed_units": [],
        "enum_values": ["聚酯纤维", "尼龙纤维", "棉"],
        "required": True,
        "applicable_level": "product",
        "definition": "FIBER_CONTENT",
    },
    {
        "attribute_code": "net_weight",
        "value_type": "decimal",
        "allowed_units": ["g", "kg"],
        "enum_values": [],
        "required": True,
        "applicable_level": "sku",
        "definition": "NET",
    },
    {
        "attribute_code": "package_weight",
        "value_type": "decimal",
        "allowed_units": ["g", "kg"],
        "enum_values": [],
        "required": False,
        "applicable_level": "sku",
        "definition": "PACKAGED",
    },
    {
        "attribute_code": "capacity",
        "value_type": "decimal",
        "allowed_units": ["L"],
        "enum_values": [],
        "required": False,
        "applicable_level": "sku",
        "definition": "CAPACITY",
    },
)

FIELD_BY_CODE: dict[str, dict[str, Any]] = {
    field["attribute_code"]: field for field in TEMPLATE_FIELDS
}


def get_template(version: str | None = None) -> dict[str, Any] | None:
    """按版本读取模板；省略版本返回当前版本，未知版本返回 None。"""
    target = (version or "").strip() or CURRENT_TEMPLATE_VERSION
    if target not in KNOWN_TEMPLATE_VERSIONS:
        return None
    return {
        "template_id": TEMPLATE_ID,
        "template_version": target,
        "fields": [dict(field) for field in TEMPLATE_FIELDS],
    }


class ValidationFailedError(RuntimeError):
    """存在非法输入；此时没有写入任何值，原有草稿保持不变。"""

    def __init__(self, field_errors: list[dict[str, str]]) -> None:
        super().__init__("attribute draft validation failed")
        self.field_errors = field_errors


class AttributeDraftStoreError(RuntimeError):
    """草稿存储不可用；调用方应返回通用错误，不泄漏细节。"""


class RevisionConflictError(RuntimeError):
    """期望修订与当前修订不一致；此时没有写入任何修改。"""

    def __init__(self, current_revision: int, current: "AttributeDraftRecord") -> None:
        super().__init__("attribute draft revision conflict")
        self.current_revision = current_revision
        self.current = current


class TemplateVersionConflictError(RuntimeError):
    """请求版本与已有草稿的模板版本不一致；不得静默迁移或重解释历史输入。"""

    def __init__(self, current: "AttributeDraftRecord") -> None:
        super().__init__("attribute draft template version conflict")
        self.current_revision = current.revision
        self.current = current


@dataclass(frozen=True)
class AttributeDraftRecord:
    """一份属性草稿；原始输入与所用模板版本都原样保留。"""

    draft_id: str
    scope_id: str
    product_id: str
    template_id: str
    template_version: str
    status: str
    values: list[dict[str, Any]]
    field_errors: list[dict[str, str]]
    missing_required: list[str]
    revision: int
    created_at: datetime
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "draft_id": self.draft_id,
            "product_id": self.product_id,
            "template_id": self.template_id,
            "template_version": self.template_version,
            "status": self.status,
            "values": self.values,
            "field_errors": self.field_errors,
            "missing_required": self.missing_required,
            "revision": self.revision,
            "scope_id": self.scope_id,
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }


def _iso_utc(value: datetime) -> str:
    """统一输出 UTC ISO 8601 时间戳。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _validate_item(item: Any, field: dict[str, Any]) -> dict[str, str] | None:
    """校验单个属性输入；返回 field_errors 元素或 None。

    枚举字段的 allowed_units 为空数组，任何单位（含非字符串单位）都非法；
    十进制字段缺单位不算非法值，由调用方标为不完整，绝不猜测默认单位。
    """
    code = str(field["attribute_code"])
    if not isinstance(item, dict):
        return {
            "field": code,
            "code": INVALID_TYPE_CODE,
            "message": "属性条目格式不正确",
        }

    value = item.get("value")
    unit = item.get("unit")
    has_unit = "unit" in item and unit is not None
    if has_unit:
        if field["value_type"] == "enum":
            return {
                "field": code,
                "code": INVALID_UNIT_CODE,
                "message": "枚举属性不允许填写单位",
            }
        if not isinstance(unit, str) or unit.strip() not in field["allowed_units"]:
            return {
                "field": code,
                "code": INVALID_UNIT_CODE,
                "message": f"单位必须属于模板允许范围：{', '.join(field['allowed_units'])}",
            }

    if field["value_type"] == "enum":
        if not isinstance(value, str):
            return {
                "field": code,
                "code": INVALID_TYPE_CODE,
                "message": "枚举属性需要字符串值",
            }
        if value not in field["enum_values"]:
            return {
                "field": code,
                "code": INVALID_ENUM_CODE,
                "message": "枚举值不在模板允许范围内",
            }
        return None

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return {
            "field": code,
            "code": INVALID_TYPE_CODE,
            "message": "数值属性需要十进制数字",
        }
    numeric = float(value)
    if not (MIN_DECIMAL_VALUE < numeric <= MAX_DECIMAL_VALUE):
        return {
            "field": code,
            "code": OUT_OF_RANGE_CODE,
            "message": "数值超出模板允许范围",
        }
    return None


def _has_valid_unit(item: dict[str, Any], field: dict[str, Any]) -> bool:
    """十进制属性是否填写了模板允许的单位；缺单位保留为不完整。"""
    if field["value_type"] != "decimal":
        return True
    unit = item.get("unit")
    return isinstance(unit, str) and unit.strip() in field["allowed_units"]


def validate_values(values: Any) -> tuple[list[dict[str, Any]], list[str], str]:
    """校验草稿输入，返回（原样值、缺失字段代码、草稿状态）。

    任何非法值都会抛出 ValidationFailedError，调用方整单拒绝且不写入任何值。
    """
    if not isinstance(values, list):
        raise ValidationFailedError(
            [
                {
                    "field": "",
                    "code": UNKNOWN_ATTRIBUTE_CODE,
                    "message": "values 必须是数组",
                }
            ]
        )

    field_errors: list[dict[str, str]] = []
    valid_items: list[dict[str, Any]] = []
    for item in values:
        code = item.get("attribute_code") if isinstance(item, dict) else None
        if not isinstance(code, str) or code not in FIELD_BY_CODE:
            field_errors.append(
                {
                    "field": code if isinstance(code, str) else "",
                    "code": UNKNOWN_ATTRIBUTE_CODE,
                    "message": "模板中不存在该属性字段",
                }
            )
            continue
        error = _validate_item(item, FIELD_BY_CODE[code])
        if error is not None:
            field_errors.append(error)
            continue
        valid_items.append(item)

    if field_errors:
        raise ValidationFailedError(field_errors)

    by_code: dict[str, dict[str, Any]] = {
        str(item["attribute_code"]): item for item in valid_items
    }
    missing_required: list[str] = []
    for field in TEMPLATE_FIELDS:
        code = str(field["attribute_code"])
        item = by_code.get(code)
        if item is None or item.get("value") is None:
            if field["required"]:
                missing_required.append(code)
            continue
        # 数值无口径时不能视为已填写，也不为它补默认单位。
        if not _has_valid_unit(item, field) and code not in missing_required:
            missing_required.append(code)

    status = INCOMPLETE_STATUS if missing_required else COMPLETE_STATUS
    return [dict(item) for item in valid_items], missing_required, status


SELECT_COLUMNS = (
    "draft_id, scope_id, product_id, template_id, template_version, status, "
    "values_json, field_errors_json, missing_required_json, revision, "
    "created_at, updated_at"
)

# 与迁移 0013_attribute_drafts 保持一致；使用 IF NOT EXISTS，迁移未执行时按需补建。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS attribute_drafts (
        draft_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        template_id TEXT NOT NULL,
        template_version TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'INCOMPLETE'
            CHECK (status IN ('COMPLETE', 'INCOMPLETE')),
        values_json TEXT NOT NULL,
        field_errors_json TEXT NOT NULL DEFAULT '[]',
        missing_required_json TEXT NOT NULL DEFAULT '[]',
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, product_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_attribute_drafts_scope_product "
    "ON attribute_drafts (scope_id, product_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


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
            raise AttributeDraftStoreError("attribute draft storage unavailable") from exc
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
    except AttributeDraftStoreError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
        raise AttributeDraftStoreError("attribute draft storage unavailable") from exc
    finally:
        engine.dispose()


def _row_to_record(row: Any) -> AttributeDraftRecord:
    return AttributeDraftRecord(
        draft_id=row[0],
        scope_id=row[1],
        product_id=row[2],
        template_id=row[3],
        template_version=row[4],
        status=row[5],
        values=json.loads(row[6]),
        field_errors=json.loads(row[7]),
        missing_required=json.loads(row[8]),
        revision=int(row[9]),
        created_at=row[10],
        updated_at=row[11],
    )


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def get_draft(scope_id: str, product_id: str) -> AttributeDraftRecord | None:
    """按范围与商品读取草稿；不属于该范围返回 None。"""
    candidate = (product_id or "").strip()
    if not candidate:
        return None
    with _connection(write=False) as connection:
        row = connection.execute(
            text(
                f"SELECT {SELECT_COLUMNS} FROM attribute_drafts "
                "WHERE product_id = :product_id AND scope_id = :scope_id"
            ),
            {"product_id": candidate, "scope_id": scope_id},
        ).first()
    if row is None:
        return None
    return _row_to_record(row)


def save_draft(
    scope_id: str,
    product_id: str,
    template_version: str,
    values: list[dict[str, Any]],
    missing_required: list[str],
    status: str,
    expected_revision: int | None,
) -> AttributeDraftRecord:
    """保存草稿；版本或修订冲突时不写入任何修改。"""
    candidate = (product_id or "").strip()
    current = get_draft(scope_id, candidate)
    if current is not None:
        if current.template_version != template_version:
            raise TemplateVersionConflictError(current)
        if expected_revision is None or int(expected_revision) != current.revision:
            raise RevisionConflictError(current.revision, current)

    now = datetime.now(timezone.utc)
    if current is None:
        draft_id = f"adf-{uuid.uuid4().hex[:16]}"
        with _connection(write=True) as connection:
            row = connection.execute(
                text(
                    "INSERT INTO attribute_drafts "
                    "(draft_id, scope_id, product_id, template_id, template_version, "
                    "status, values_json, field_errors_json, missing_required_json, "
                    "revision, created_at, updated_at) "
                    "VALUES (:draft_id, :scope_id, :product_id, :template_id, "
                    ":template_version, :status, :values_json, :field_errors_json, "
                    ":missing_required_json, :revision, :created_at, :updated_at) "
                    f"RETURNING {SELECT_COLUMNS}"
                ),
                {
                    "draft_id": draft_id,
                    "scope_id": scope_id,
                    "product_id": candidate,
                    "template_id": TEMPLATE_ID,
                    "template_version": template_version,
                    "status": status,
                    "values_json": _json_text(values),
                    "field_errors_json": "[]",
                    "missing_required_json": _json_text(missing_required),
                    "revision": 1,
                    "created_at": now,
                    "updated_at": now,
                },
            ).first()
        if row is None:
            raise AttributeDraftStoreError("attribute draft storage unavailable")
        return _row_to_record(row)

    assert expected_revision is not None
    with _connection(write=True) as connection:
        row = connection.execute(
            text(
                "UPDATE attribute_drafts SET status = :status, "
                "values_json = :values_json, field_errors_json = :field_errors_json, "
                "missing_required_json = :missing_required_json, "
                "revision = revision + 1, updated_at = :updated_at "
                "WHERE draft_id = :draft_id AND scope_id = :scope_id "
                "AND product_id = :product_id AND revision = :expected_revision "
                "AND template_version = :template_version "
                f"RETURNING {SELECT_COLUMNS}"
            ),
            {
                "draft_id": current.draft_id,
                "scope_id": scope_id,
                "product_id": candidate,
                "template_version": template_version,
                "status": status,
                "values_json": _json_text(values),
                "field_errors_json": "[]",
                "missing_required_json": _json_text(missing_required),
                "expected_revision": int(expected_revision),
                "updated_at": now,
            },
        ).first()
    if row is not None:
        return _row_to_record(row)

    latest = get_draft(scope_id, candidate)
    if latest is None:
        raise AttributeDraftStoreError("attribute draft storage unavailable")
    if latest.template_version != template_version:
        raise TemplateVersionConflictError(latest)
    raise RevisionConflictError(latest.revision, latest)
