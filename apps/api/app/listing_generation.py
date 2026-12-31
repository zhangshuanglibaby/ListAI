"""依据已确认事实生成英文刊登稿（任务 28）。

本模块是**候选生成器**，不是核实入口，也不是审批入口：

- **输入只能是人工已确认的事实。** 唯一来源是 ``#22`` 的 ``review_facts`` 里
  ``confirmed=true`` 的行；``confirmed`` 的唯一置真点仍然是 ``#22`` 的人工采纳与修正
  分支。本模块对核实存储只有读调用（``list_*`` / ``get_profile``），没有任何写入口。
- **生成不等于获批。** 产物是**待核验候选版本**：``approved`` /
  ``listing_approved`` / ``approved_for_export`` 恒为假，审批属于 ``#30``。
  ``AUTO_CONFIRM`` 与 ``AUTO_APPROVE`` 恒为 ``False``。
- **不得越界表述。** 具体规格的取值只能写在具体规格的句子里；范围未知的取值不进
  生成输入；声明强度不得超过已确认的那一档。**越界引用或残缺结构不作为可用结果**：
  校验不通过时草稿状态为 ``REJECTED``、``usable=false``，不会成为可用候选。
- **不得改 SKU、价格或人工决定。** 本模块不写刊登表、不写变体售价表、不写
  ``review_facts``，也不引用售价模块。采购报价与未核实的营销承诺不进生成输入：
  生成输入按白名单字段构造，并再做一次禁用键扫描。
- **事实变更不覆盖新值。** 生成分两段：``plan_generation`` 只读并产出计划，
  ``commit_generation`` 在提交前重读事实修订与档案修订，任何变化即整束不写。

表结构与迁移 ``0024_listing_generation`` 保持一致；缺失时按需补建。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import text

from . import attributes, conflict_analysis, evidence_review, listings
from . import normalize_candidates as nc
from . import understanding_workflow
from .db import create_database_engine

LOGGER = logging.getLogger("listai.listing_generation")

CAPABILITY = "listing_generation"
GENERATION_VERSION = "listing-generation-v1"
GENERATION_MODE = "replay"
# 回放夹具：模型标识为空，表示本轮产物来自本地确定性回放，不联网、不调用付费模型。
REPLAY_MODEL_ID: str | None = None
REPLAY_DISPLAY_NAME: str | None = None

PROMPT_TEMPLATE_VERSION = "listing-copy-v1"
OUTPUT_CONTRACT_VERSION = "listing-copy-v1"

MARKET = listings.MARKET
CHANNEL = listings.CHANNEL
LANGUAGE = "en"
STYLE = "neutral"
VALID_STYLES: tuple[str, ...] = (STYLE,)

# 机器永远不能替人确认，也不能替人批准。
HUMAN_ONLY = True
AUTO_CONFIRM = False
AUTO_APPROVE = False

# --- 草稿状态 -----------------------------------------------------------

DRAFT_CANDIDATE = "CANDIDATE"
DRAFT_NEEDS_UPDATE = "NEEDS_UPDATE"
DRAFT_SUPERSEDED = "SUPERSEDED"
DRAFT_REJECTED = "REJECTED"

VALID_DRAFT_STATUSES: tuple[str, ...] = (
    DRAFT_CANDIDATE,
    DRAFT_NEEDS_UPDATE,
    DRAFT_SUPERSEDED,
    DRAFT_REJECTED,
)

DRAFT_STATUS_LABELS: dict[str, str] = {
    DRAFT_CANDIDATE: "待核验候选版本",
    DRAFT_NEEDS_UPDATE: "事实已变，待更新",
    DRAFT_SUPERSEDED: "已被新版本取代",
    DRAFT_REJECTED: "已拒绝，不作为可用结果",
}

# 只有待核验候选版本可以作为可用结果；其余状态一律不可用。
USABLE_DRAFT_STATUSES: tuple[str, ...] = (DRAFT_CANDIDATE,)

# --- 事件种类（只追加，历史完整） ---------------------------------------

EVENT_DRAFT_GENERATED = "draft_generated"
EVENT_DRAFT_REJECTED = "draft_rejected"
EVENT_DRAFT_SUPERSEDED = "draft_superseded"
EVENT_IMPACT_MARKED = "impact_marked"
EVENT_SUPPLY_CHANGE_RECORDED = "supply_change_recorded"
EVENT_GENERATION_ABORTED = "generation_aborted"

VALID_EVENT_KINDS: tuple[str, ...] = (
    EVENT_DRAFT_GENERATED,
    EVENT_DRAFT_REJECTED,
    EVENT_DRAFT_SUPERSEDED,
    EVENT_IMPACT_MARKED,
    EVENT_SUPPLY_CHANGE_RECORDED,
    EVENT_GENERATION_ABORTED,
)

# --- 错误码 -------------------------------------------------------------

LISTING_NOT_FOUND_CODE = "LISTING_NOT_FOUND"
THREAD_NOT_FOUND_CODE = "THREAD_NOT_FOUND"
BLOCKING_ISSUES_OPEN_CODE = "BLOCKING_ISSUES_OPEN"
ISSUES_WAITING_CODE = "ISSUES_WAITING"
OBSERVATIONS_PENDING_CODE = "OBSERVATIONS_PENDING_REVIEW"
FACTS_NEED_RECHECK_CODE = "FACTS_NEED_RECHECK"
REQUIRED_FACTS_MISSING_CODE = "REQUIRED_FACTS_MISSING"
UNRENDERABLE_VALUE_CODE = "UNRENDERABLE_INPUT_VALUE"
FORBIDDEN_INPUT_FIELD_CODE = "FORBIDDEN_INPUT_FIELD"
REPLAY_MISS_CODE = "REPLAY_MISS"
REPLAY_MISS_OPTIONS: tuple[str, ...] = ("reselect_sample", "stop")
OUTPUT_INVALID_CODE = "OUTPUT_INVALID"
SCOPE_OVERREACH_CODE = "SCOPE_OVERREACH"
CLAIM_OVERREACH_CODE = "CLAIM_OVERREACH"
UNCITED_CLAIM_CODE = "UNCITED_CLAIM"
UNSUPPORTED_MARKETING_CODE = "UNSUPPORTED_MARKETING_CLAIM"
PRICE_IN_COPY_CODE = "PRICE_IN_COPY"
INCOMPLETE_STRUCTURE_CODE = "INCOMPLETE_STRUCTURE"
CITATION_NOT_CURRENT_CODE = "CITATION_NOT_CURRENT_REVISION"
FACTS_CHANGED_CODE = "FACTS_CHANGED_DURING_GENERATION"
DRAFT_VERSION_CONFLICT_CODE = "DRAFT_VERSION_CONFLICT"
DRAFT_STATE_CHANGED_CODE = "DRAFT_STATE_CHANGED"
GENERATION_STATE_CHANGED_CODE = "GENERATION_STATE_CHANGED"

MAX_TITLE_LENGTH = 200
MAX_STATEMENT_LENGTH = 500
MAX_BULLETS = 10
MAX_REASON_LENGTH = 500
MAX_VALUE_LENGTH = 200

DEFAULT_HISTORY_LIMIT = 200
MAX_HISTORY_LIMIT = 500

# --- 生成输入白名单 -----------------------------------------------------

# 只有模板字段与已确认的声明型属性可以进入生成输入；其余属性一律排除并记录理由。
ALLOWED_FIELD_CODES: tuple[str, ...] = tuple(
    sorted({str(item["attribute_code"]) for item in attributes.TEMPLATE_FIELDS})
)
ALLOWED_CLAIM_ATTRIBUTES: tuple[str, ...] = (conflict_analysis.CLAIM_WATER_RESISTANCE,)

# 禁用键：采购报价、供货与库存条件永远不进生成输入。
FORBIDDEN_INPUT_KEY_TOKENS: tuple[str, ...] = (
    "price",
    "cost",
    "quote",
    "amount",
    "currency",
    "stock",
    "inventory",
    "margin",
    "discount",
    "purchase",
    "采购",
    "报价",
    "进价",
    "供货价",
    "库存",
)

# 排除理由（生成输入里逐条记录，便于核对）。
EXCLUDE_FIELD_NOT_ALLOWED = "FIELD_NOT_ALLOWED"
EXCLUDE_SCOPE_UNKNOWN = "SCOPE_UNKNOWN"
EXCLUDE_NOT_CONFIRMED = "NOT_CONFIRMED"
EXCLUDE_NEEDS_RECHECK = "NEEDS_RECHECK"
EXCLUDE_NO_EVIDENCE = "NO_EVIDENCE"
EXCLUDE_FORBIDDEN_FIELD = "FORBIDDEN_FIELD"
EXCLUDE_NOT_CURRENT_REVISION = "NOT_CURRENT_REVISION"

# --- 英文渲染 -----------------------------------------------------------

_VALUE_TOKENS: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            ("高密度牛津布", "high-density Oxford fabric"),
            ("牛津布", "Oxford fabric"),
            ("尼龙纤维", "nylon fiber"),
            ("聚酯纤维", "polyester"),
            ("尼龙", "nylon"),
            ("帆布", "canvas"),
            ("网布", "mesh"),
            ("皮革", "leather"),
            ("棉", "cotton"),
            ("防泼水", "water-repellent"),
            ("防水", "waterproof"),
            ("防尘", "dust-resistant"),
            ("黑色", "Black"),
            ("白色", "White"),
            ("红色", "Red"),
            ("蓝色", "Blue"),
            ("灰色", "Grey"),
            ("小号", "Small"),
            ("中号", "Medium"),
            ("大号", "Large"),
            ("加大", "X-Large"),
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)

_FIELD_EN: dict[str, str] = {
    "fabric_type": "Fabric",
    "fiber_content": "Fiber content",
    "net_weight": "Net weight",
    "package_weight": "Packaged weight",
    "capacity": "Capacity",
}

_CLAIM_EN: dict[str, str] = {
    conflict_analysis.CLAIM_WATER_RESISTANCE: "Surface protection",
}

_CJK_RE = re.compile(r"[一-鿿]")

# 声明强度阶梯：已确认取值决定文案允许的最高强度。
_CLAIM_STRENGTH_BY_VALUE: dict[tuple[str, str], int] = {
    (conflict_analysis.CLAIM_WATER_RESISTANCE, "防尘"): 0,
    (conflict_analysis.CLAIM_WATER_RESISTANCE, "防泼水"): 1,
    (conflict_analysis.CLAIM_WATER_RESISTANCE, "防水"): 2,
}

_STRENGTH_TOKENS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        3,
        (
            "fully waterproof",
            "completely waterproof",
            "totally waterproof",
            "100% waterproof",
            "permanent waterproof",
        ),
    ),
    (2, ("waterproof", "water-proof", "water proof")),
    (
        1,
        (
            "water-repellent",
            "water repellent",
            "water-resistant",
            "water resistant",
            "splash-resistant",
            "splash resistant",
        ),
    ),
    (0, ("dust-resistant", "dust resistant")),
)

# 没有任何已确认事实可以支撑的营销承诺：出现即拒绝。
UNSUPPORTED_MARKETING_TOKENS: tuple[str, ...] = (
    "guaranteed",
    "guarantee",
    "lifetime warranty",
    "certified",
    "best seller",
    "best-seller",
    "#1",
    "100% satisfaction",
    "unbreakable",
    "indestructible",
    "miracle",
)

# 文案里不得出现任何金额：售价与采购报价都不属于刊登稿生成。
_PRICE_RE = re.compile(r"[$€£¥]\s?\d|\b(?:USD|CNY|RMB|EUR|GBP)\s?\d", re.IGNORECASE)

# 与迁移 0024_listing_generation 保持一致；使用 IF NOT EXISTS，
# 迁移未执行时按需补建，应用先于迁移建表后迁移仍可重复执行。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS listing_generation_drafts (
        draft_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'CANDIDATE'
            CHECK (status IN ('CANDIDATE', 'NEEDS_UPDATE', 'SUPERSEDED', 'REJECTED')),
        usable BOOLEAN NOT NULL DEFAULT FALSE,
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        listing_approved BOOLEAN NOT NULL DEFAULT FALSE,
        approved_for_export BOOLEAN NOT NULL DEFAULT FALSE,
        mode TEXT NOT NULL DEFAULT 'replay',
        market TEXT NOT NULL DEFAULT 'US',
        language TEXT NOT NULL DEFAULT 'en',
        style TEXT NOT NULL DEFAULT 'neutral',
        prompt_template_version TEXT NOT NULL,
        output_contract_version TEXT NOT NULL,
        attribute_template_version TEXT NOT NULL,
        input_version TEXT,
        fact_revision INTEGER NOT NULL,
        listing_revision INTEGER NOT NULL,
        input_digest TEXT NOT NULL,
        generation_input TEXT NOT NULL DEFAULT '{}',
        content TEXT NOT NULL DEFAULT '{}',
        violations TEXT NOT NULL DEFAULT '[]',
        rejected_reason TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, listing_id, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_generation_drafts_product "
    "ON listing_generation_drafts (scope_id, product_id, listing_id, version)",
    """
    CREATE TABLE IF NOT EXISTS listing_generation_citations (
        citation_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        draft_id TEXT NOT NULL,
        field TEXT NOT NULL,
        position INTEGER NOT NULL,
        statement TEXT NOT NULL,
        applies_to_kind TEXT NOT NULL DEFAULT 'product'
            CHECK (applies_to_kind IN ('product', 'sku')),
        applies_to_sku_ids TEXT NOT NULL DEFAULT '[]',
        fact_id TEXT NOT NULL,
        fact_revision INTEGER NOT NULL,
        attribute TEXT NOT NULL,
        caliber TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        applicable_sku_ids TEXT NOT NULL DEFAULT '[]',
        value TEXT NOT NULL,
        unit TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_generation_citations_draft "
    "ON listing_generation_citations (scope_id, draft_id, fact_id)",
    """
    CREATE TABLE IF NOT EXISTS listing_generation_impacts (
        impact_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        draft_id TEXT NOT NULL,
        field TEXT NOT NULL,
        fact_id TEXT NOT NULL,
        fact_revision INTEGER NOT NULL,
        attribute TEXT NOT NULL,
        caliber TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        source_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'CLEARED')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, draft_id, fact_id, source_kind, source_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_generation_impacts_product "
    "ON listing_generation_impacts (scope_id, product_id, listing_id, status)",
    """
    CREATE TABLE IF NOT EXISTS listing_generation_events (
        event_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT,
        draft_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_listing_generation_events_product "
    "ON listing_generation_events (scope_id, product_id, created_at, event_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class GenerationStoreError(RuntimeError):
    """生成存储不可用；调用方应返回通用错误，不泄漏细节。"""


class DraftVersionConflictError(RuntimeError):
    """同一刊登的同一版本号已被占用：本次不写入任何记录。"""

    def __init__(self, listing_id: str, version: int) -> None:
        super().__init__("listing generation draft version already used")
        self.listing_id = listing_id
        self.version = int(version)


class DraftStateChangedError(RuntimeError):
    """草稿状态已被别处改写：本次协调必须放弃，不能覆盖。"""

    def __init__(self, draft_id: str, expected_status: str) -> None:
        super().__init__("listing generation draft state changed")
        self.draft_id = draft_id
        self.expected_status = expected_status


# --- 小工具 -------------------------------------------------------------


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _loads_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _loads_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return list(value)
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _sku_ids(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    return sorted({str(item).strip() for item in values if str(item).strip()})


_DRAFT_TIMESTAMP_FIELDS = ("created_at", "updated_at")
_CITATION_TIMESTAMP_FIELDS = ("created_at",)
_IMPACT_TIMESTAMP_FIELDS = ("created_at", "updated_at")
_EVENT_TIMESTAMP_FIELDS = ("created_at",)


def _normalize_stored(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in fields:
        if name in record:
            record[name] = _iso(record[name])
    return record


# --- 存储表面 -----------------------------------------------------------

_DRAFT_COLUMNS = (
    "draft_id, scope_id, product_id, listing_id, version, status, usable, approved, "
    "listing_approved, approved_for_export, mode, market, language, style, "
    "prompt_template_version, output_contract_version, attribute_template_version, "
    "input_version, fact_revision, listing_revision, input_digest, generation_input, "
    "content, violations, rejected_reason, created_at, updated_at"
)
_CITATION_COLUMNS = (
    "citation_id, scope_id, product_id, listing_id, draft_id, field, position, "
    "statement, applies_to_kind, applies_to_sku_ids, fact_id, fact_revision, "
    "attribute, caliber, scope, scope_key, applicable_sku_ids, value, unit, created_at"
)
_IMPACT_COLUMNS = (
    "impact_id, scope_id, product_id, listing_id, draft_id, field, fact_id, "
    "fact_revision, attribute, caliber, scope_key, source_kind, source_id, reason, "
    "status, created_at, updated_at"
)
_EVENT_COLUMNS = (
    "event_id, scope_id, product_id, listing_id, draft_id, kind, detail, created_at"
)


def _draft_row(row: Any) -> dict[str, Any]:
    keys = _DRAFT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["version"] = int(record["version"])
    record["usable"] = bool(record["usable"])
    record["approved"] = bool(record["approved"])
    record["listing_approved"] = bool(record["listing_approved"])
    record["approved_for_export"] = bool(record["approved_for_export"])
    record["fact_revision"] = int(record["fact_revision"])
    record["listing_revision"] = int(record["listing_revision"])
    record["generation_input"] = _loads_dict(record["generation_input"])
    record["content"] = _loads_dict(record["content"])
    record["violations"] = _loads_list(record["violations"])
    record["created_at"] = _iso(record["created_at"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _citation_row(row: Any) -> dict[str, Any]:
    keys = _CITATION_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["position"] = int(record["position"])
    record["fact_revision"] = int(record["fact_revision"])
    record["applies_to_sku_ids"] = _loads_list(record["applies_to_sku_ids"])
    record["applicable_sku_ids"] = _loads_list(record["applicable_sku_ids"])
    record["created_at"] = _iso(record["created_at"])
    return record


def _impact_row(row: Any) -> dict[str, Any]:
    keys = _IMPACT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["fact_revision"] = int(record["fact_revision"])
    record["created_at"] = _iso(record["created_at"])
    record["updated_at"] = _iso(record["updated_at"])
    return record


def _event_row(row: Any) -> dict[str, Any]:
    keys = _EVENT_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["detail"] = _loads_dict(record["detail"])
    record["created_at"] = _iso(record["created_at"])
    return record


class GenerationStore:
    """生成存储的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口：草稿、引用、受影响标记与历史事件在**同一个事务**里提交。
    """

    def find_draft(self, scope_id: str, draft_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_draft_version(
        self, scope_id: str, listing_id: str, version: int
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_drafts(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_citations(self, scope_id: str, draft_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_impacts(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_events(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


_DRAFT_INSERT = (
    "INSERT INTO listing_generation_drafts (draft_id, scope_id, product_id, "
    "listing_id, version, status, usable, approved, listing_approved, "
    "approved_for_export, mode, market, language, style, prompt_template_version, "
    "output_contract_version, attribute_template_version, input_version, "
    "fact_revision, listing_revision, input_digest, generation_input, content, "
    "violations, rejected_reason) "
    "VALUES (:draft_id, :scope_id, :product_id, :listing_id, :version, :status, "
    ":usable, :approved, :listing_approved, :approved_for_export, :mode, :market, "
    ":language, :style, :prompt_template_version, :output_contract_version, "
    ":attribute_template_version, :input_version, :fact_revision, :listing_revision, "
    ":input_digest, :generation_input, :content, :violations, :rejected_reason)"
)
_CITATION_INSERT = (
    "INSERT INTO listing_generation_citations (citation_id, scope_id, product_id, "
    "listing_id, draft_id, field, position, statement, applies_to_kind, "
    "applies_to_sku_ids, fact_id, fact_revision, attribute, caliber, scope, "
    "scope_key, applicable_sku_ids, value, unit) "
    "VALUES (:citation_id, :scope_id, :product_id, :listing_id, :draft_id, :field, "
    ":position, :statement, :applies_to_kind, :applies_to_sku_ids, :fact_id, "
    ":fact_revision, :attribute, :caliber, :scope, :scope_key, "
    ":applicable_sku_ids, :value, :unit)"
)
_IMPACT_INSERT = (
    "INSERT INTO listing_generation_impacts (impact_id, scope_id, product_id, "
    "listing_id, draft_id, field, fact_id, fact_revision, attribute, caliber, "
    "scope_key, source_kind, source_id, reason, status) "
    "VALUES (:impact_id, :scope_id, :product_id, :listing_id, :draft_id, :field, "
    ":fact_id, :fact_revision, :attribute, :caliber, :scope_key, :source_kind, "
    ":source_id, :reason, :status) "
    "ON CONFLICT (scope_id, draft_id, fact_id, source_kind, source_id) DO NOTHING"
)
_EVENT_INSERT = (
    "INSERT INTO listing_generation_events (event_id, scope_id, product_id, "
    "listing_id, draft_id, kind, detail) "
    "VALUES (:event_id, :scope_id, :product_id, :listing_id, :draft_id, :kind, :detail)"
)

_DRAFT_UPDATE_FIELDS = ("status", "usable", "rejected_reason")


class PostgresGenerationStore(GenerationStore):
    """PostgreSQL 生成存储；表结构与迁移 0024 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：任何一步失败整束回滚，
    不留半套。草稿状态推进带 ``status = :expected`` 条件，影响行数为 0 即判定为别处
    已改写，本次协调放弃。
    """

    def _prepare_schema(self) -> None:
        global _SCHEMA_READY
        if _SCHEMA_READY:
            return
        with _SCHEMA_LOCK:
            if _SCHEMA_READY:
                return
            # 引擎创建本身可能抛异常（本机无 pq wrapper 时是 ImportError）：
            # 必须一并转成存储不可用，否则端点会漏成 500。
            try:
                engine = create_database_engine()
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise GenerationStoreError("listing generation storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except GenerationStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise GenerationStoreError("listing generation storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise GenerationStoreError("listing generation storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (
            GenerationStoreError,
            DraftVersionConflictError,
            DraftStateChangedError,
        ):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise GenerationStoreError("listing generation storage unavailable") from exc
        finally:
            engine.dispose()

    def find_draft(self, scope_id: str, draft_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_DRAFT_COLUMNS} FROM listing_generation_drafts "
                    "WHERE scope_id = :scope_id AND draft_id = :draft_id"
                ),
                {"scope_id": scope_id, "draft_id": draft_id},
            ).first()
        return None if row is None else _draft_row(row)

    def find_draft_version(
        self, scope_id: str, listing_id: str, version: int
    ) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_DRAFT_COLUMNS} FROM listing_generation_drafts "
                    "WHERE scope_id = :scope_id AND listing_id = :listing_id "
                    "AND version = :version"
                ),
                {
                    "scope_id": scope_id,
                    "listing_id": listing_id,
                    "version": int(version),
                },
            ).first()
        return None if row is None else _draft_row(row)

    def _list(
        self,
        table: str,
        columns: str,
        scope_id: str,
        product_id: str | None,
        listing_id: str | None,
        order: str,
    ) -> list[Any]:
        clause = "WHERE scope_id = :scope_id"
        params: dict[str, Any] = {"scope_id": scope_id}
        if product_id is not None:
            clause += " AND product_id = :product_id"
            params["product_id"] = product_id
        if listing_id is not None:
            clause += " AND listing_id = :listing_id"
            params["listing_id"] = listing_id
        with self._connection(write=False) as connection:
            return connection.execute(
                text(f"SELECT {columns} FROM {table} {clause} ORDER BY {order}"),
                params,
            ).all()

    def list_drafts(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "listing_generation_drafts",
            _DRAFT_COLUMNS,
            scope_id,
            product_id,
            listing_id,
            "listing_id, version, draft_id",
        )
        return [_draft_row(row) for row in rows]

    def list_citations(self, scope_id: str, draft_id: str) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_CITATION_COLUMNS} FROM listing_generation_citations "
                    "WHERE scope_id = :scope_id AND draft_id = :draft_id "
                    "ORDER BY field, position, citation_id"
                ),
                {"scope_id": scope_id, "draft_id": draft_id},
            ).all()
        return [_citation_row(row) for row in rows]

    def list_impacts(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "listing_generation_impacts",
            _IMPACT_COLUMNS,
            scope_id,
            product_id,
            listing_id,
            "listing_id, draft_id, field, impact_id",
        )
        return [_impact_row(row) for row in rows]

    def list_events(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._list(
            "listing_generation_events",
            _EVENT_COLUMNS,
            scope_id,
            product_id,
            listing_id,
            "created_at, event_id",
        )
        return [_event_row(row) for row in rows]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            for row in bundle.get("drafts") or []:
                params = dict(row)
                params["generation_input"] = _canonical_json(row.get("generation_input") or {})
                params["content"] = _canonical_json(row.get("content") or {})
                params["violations"] = _canonical_json(row.get("violations") or [])
                try:
                    connection.execute(text(_DRAFT_INSERT), params)
                except Exception as exc:  # noqa: BLE001 - 版本号唯一锚点冲突
                    message = str(exc).lower()
                    if "duplicate key" in message or "unique" in message:
                        raise DraftVersionConflictError(
                            row["listing_id"], int(row["version"])
                        ) from exc
                    raise

            for update in bundle.get("draft_updates") or []:
                fields = dict(update.get("fields") or {})
                assignments = ", ".join(
                    f"{name} = :{name}"
                    for name in _DRAFT_UPDATE_FIELDS
                    if name in fields
                )
                if not assignments:
                    continue
                params = {
                    name: fields[name]
                    for name in _DRAFT_UPDATE_FIELDS
                    if name in fields
                }
                params.update(
                    {
                        "draft_id": update["draft_id"],
                        "expected": update["expected_status"],
                        "now": _now(),
                    }
                )
                result = connection.execute(
                    text(
                        f"UPDATE listing_generation_drafts SET {assignments}, "
                        "updated_at = :now WHERE draft_id = :draft_id "
                        "AND status = :expected"
                    ),
                    params,
                )
                if not (result.rowcount and result.rowcount > 0):
                    raise DraftStateChangedError(
                        update["draft_id"], update["expected_status"]
                    )

            for row in bundle.get("citations") or []:
                params = dict(row)
                params["applies_to_sku_ids"] = _canonical_json(
                    row.get("applies_to_sku_ids") or []
                )
                params["applicable_sku_ids"] = _canonical_json(
                    row.get("applicable_sku_ids") or []
                )
                connection.execute(text(_CITATION_INSERT), params)

            for row in bundle.get("impacts") or []:
                connection.execute(text(_IMPACT_INSERT), dict(row))

            for row in bundle.get("events") or []:
                params = dict(row)
                params["detail"] = _canonical_json(row.get("detail") or {})
                connection.execute(text(_EVENT_INSERT), params)
        return {"committed": True}


class InMemoryGenerationStore(GenerationStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（版本号唯一与期望状态）再整体落库：任何一步不满足都不产生
    半套写入。``writes`` 记录每一次写调用，供「拒绝路径零副作用」的断言使用。
    生产路径只使用 ``PostgresGenerationStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.drafts: dict[str, dict[str, Any]] = {}
        self.citations: list[dict[str, Any]] = []
        self.impacts: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.writes: list[str] = []

    def find_draft(self, scope_id: str, draft_id: str) -> dict[str, Any] | None:
        found = self.drafts.get(draft_id)
        if found is None or found["scope_id"] != scope_id:
            return None
        return _normalize_stored(dict(found), _DRAFT_TIMESTAMP_FIELDS)

    def find_draft_version(
        self, scope_id: str, listing_id: str, version: int
    ) -> dict[str, Any] | None:
        for row in self.drafts.values():
            if (
                row["scope_id"] == scope_id
                and row["listing_id"] == listing_id
                and int(row["version"]) == int(version)
            ):
                return _normalize_stored(dict(row), _DRAFT_TIMESTAMP_FIELDS)
        return None

    @staticmethod
    def _scoped(
        rows: list[dict[str, Any]],
        scope_id: str,
        product_id: str | None,
        listing_id: str | None,
        fields: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        return [
            _normalize_stored(dict(row), fields)
            for row in rows
            if row["scope_id"] == scope_id
            and (product_id is None or row["product_id"] == product_id)
            and (listing_id is None or row.get("listing_id") == listing_id)
        ]

    def list_drafts(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(
            list(self.drafts.values()),
            scope_id,
            product_id,
            listing_id,
            _DRAFT_TIMESTAMP_FIELDS,
        )
        rows.sort(key=lambda row: (row["listing_id"], int(row["version"]), row["draft_id"]))
        return rows

    def list_citations(self, scope_id: str, draft_id: str) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row), _CITATION_TIMESTAMP_FIELDS)
            for row in self.citations
            if row["scope_id"] == scope_id and row["draft_id"] == draft_id
        ]
        rows.sort(key=lambda row: (row["field"], int(row["position"]), row["citation_id"]))
        return rows

    def list_impacts(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(
            list(self.impacts.values()),
            scope_id,
            product_id,
            listing_id,
            _IMPACT_TIMESTAMP_FIELDS,
        )
        rows.sort(
            key=lambda row: (row["listing_id"], row["draft_id"], row["field"], row["impact_id"])
        )
        return rows

    def list_events(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._scoped(
            list(self.events),
            scope_id,
            product_id,
            listing_id,
            _EVENT_TIMESTAMP_FIELDS,
        )
        rows.sort(key=lambda row: (row["created_at"] or "", row["event_id"]))
        return rows

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        drafts = list(bundle.get("drafts") or [])
        draft_updates = list(bundle.get("draft_updates") or [])
        citations = list(bundle.get("citations") or [])
        impacts = list(bundle.get("impacts") or [])
        events = list(bundle.get("events") or [])

        # 1. 整体校验：任何一条不满足就整束不写，内存替身同样不留半套。
        for row in drafts:
            if self.find_draft_version(
                row["scope_id"], row["listing_id"], int(row["version"])
            ) is not None:
                raise DraftVersionConflictError(row["listing_id"], int(row["version"]))

        for update in draft_updates:
            current = self.drafts.get(update["draft_id"])
            if current is None or current["status"] != update["expected_status"]:
                raise DraftStateChangedError(update["draft_id"], update["expected_status"])

        # 2. 全部校验通过后才开始落库。
        for row in drafts:
            self.drafts[row["draft_id"]] = {
                "draft_id": row["draft_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "listing_id": row["listing_id"],
                "version": int(row["version"]),
                "status": row["status"],
                "usable": bool(row.get("usable")),
                # 批准永远为假：生成不等于获批，审批属于 #30。
                "approved": False,
                "listing_approved": False,
                "approved_for_export": False,
                "mode": row.get("mode") or GENERATION_MODE,
                "market": row.get("market") or MARKET,
                "language": row.get("language") or LANGUAGE,
                "style": row.get("style") or STYLE,
                "prompt_template_version": row["prompt_template_version"],
                "output_contract_version": row["output_contract_version"],
                "attribute_template_version": row["attribute_template_version"],
                "input_version": row.get("input_version"),
                "fact_revision": int(row["fact_revision"]),
                "listing_revision": int(row["listing_revision"]),
                "input_digest": row["input_digest"],
                "generation_input": dict(row.get("generation_input") or {}),
                "content": dict(row.get("content") or {}),
                "violations": list(row.get("violations") or []),
                "rejected_reason": row.get("rejected_reason"),
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for update in draft_updates:
            current = self.drafts[update["draft_id"]]
            current.update(dict(update.get("fields") or {}))
            current["updated_at"] = _iso(_now())

        for row in citations:
            self.citations.append(
                {
                    "citation_id": row["citation_id"],
                    "scope_id": row["scope_id"],
                    "product_id": row["product_id"],
                    "listing_id": row["listing_id"],
                    "draft_id": row["draft_id"],
                    "field": row["field"],
                    "position": int(row["position"]),
                    "statement": row["statement"],
                    "applies_to_kind": row.get("applies_to_kind") or "product",
                    "applies_to_sku_ids": list(row.get("applies_to_sku_ids") or []),
                    "fact_id": row["fact_id"],
                    "fact_revision": int(row["fact_revision"]),
                    "attribute": row["attribute"],
                    "caliber": row["caliber"],
                    "scope": row["scope"],
                    "scope_key": row["scope_key"],
                    "applicable_sku_ids": list(row.get("applicable_sku_ids") or []),
                    "value": row["value"],
                    "unit": row.get("unit"),
                    "created_at": _iso(_now()),
                }
            )

        for row in impacts:
            key = (
                row["scope_id"],
                row["draft_id"],
                row["fact_id"],
                row["source_kind"],
                row["source_id"],
            )
            if key in self.impacts:
                continue
            self.impacts[key] = {
                "impact_id": row["impact_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "listing_id": row["listing_id"],
                "draft_id": row["draft_id"],
                "field": row["field"],
                "fact_id": row["fact_id"],
                "fact_revision": int(row["fact_revision"]),
                "attribute": row["attribute"],
                "caliber": row["caliber"],
                "scope_key": row["scope_key"],
                "source_kind": row["source_kind"],
                "source_id": row["source_id"],
                "reason": row["reason"],
                "status": row.get("status") or "PENDING",
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for row in events:
            self.events.append(
                {
                    "event_id": row["event_id"],
                    "scope_id": row["scope_id"],
                    "product_id": row["product_id"],
                    "listing_id": row.get("listing_id"),
                    "draft_id": row.get("draft_id"),
                    "kind": row["kind"],
                    "detail": dict(row.get("detail") or {}),
                    "created_at": _iso(_now()),
                }
            )
        return {"committed": True}


_STORE: GenerationStore | None = None


def bind_store(store: GenerationStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store() -> GenerationStore:
    if _STORE is not None:
        return _STORE
    return PostgresGenerationStore()


def _resolve_review_store(review_store: Any | None) -> Any:
    return review_store if review_store is not None else evidence_review._resolve_store()


def _resolve_listing_source(listing_source: Any | None) -> Any:
    return listing_source if listing_source is not None else listings


def _resolve_workflow_store(workflow_store: Any | None) -> Any:
    return (
        workflow_store
        if workflow_store is not None
        else understanding_workflow._resolve_store()
    )


# --- 结果与视图 ---------------------------------------------------------


@dataclass
class GenerationOutcome:
    """一次生成协调的完整结果：HTTP 状态码、响应体与是否成功。

    ``plan`` 只在只读阶段成功时存在，供提交阶段复用；它不进响应体。
    """

    status_code: int
    body: dict[str, Any]
    succeeded: bool
    plan: "GenerationPlan | None" = None


@dataclass
class GenerationPlan:
    """一次生成计划：只读阶段的全部结论，提交前必须重读事实复核。"""

    scope_id: str
    product_id: str
    listing_id: str
    listing_revision: int
    fact_revision: int
    input_version: str | None
    input_generation: int | None
    input_digest: str
    generation_input: dict[str, Any]
    fields: list[dict[str, Any]]
    violations: list[dict[str, Any]]
    cited_facts: dict[str, dict[str, Any]]
    excluded_facts: list[dict[str, Any]]
    gate: dict[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "scope_id": self.scope_id,
            "product_id": self.product_id,
            "listing_id": self.listing_id,
            "listing_revision": self.listing_revision,
            "fact_revision": self.fact_revision,
            "input_version": self.input_version,
            "input_generation": self.input_generation,
            "input_digest": self.input_digest,
            "generation_input": self.generation_input,
            "fields": self.fields,
            "violations": self.violations,
            "cited_fact_ids": sorted(self.cited_facts),
            "excluded_facts": self.excluded_facts,
            "gate": self.gate,
        }


def _guarantees() -> dict[str, Any]:
    """结构性保证：生成只产出待核验候选，不确认事实、不批准、不改 SKU 与价格。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "auto_approve": AUTO_APPROVE,
        "human_only": HUMAN_ONLY,
        "machine_may_confirm": False,
        "machine_may_approve": False,
        "listing_approved": False,
        "approved_for_export": False,
        "result_is_candidate": True,
        "may_change_sku": False,
        "may_change_price": False,
        "may_overwrite_human_decisions": False,
        "passes_purchase_quote": False,
        "passes_unverified_claims": False,
        "out_of_scope_citation_is_usable": False,
        "incomplete_structure_is_usable": False,
        "overwrites_newer_values": False,
        "scope_expansion": "none",
    }


def _draft_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "draft_id": row["draft_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "listing_id": row["listing_id"],
        "version": int(row["version"]),
        "status": row["status"],
        "status_label": DRAFT_STATUS_LABELS.get(row["status"], row["status"]),
        "usable": bool(row["usable"]),
        "approved": bool(row["approved"]),
        "listing_approved": bool(row["listing_approved"]),
        "approved_for_export": bool(row["approved_for_export"]),
        "mode": row["mode"],
        "market": row["market"],
        "language": row["language"],
        "style": row["style"],
        "prompt_template_version": row["prompt_template_version"],
        "output_contract_version": row["output_contract_version"],
        "attribute_template_version": row["attribute_template_version"],
        "input_version": row.get("input_version"),
        "fact_revision": int(row["fact_revision"]),
        "listing_revision": int(row["listing_revision"]),
        "input_digest": row["input_digest"],
        "generation_input": dict(row.get("generation_input") or {}),
        "content": dict(row.get("content") or {}),
        "violations": list(row.get("violations") or []),
        "rejected_reason": row.get("rejected_reason"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _citation_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "citation_id": row["citation_id"],
        "draft_id": row["draft_id"],
        "listing_id": row["listing_id"],
        "field": row["field"],
        "position": int(row["position"]),
        "statement": row["statement"],
        "applies_to_kind": row["applies_to_kind"],
        "applies_to_sku_ids": list(row.get("applies_to_sku_ids") or []),
        "fact_id": row["fact_id"],
        "fact_revision": int(row["fact_revision"]),
        "attribute": row["attribute"],
        "caliber": row["caliber"],
        "scope": row["scope"],
        "scope_key": row["scope_key"],
        "applicable_sku_ids": list(row.get("applicable_sku_ids") or []),
        "value": row["value"],
        "unit": row.get("unit"),
        "created_at": row.get("created_at"),
    }


def _impact_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "impact_id": row["impact_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "listing_id": row["listing_id"],
        "draft_id": row["draft_id"],
        "field": row["field"],
        "fact_id": row["fact_id"],
        "fact_revision": int(row["fact_revision"]),
        "attribute": row["attribute"],
        "caliber": row["caliber"],
        "scope_key": row["scope_key"],
        "source_kind": row["source_kind"],
        "source_id": row["source_id"],
        "reason": row["reason"],
        "status": row["status"],
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _event_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": row["event_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "listing_id": row.get("listing_id"),
        "draft_id": row.get("draft_id"),
        "kind": row["kind"],
        "detail": dict(row.get("detail") or {}),
        "created_at": row.get("created_at"),
    }


def _error(code: str, message: str, status_code: int, **extra: Any) -> GenerationOutcome:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra)
    body["guarantees"] = _guarantees()
    return GenerationOutcome(status_code, body, False)


def _event(
    *,
    scope_id: str,
    product_id: str,
    kind: str,
    listing_id: str | None = None,
    draft_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_id": f"lge-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": listing_id,
        "draft_id": draft_id,
        "kind": kind,
        "detail": dict(detail or {}),
    }


def _history(
    active_store: GenerationStore,
    scope_id: str,
    product_id: str,
    listing_id: str | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    rows = active_store.list_events(scope_id, product_id, listing_id)
    return [_event_view(row) for row in rows[-int(limit) :]]


# --- 事实筛选 -----------------------------------------------------------


def _fact_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(row["attribute"]),
        str(row["caliber"]),
        str(row["scope_key"]),
    )


def _effective_facts(facts: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    """每个（属性、口径、适用范围键）只取**当前修订**：修订号最大的那条。"""
    current: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in facts:
        if not bool(row.get("confirmed")):
            continue
        key = _fact_key(row)
        previous = current.get(key)
        if previous is None or int(row["revision"]) > int(previous["revision"]):
            current[key] = row
    return current


def _forbidden_keys(payload: Any) -> list[str]:
    """递归扫描生成输入的键；命中禁用词即视为采购报价或供货条件泄漏。"""
    found: list[str] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            name = str(key).lower()
            if any(token in name for token in FORBIDDEN_INPUT_KEY_TOKENS):
                found.append(str(key))
            found.extend(_forbidden_keys(value))
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            found.extend(_forbidden_keys(item))
    return found


def _fact_exclusion(row: dict[str, Any]) -> str | None:
    """返回排除理由；``None`` 表示该事实可以进入生成输入。

    禁用键扫描跳过 ``evidence``：证据里的 ``quote`` 是原文引用，不是采购报价。
    """
    attribute = str(row.get("attribute") or "")
    field_code = row.get("field_code")
    scanned = {key: value for key, value in row.items() if key != "evidence"}
    if _forbidden_keys(scanned):
        return EXCLUDE_FORBIDDEN_FIELD
    if not bool(row.get("confirmed")):
        return EXCLUDE_NOT_CONFIRMED
    if bool(row.get("needs_recheck")):
        return EXCLUDE_NEEDS_RECHECK
    if not list(row.get("evidence") or []):
        return EXCLUDE_NO_EVIDENCE
    if str(row.get("scope") or "") == nc.SCOPE_UNKNOWN or str(row.get("scope_key") or "") == "unknown":
        # 范围未知的取值适用集合恒为空：不得说成整款，也不得说成任一规格。
        return EXCLUDE_SCOPE_UNKNOWN
    if attribute in ALLOWED_CLAIM_ATTRIBUTES:
        return None
    if field_code in ALLOWED_FIELD_CODES:
        return None
    return EXCLUDE_FIELD_NOT_ALLOWED


def _fact_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "fact_id": row["fact_id"],
        "revision": int(row["revision"]),
        "field_code": row.get("field_code"),
        "attribute": row["attribute"],
        "caliber": row["caliber"],
        "scope": row["scope"],
        "scope_key": row["scope_key"],
        "applicable_sku_ids": _sku_ids(row.get("applicable_sku_ids")),
        "value": row["value"],
        "unit": row.get("unit"),
        "evidence_count": len(list(row.get("evidence") or [])),
        "decision_id": row.get("decision_id"),
    }


def _excluded_view(row: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "fact_id": row["fact_id"],
        "revision": int(row["revision"]),
        "attribute": row["attribute"],
        "caliber": row["caliber"],
        "scope": row["scope"],
        "scope_key": row["scope_key"],
        "applicable_sku_ids": _sku_ids(row.get("applicable_sku_ids")),
        "value": row["value"],
        "unit": row.get("unit"),
        "reason": reason,
    }


# --- 渲染 ---------------------------------------------------------------


def _translate(value: Any) -> str:
    text_value = str(value or "")
    for token, english in _VALUE_TOKENS:
        text_value = text_value.replace(token, english)
    return " ".join(text_value.split())


def _renderable(value: Any) -> bool:
    """渲染后不得残留中文：英文刊登稿不允许夹带未翻译的原文。"""
    return not _CJK_RE.search(_translate(value))


def _fact_label(row: dict[str, Any]) -> str | None:
    attribute = str(row.get("attribute") or "")
    if attribute in _CLAIM_EN:
        return _CLAIM_EN[attribute]
    field_code = row.get("field_code")
    if field_code is None:
        return None
    return _FIELD_EN.get(str(field_code))


def _fact_phrase(row: dict[str, Any]) -> str | None:
    """把一条事实渲染成英文短语；无法渲染时返回 ``None``（不猜测、不音译）。"""
    label = _fact_label(row)
    if label is None:
        return None
    value = _translate(row.get("value"))
    if not value:
        return None
    unit = _text(row.get("unit"), 20)
    if unit:
        return f"{label} {value} {unit}"
    return f"{label} {value}"


def _fact_sentence(row: dict[str, Any]) -> str | None:
    """整款句子：``标签: 取值 单位.``；无法渲染时返回 ``None``。"""
    phrase = _fact_phrase(row)
    if phrase is None:
        return None
    label = _fact_label(row)
    assert label is not None  # noqa: S101 - _fact_phrase 已校验
    return f"{label}: {phrase[len(label) + 1 :]}."


def _variant_label(variant: dict[str, Any]) -> str | None:
    options = variant.get("options") or []
    parts: list[str] = []
    for option in options:
        if not isinstance(option, dict):
            continue
        name = _text(option.get("name"), 40)
        value = _translate(option.get("value"))
        if not value or _CJK_RE.search(value):
            return None
        parts.append(value if not name else f"{name} {value}")
    if not parts:
        return None
    return " / ".join(parts)


def _statement(
    text_value: str, fact_ids: list[str], applies_to_kind: str, sku_ids: list[str] | None = None
) -> dict[str, Any]:
    return {
        "text": text_value,
        "fact_ids": list(fact_ids),
        "applies_to_kind": applies_to_kind,
        "applies_to_sku_ids": list(sku_ids or []),
    }


def _compose(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """本地确定性回放夹具：只由允许字段、有效事实与选项拼出英文分字段稿。

    具体规格的取值只写在具体规格的句子里；整款句子只引用整款事实。
    """
    facts = list(payload.get("facts") or [])
    variants = list((payload.get("listing") or {}).get("variants") or [])

    product_facts = sorted(
        (row for row in facts if row["scope"] == nc.SCOPE_PRODUCT),
        key=lambda row: (str(row.get("field_code") or ""), row["fact_id"]),
    )
    sku_facts = sorted(
        (row for row in facts if row["scope"] in (nc.SCOPE_SKU, nc.SCOPE_SKU_SUBSET)),
        key=lambda row: (str(row.get("field_code") or ""), row["scope_key"], row["fact_id"]),
    )

    title: list[dict[str, Any]] = []
    body: list[dict[str, Any]] = []
    bullets: list[dict[str, Any]] = []

    for row in product_facts:
        sentence = _fact_sentence(row)
        if sentence is None:
            continue
        attribute = str(row["attribute"])
        if attribute in _CLAIM_EN:
            title.append(
                _statement(
                    f"{_translate(row['value'])} finish", [row["fact_id"]], "product"
                )
            )
            body.append(_statement(sentence, [row["fact_id"]], "product"))
            continue
        if row.get("field_code") == "fabric_type":
            title.append(
                _statement(f"{_translate(row['value'])} backpack", [row["fact_id"]], "product")
            )
        body.append(_statement(sentence, [row["fact_id"]], "product"))

    for variant in sorted(variants, key=lambda item: str(item.get("sku_id") or "")):
        sku_id = str(variant.get("sku_id") or "")
        if not sku_id:
            continue
        label = _variant_label(variant)
        if label is None:
            continue
        for row in sku_facts:
            if sku_id not in _sku_ids(row.get("applicable_sku_ids")):
                continue
            phrase = _fact_phrase(row)
            if phrase is None:
                continue
            bullets.append(
                _statement(
                    f"{label} ({sku_id}): {phrase}.",
                    [row["fact_id"]],
                    "sku",
                    [sku_id],
                )
            )

    return [
        {"field": "title", "statements": title},
        {"field": "body", "statements": body},
        {"field": "bullets", "statements": bullets},
    ]


def _replay_generate(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """按能力、提示词版本、输出契约版本与输入摘要匹配本地回放；未命中返回 ``None``。"""
    if payload.get("capability") != CAPABILITY:
        return None
    if payload.get("mode") != GENERATION_MODE:
        return None
    if payload.get("prompt_template_version") != PROMPT_TEMPLATE_VERSION:
        return None
    if payload.get("output_contract_version") != OUTPUT_CONTRACT_VERSION:
        return None
    if payload.get("market") != MARKET or payload.get("language") != LANGUAGE:
        return None
    if payload.get("style") not in VALID_STYLES:
        return None
    if not isinstance(payload.get("facts"), list) or not payload["facts"]:
        return None
    return _compose(payload)


# --- 校验 ---------------------------------------------------------------


def _strength_of(attribute: str, value: str) -> int | None:
    return _CLAIM_STRENGTH_BY_VALUE.get((attribute, value))


def _max_strength(text_value: str) -> int:
    lowered = " ".join(str(text_value or "").lower().split())
    best = -1
    for strength, tokens in _STRENGTH_TOKENS:
        for token in tokens:
            if token in lowered:
                best = max(best, strength)
    return best


def _violation(code: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": message}
    item.update(extra)
    return item


def _sku_only_tokens(facts: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """具体规格取值的文本指纹：整款句子里出现即视为把规格值说成整款。"""
    tokens: list[tuple[str, str]] = []
    for row in facts:
        if row["scope"] not in (nc.SCOPE_SKU, nc.SCOPE_SKU_SUBSET):
            continue
        unit = _text(row.get("unit"), 20)
        value = _text(row.get("value"), MAX_VALUE_LENGTH)
        if not value:
            continue
        for form in (f"{value} {unit}".strip(), f"{value}{unit}".strip()):
            normalized = " ".join(form.lower().split())
            if normalized:
                tokens.append((row["fact_id"], normalized))
    return tokens


def _verify_fields(
    fields: Any,
    facts_by_id: dict[str, dict[str, Any]],
    allowed_facts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """结构、引用、适用范围、声明强度与金额的整束校验；任何一条不过即不可用。"""
    violations: list[dict[str, Any]] = []
    if not isinstance(fields, list) or not fields:
        return [_violation(INCOMPLETE_STRUCTURE_CODE, "生成结果缺少分字段结构")]

    names = [str(item.get("field")) for item in fields if isinstance(item, dict)]
    if sorted(names) != sorted(("title", "body", "bullets")):
        violations.append(
            _violation(
                INCOMPLETE_STRUCTURE_CODE,
                "生成结果必须恰好包含标题、正文与卖点三个字段",
                fields=names,
            )
        )

    sku_tokens = _sku_only_tokens(allowed_facts)
    seen_fields: set[str] = set()
    for block in fields:
        if not isinstance(block, dict):
            violations.append(_violation(INCOMPLETE_STRUCTURE_CODE, "字段结构不是对象"))
            continue
        name = str(block.get("field"))
        if name in seen_fields:
            violations.append(
                _violation(INCOMPLETE_STRUCTURE_CODE, "字段重复", field=name)
            )
        seen_fields.add(name)
        statements = block.get("statements")
        if not isinstance(statements, list) or not statements:
            violations.append(
                _violation(INCOMPLETE_STRUCTURE_CODE, "字段没有可用句子", field=name)
            )
            continue
        if name == "bullets" and len(statements) > MAX_BULLETS:
            violations.append(
                _violation(
                    INCOMPLETE_STRUCTURE_CODE,
                    "卖点条数超出上限",
                    field=name,
                    count=len(statements),
                )
            )
        for position, item in enumerate(statements):
            if not isinstance(item, dict):
                violations.append(
                    _violation(
                        INCOMPLETE_STRUCTURE_CODE, "句子结构不是对象", field=name, position=position
                    )
                )
                continue
            text_value = _text(item.get("text"), MAX_STATEMENT_LENGTH + 1)
            if not text_value:
                violations.append(
                    _violation(
                        INCOMPLETE_STRUCTURE_CODE, "句子为空", field=name, position=position
                    )
                )
                continue
            if len(text_value) > MAX_STATEMENT_LENGTH:
                violations.append(
                    _violation(
                        INCOMPLETE_STRUCTURE_CODE,
                        "句子超出长度上限",
                        field=name,
                        position=position,
                    )
                )
            fact_ids = item.get("fact_ids")
            if not isinstance(fact_ids, list) or not fact_ids:
                violations.append(
                    _violation(
                        INCOMPLETE_STRUCTURE_CODE,
                        "每条句子都必须引用至少一条已确认事实",
                        field=name,
                        position=position,
                    )
                )
                continue
            if len(set(fact_ids)) != len(fact_ids):
                violations.append(
                    _violation(
                        INCOMPLETE_STRUCTURE_CODE,
                        "同一条句子重复引用同一条事实",
                        field=name,
                        position=position,
                    )
                )
            kind = str(item.get("applies_to_kind") or "")
            applies = _sku_ids(item.get("applies_to_sku_ids"))
            if kind not in ("product", "sku"):
                violations.append(
                    _violation(
                        INCOMPLETE_STRUCTURE_CODE,
                        "句子必须声明适用范围",
                        field=name,
                        position=position,
                    )
                )
                continue
            if kind == "sku" and not applies:
                violations.append(
                    _violation(
                        INCOMPLETE_STRUCTURE_CODE,
                        "规格句子必须写明适用规格",
                        field=name,
                        position=position,
                    )
                )
                continue
            if kind == "product" and applies:
                violations.append(
                    _violation(
                        INCOMPLETE_STRUCTURE_CODE,
                        "整款句子不得附带规格列表",
                        field=name,
                        position=position,
                    )
                )

            if _PRICE_RE.search(text_value):
                violations.append(
                    _violation(
                        PRICE_IN_COPY_CODE,
                        "刊登稿不得出现任何金额",
                        field=name,
                        position=position,
                    )
                )

            lowered = text_value.lower()
            for token in UNSUPPORTED_MARKETING_TOKENS:
                if token in lowered:
                    violations.append(
                        _violation(
                            UNSUPPORTED_MARKETING_CODE,
                            "出现没有任何已确认事实支撑的营销承诺",
                            field=name,
                            position=position,
                            token=token,
                        )
                    )

            cited: list[dict[str, Any]] = []
            for fact_id in fact_ids:
                row = facts_by_id.get(str(fact_id))
                if row is None:
                    violations.append(
                        _violation(
                            CITATION_NOT_CURRENT_CODE,
                            "引用的事实不在当前修订的有效事实里",
                            field=name,
                            position=position,
                            fact_id=str(fact_id),
                        )
                    )
                    continue
                cited.append(row)
                if kind == "product" and row["scope"] != nc.SCOPE_PRODUCT:
                    violations.append(
                        _violation(
                            SCOPE_OVERREACH_CODE,
                            "整款句子引用了只属于具体规格或范围未知的事实",
                            field=name,
                            position=position,
                            fact_id=str(fact_id),
                            scope=row["scope"],
                        )
                    )
                if kind == "sku":
                    covered = set(_sku_ids(row.get("applicable_sku_ids")))
                    if not set(applies) <= covered:
                        violations.append(
                            _violation(
                                SCOPE_OVERREACH_CODE,
                                "规格句子引用的事实不覆盖该规格",
                                field=name,
                                position=position,
                                fact_id=str(fact_id),
                                applies_to_sku_ids=applies,
                            )
                        )

            if kind == "product":
                normalized = " ".join(lowered.split())
                compact = normalized.replace(" ", "")
                cited_ids = {str(row["fact_id"]) for row in cited}
                for fact_id, token in sku_tokens:
                    if fact_id in cited_ids:
                        continue
                    if token in normalized or token.replace(" ", "") in compact:
                        violations.append(
                            _violation(
                                SCOPE_OVERREACH_CODE,
                                "整款句子里出现了只属于具体规格的取值",
                                field=name,
                                position=position,
                                fact_id=fact_id,
                                token=token,
                            )
                        )

            claim_rows = [
                row
                for row in cited
                if str(row["attribute"]) in ALLOWED_CLAIM_ATTRIBUTES
            ]
            strongest = _max_strength(text_value)
            if strongest >= 1 and not claim_rows:
                violations.append(
                    _violation(
                        UNCITED_CLAIM_CODE,
                        "性能声明没有引用任何已确认的声明型事实",
                        field=name,
                        position=position,
                    )
                )
            for row in claim_rows:
                allowed = _strength_of(str(row["attribute"]), str(row["value"]))
                if allowed is None:
                    violations.append(
                        _violation(
                            CLAIM_OVERREACH_CODE,
                            "已确认声明的强度未知，不得据此写文案",
                            field=name,
                            position=position,
                            fact_id=str(row["fact_id"]),
                        )
                    )
                    continue
                if strongest > allowed:
                    violations.append(
                        _violation(
                            CLAIM_OVERREACH_CODE,
                            "文案强度超过已确认声明支持的那一档",
                            field=name,
                            position=position,
                            fact_id=str(row["fact_id"]),
                            confirmed_value=str(row["value"]),
                            allowed_strength=allowed,
                            found_strength=strongest,
                        )
                    )

    title_text = " ".join(
        _text(item.get("text"), MAX_STATEMENT_LENGTH)
        for block in fields
        if isinstance(block, dict) and block.get("field") == "title"
        for item in (block.get("statements") or [])
        if isinstance(item, dict)
    )
    if not title_text:
        violations.append(_violation(INCOMPLETE_STRUCTURE_CODE, "标题为空"))
    elif len(title_text) > MAX_TITLE_LENGTH:
        violations.append(
            _violation(
                INCOMPLETE_STRUCTURE_CODE,
                "标题超出长度上限",
                length=len(title_text),
            )
        )

    return violations


def _content_from_fields(fields: list[dict[str, Any]]) -> dict[str, Any]:
    def texts(name: str) -> list[str]:
        for block in fields:
            if isinstance(block, dict) and block.get("field") == name:
                return [
                    _text(item.get("text"), MAX_STATEMENT_LENGTH)
                    for item in (block.get("statements") or [])
                    if isinstance(item, dict)
                ]
        return []

    return {
        "title": ", ".join(texts("title")).strip(),
        "body": "\n".join(texts("body")).strip(),
        "bullets": texts("bullets"),
    }


# --- 生成前闸门 ---------------------------------------------------------


def _gate(
    *,
    states: list[dict[str, Any]],
    facts: list[dict[str, Any]],
    observations: list[dict[str, Any]],
) -> dict[str, Any]:
    """生成前校验阻断项、等待项、待复核观测与待复核事实。"""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in states:
        key = (str(row["product_id"]), str(row["issue_key"]))
        current = latest.get(key)
        if current is None or int(row["occurrence"]) > int(current["occurrence"]):
            latest[key] = row
    rows = list(latest.values())
    open_rows = [row for row in rows if row["status"] not in evidence_review.RESOLVED_STATUSES]
    blocking = [row for row in open_rows if bool(row["blocking"])]
    waiting = [row for row in rows if row["status"] == evidence_review.ISSUE_WAITING]
    recheck = [row for row in rows if row["status"] == evidence_review.ISSUE_RECHECK_REQUIRED]
    pending_observations = [
        row
        for row in observations
        if str(row["status"]) == evidence_review.OBS_STATUS_PENDING_REVIEW
    ]
    facts_needing_recheck = [row for row in facts if bool(row["needs_recheck"])]
    return {
        "blocking_open": len(blocking),
        "waiting": len(waiting),
        "recheck_required": len(recheck),
        "pending_observations": len(pending_observations),
        "facts_needing_recheck": len(facts_needing_recheck),
        "blocking_issue_keys": sorted({str(row["issue_key"]) for row in blocking}),
        "waiting_issue_keys": sorted({str(row["issue_key"]) for row in waiting}),
        "pending_observation_ids": sorted(
            str(row["observation_id"]) for row in pending_observations
        ),
        "recheck_fact_ids": sorted(str(row["fact_id"]) for row in facts_needing_recheck),
        "ready": not (
            blocking or waiting or recheck or pending_observations or facts_needing_recheck
        ),
    }


def _required_coverage(
    allowed: list[dict[str, Any]], variant_sku_ids: list[str]
) -> dict[str, Any]:
    """必填字段覆盖：整款字段要有整款事实，规格字段要覆盖每一个在册变体。"""
    missing: list[dict[str, Any]] = []
    covered: list[str] = []
    for template in attributes.TEMPLATE_FIELDS:
        if not bool(template["required"]):
            continue
        code = str(template["attribute_code"])
        level = str(template["applicable_level"])
        rows = [row for row in allowed if str(row.get("field_code")) == code]
        if level == "product":
            if any(row["scope"] == nc.SCOPE_PRODUCT for row in rows):
                covered.append(code)
            else:
                missing.append({"field_code": code, "level": level, "missing_sku_ids": []})
            continue
        have = set()
        for row in rows:
            have.update(_sku_ids(row.get("applicable_sku_ids")))
        gap = [sku_id for sku_id in variant_sku_ids if sku_id not in have]
        if gap:
            missing.append(
                {"field_code": code, "level": level, "missing_sku_ids": sorted(gap)}
            )
        else:
            covered.append(code)
    return {"covered": sorted(covered), "missing": missing, "complete": not missing}


def _unrenderable(allowed: list[dict[str, Any]], variants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    for row in allowed:
        if _fact_label(row) is None:
            problems.append(
                {"kind": "fact_label", "fact_id": row["fact_id"], "value": row["value"]}
            )
            continue
        if not _renderable(row.get("value")) or not _renderable(row.get("unit")):
            problems.append(
                {"kind": "fact_value", "fact_id": row["fact_id"], "value": row["value"]}
            )
    for variant in variants:
        if _variant_label(variant) is None:
            problems.append(
                {
                    "kind": "variant_options",
                    "sku_id": str(variant.get("sku_id") or ""),
                    "options": list(variant.get("options") or []),
                }
            )
    return problems


# --- 只读阶段：计划 -----------------------------------------------------


def _listing_view(record: Any) -> dict[str, Any]:
    return {
        "listing_id": str(getattr(record, "listing_id", "")),
        "handle": str(getattr(record, "handle", "")),
        "market": str(getattr(record, "market", MARKET)),
        "channel": str(getattr(record, "channel", CHANNEL)),
        "status": str(getattr(record, "status", "")),
        "revision": int(getattr(record, "revision", 0) or 0),
        "variants": [
            {
                "sku_id": str(variant.get("sku_id") or ""),
                "options": [
                    {
                        "name": str(option.get("name") or ""),
                        "value": str(option.get("value") or ""),
                    }
                    for option in (variant.get("options") or [])
                    if isinstance(option, dict)
                ],
            }
            for variant in (getattr(record, "variants", ()) or ())
            if isinstance(variant, dict)
        ],
    }


def plan_generation(
    *,
    scope_id: str,
    product_id: str,
    listing_id: str | None = None,
    thread_id: str | None = None,
    style: str = STYLE,
    store: GenerationStore | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
    workflow_store: Any | None = None,
) -> GenerationOutcome:
    """只读阶段：校验闸门、构造生成输入、匹配回放并整束校验；不产生任何写入。"""
    active_store = store if store is not None else _resolve_store()
    active_review = _resolve_review_store(review_store)
    active_listings = _resolve_listing_source(listing_source)

    if style not in VALID_STYLES:
        return _error(OUTPUT_INVALID_CODE, "不支持的文案风格", 422, style=style)

    record = active_listings.find_listing_by_product(scope_id, product_id)
    if record is None:
        return _error(LISTING_NOT_FOUND_CODE, "该商品还没有模拟美国站刊登", 404)
    listing_view = _listing_view(record)
    if listing_id is not None and str(listing_id) != listing_view["listing_id"]:
        return _error(LISTING_NOT_FOUND_CODE, "指定的刊登不属于该商品", 404)

    input_version: str | None = None
    input_generation: int | None = None
    if thread_id:
        snapshot = understanding_workflow.get_thread_snapshot(
            scope_id=scope_id,
            product_id=product_id,
            thread_id=thread_id,
            store=_resolve_workflow_store(workflow_store),
        )
        if snapshot is None:
            return _error(THREAD_NOT_FOUND_CODE, "指定的工作流线程不存在", 404)
        input_version = str(snapshot.get("input_version") or "") or None
        input_generation = int(snapshot.get("input_generation") or 0) or None
        newer = _resolve_workflow_store(workflow_store).newer_thread(
            str(snapshot.get("task_id") or ""), int(snapshot.get("input_generation") or 0)
        )
        if newer is not None:
            return _error(
                FACTS_CHANGED_CODE,
                "已有更新的输入代次：旧线程不能用于生成",
                409,
                newer_thread_id=str(newer["thread_id"]),
                overwrites_newer_values=False,
            )

    profile = active_review.get_profile(scope_id, product_id)
    fact_revision = int((profile or {}).get("revision") or 0)
    facts = active_review.list_facts(scope_id, product_id)
    states = active_review.list_issue_states(scope_id, product_id)
    observations = active_review.list_observations(scope_id, product_id)

    gate = _gate(states=states, facts=facts, observations=observations)
    if gate["blocking_open"]:
        return _error(
            BLOCKING_ISSUES_OPEN_CODE,
            "仍有未处理的阻断项，不能生成刊登稿",
            409,
            gate=gate,
        )
    if gate["waiting"] or gate["recheck_required"]:
        return _error(
            ISSUES_WAITING_CODE,
            "仍有问题在等待补充或复查，不能生成刊登稿",
            409,
            gate=gate,
        )
    if gate["pending_observations"]:
        return _error(
            OBSERVATIONS_PENDING_CODE,
            "再次导入的新证据尚未复核，不能生成刊登稿",
            409,
            gate=gate,
        )
    if gate["facts_needing_recheck"]:
        return _error(
            FACTS_NEED_RECHECK_CODE,
            "已有事实被标记为待复核，不能生成刊登稿",
            409,
            gate=gate,
        )

    effective = _effective_facts(facts)
    allowed: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for row in sorted(effective.values(), key=lambda item: str(item["fact_id"])):
        reason = _fact_exclusion(row)
        if reason is None:
            allowed.append(_fact_payload(row))
        else:
            excluded.append(_excluded_view(row, reason))

    variant_sku_ids = [item["sku_id"] for item in listing_view["variants"] if item["sku_id"]]
    coverage = _required_coverage(allowed, variant_sku_ids)
    if not coverage["complete"]:
        return _error(
            REQUIRED_FACTS_MISSING_CODE,
            "生成所需的事实尚未就绪",
            422,
            coverage=coverage,
            excluded_facts=excluded,
        )

    problems = _unrenderable(allowed, listing_view["variants"])
    if problems:
        return _error(
            UNRENDERABLE_VALUE_CODE,
            "存在无法渲染成英文的取值或选项，不猜测、不音译",
            422,
            unrenderable=problems,
        )

    generation_input: dict[str, Any] = {
        "capability": CAPABILITY,
        "mode": GENERATION_MODE,
        "market": MARKET,
        "language": LANGUAGE,
        "style": style,
        "prompt_template_version": PROMPT_TEMPLATE_VERSION,
        "output_contract_version": OUTPUT_CONTRACT_VERSION,
        "attribute_template_version": attributes.CURRENT_TEMPLATE_VERSION,
        "input_version": input_version,
        "input_generation": input_generation,
        "fact_revision": fact_revision,
        "listing": listing_view,
        "options": [
            {"sku_id": item["sku_id"], "options": item["options"]}
            for item in listing_view["variants"]
        ],
        "facts": sorted(allowed, key=lambda row: str(row["fact_id"])),
    }

    forbidden = _forbidden_keys(generation_input)
    if forbidden:
        return _error(
            FORBIDDEN_INPUT_FIELD_CODE,
            "生成输入包含采购报价或供货条件字段，整束不构造",
            422,
            forbidden_keys=sorted(set(forbidden)),
        )

    input_digest = _digest(_canonical_json(generation_input).encode("utf-8"))
    fields = _replay_generate(generation_input)
    if fields is None:
        return _error(
            REPLAY_MISS_CODE,
            "没有匹配的回放夹具，请更换样本或停止",
            409,
            options=list(REPLAY_MISS_OPTIONS),
            input_digest=input_digest,
        )

    facts_by_id = {str(row["fact_id"]): row for row in allowed}
    violations = _verify_fields(fields, facts_by_id, allowed)
    cited_ids = {
        str(fact_id)
        for block in fields
        if isinstance(block, dict)
        for item in (block.get("statements") or [])
        if isinstance(item, dict)
        for fact_id in (item.get("fact_ids") or [])
    }
    cited_facts = {
        fact_id: facts_by_id[fact_id] for fact_id in cited_ids if fact_id in facts_by_id
    }

    plan = GenerationPlan(
        scope_id=scope_id,
        product_id=product_id,
        listing_id=listing_view["listing_id"],
        listing_revision=listing_view["revision"],
        fact_revision=fact_revision,
        input_version=input_version,
        input_generation=input_generation,
        input_digest=input_digest,
        generation_input=generation_input,
        fields=fields,
        violations=violations,
        cited_facts=cited_facts,
        excluded_facts=excluded,
        gate=gate,
    )
    return GenerationOutcome(
        200,
        {
            "generation_version": GENERATION_VERSION,
            "capability": CAPABILITY,
            "mode": GENERATION_MODE,
            "model": REPLAY_MODEL_ID,
            "display_name": REPLAY_DISPLAY_NAME,
            "scope_id": scope_id,
            "product_id": product_id,
            "listing_id": plan.listing_id,
            "plan": plan.to_payload(),
            "coverage": coverage,
            "guarantees": _guarantees(),
        },
        True,
        plan,
    )


# --- 写阶段：提交 -------------------------------------------------------


def _cited_ids(fields: Any) -> set[str]:
    return {
        str(fact_id)
        for block in fields if isinstance(block, dict)
        for item in (block.get("statements") or []) if isinstance(item, dict)
        for fact_id in (item.get("fact_ids") or [])
    }


def _recheck_before_commit(
    plan: GenerationPlan, active_review: Any
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """提交前重读事实修订与档案修订；任何变化都让本次结果作废。

    返回（漂移说明, 当前允许字段的生成输入事实）。漂移非空时提交阶段必须零写入。
    """
    profile = active_review.get_profile(plan.scope_id, plan.product_id)
    current_revision = int((profile or {}).get("revision") or 0)
    if current_revision != int(plan.fact_revision):
        return (
            {
                "reason": "profile_revision_changed",
                "planned_revision": int(plan.fact_revision),
                "current_revision": current_revision,
            },
            [],
        )

    facts = active_review.list_facts(plan.scope_id, plan.product_id)
    states = active_review.list_issue_states(plan.scope_id, plan.product_id)
    observations = active_review.list_observations(plan.scope_id, plan.product_id)
    gate = _gate(states=states, facts=facts, observations=observations)
    if not gate["ready"]:
        return {"reason": "gate_no_longer_ready", "gate": gate}, []

    effective = _effective_facts(facts)
    by_id = {str(row["fact_id"]): row for row in facts}
    wanted = set(plan.cited_facts) | _cited_ids(plan.fields)
    for fact_id in sorted(wanted):
        row = by_id.get(fact_id)
        if row is None:
            return {"reason": "cited_fact_missing", "fact_id": fact_id}, []
        if not bool(row.get("confirmed")) or bool(row.get("needs_recheck")):
            return {"reason": "cited_fact_no_longer_valid", "fact_id": fact_id}, []
        planned = plan.cited_facts.get(fact_id)
        if planned is not None and int(row["revision"]) != int(planned["revision"]):
            return (
                {
                    "reason": "cited_fact_revision_changed",
                    "fact_id": fact_id,
                    "planned_revision": int(planned["revision"]),
                    "current_revision": int(row["revision"]),
                },
                [],
            )
        current = effective.get(_fact_key(row))
        if current is None or str(current["fact_id"]) != fact_id:
            return (
                {
                    "reason": "cited_fact_not_current_revision",
                    "fact_id": fact_id,
                    "current_fact_id": None if current is None else str(current["fact_id"]),
                },
                [],
            )

    allowed = [
        _fact_payload(row)
        for row in sorted(effective.values(), key=lambda item: str(item["fact_id"]))
        if _fact_exclusion(row) is None
    ]
    return None, allowed


def _next_version(active_store: GenerationStore, scope_id: str, listing_id: str) -> int:
    rows = active_store.list_drafts(scope_id, None, listing_id)
    return max((int(row["version"]) for row in rows), default=0) + 1


def _citation_rows(
    plan: GenerationPlan, draft_id: str, cited_facts: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for block in plan.fields:
        if not isinstance(block, dict):
            continue
        name = str(block.get("field"))
        for position, item in enumerate(block.get("statements") or []):
            if not isinstance(item, dict):
                continue
            for fact_id in item.get("fact_ids") or []:
                fact = cited_facts.get(str(fact_id))
                if fact is None:
                    continue
                rows.append(
                    {
                        "citation_id": f"lgc-{uuid.uuid4().hex[:16]}",
                        "scope_id": plan.scope_id,
                        "product_id": plan.product_id,
                        "listing_id": plan.listing_id,
                        "draft_id": draft_id,
                        "field": name,
                        "position": int(position),
                        "statement": _text(item.get("text"), MAX_STATEMENT_LENGTH),
                        "applies_to_kind": str(item.get("applies_to_kind") or "product"),
                        "applies_to_sku_ids": _sku_ids(item.get("applies_to_sku_ids")),
                        "fact_id": str(fact["fact_id"]),
                        "fact_revision": int(fact["revision"]),
                        "attribute": str(fact["attribute"]),
                        "caliber": str(fact["caliber"]),
                        "scope": str(fact["scope"]),
                        "scope_key": str(fact["scope_key"]),
                        "applicable_sku_ids": _sku_ids(fact.get("applicable_sku_ids")),
                        "value": str(fact["value"]),
                        "unit": fact.get("unit"),
                    }
                )
    return rows


def commit_generation(
    plan: GenerationPlan,
    *,
    store: GenerationStore | None = None,
    review_store: Any | None = None,
) -> GenerationOutcome:
    """写阶段：重读事实后提交候选版本；越界或残缺的结果只记为不可用的拒绝记录。"""
    active_store = store if store is not None else _resolve_store()
    active_review = _resolve_review_store(review_store)

    drift, allowed = _recheck_before_commit(plan, active_review)
    if drift is not None:
        return _error(
            FACTS_CHANGED_CODE,
            "生成期间事实已变更：本次结果作废，未写入任何记录。",
            409,
            drift=drift,
            overwrites_newer_values=False,
            writes=0,
        )

    # 提交阶段再整束校验一次：即使计划来自别处或被改写，越界与残缺也进不了可用结果。
    facts_by_id = {str(row["fact_id"]): row for row in allowed}
    violations = _verify_fields(plan.fields, facts_by_id, allowed)
    cited_facts = {
        fact_id: facts_by_id[fact_id]
        for fact_id in _cited_ids(plan.fields)
        if fact_id in facts_by_id
    }

    version = _next_version(active_store, plan.scope_id, plan.listing_id)
    draft_id = f"lgd-{uuid.uuid4().hex[:16]}"
    rejected = bool(violations)
    content = _content_from_fields(plan.fields)
    reason = (
        "；".join(sorted({str(item.get("code")) for item in violations}))[:MAX_REASON_LENGTH]
        if rejected
        else None
    )

    existing = [
        row
        for row in active_store.list_drafts(plan.scope_id, plan.product_id, plan.listing_id)
        if row["status"] == DRAFT_CANDIDATE
    ]
    bundle: dict[str, Any] = {
        "drafts": [
            {
                "draft_id": draft_id,
                "scope_id": plan.scope_id,
                "product_id": plan.product_id,
                "listing_id": plan.listing_id,
                "version": version,
                "status": DRAFT_REJECTED if rejected else DRAFT_CANDIDATE,
                "usable": not rejected,
                "approved": False,
                "listing_approved": False,
                "approved_for_export": False,
                "mode": GENERATION_MODE,
                "market": MARKET,
                "language": LANGUAGE,
                "style": str(plan.generation_input.get("style") or STYLE),
                "prompt_template_version": PROMPT_TEMPLATE_VERSION,
                "output_contract_version": OUTPUT_CONTRACT_VERSION,
                "attribute_template_version": attributes.CURRENT_TEMPLATE_VERSION,
                "input_version": plan.input_version,
                "fact_revision": int(plan.fact_revision),
                "listing_revision": int(plan.listing_revision),
                "input_digest": plan.input_digest,
                "generation_input": plan.generation_input,
                "content": content,
                "violations": list(violations),
                "rejected_reason": reason,
            }
        ],
        "citations": _citation_rows(plan, draft_id, cited_facts),
        "events": [
            _event(
                scope_id=plan.scope_id,
                product_id=plan.product_id,
                listing_id=plan.listing_id,
                draft_id=draft_id,
                kind=EVENT_DRAFT_REJECTED if rejected else EVENT_DRAFT_GENERATED,
                detail={
                    "version": version,
                    "fact_revision": int(plan.fact_revision),
                    "input_digest": plan.input_digest,
                    "cited_fact_ids": sorted(cited_facts),
                    "violation_codes": sorted(
                        {str(item.get("code")) for item in violations}
                    ),
                    "usable": not rejected,
                },
            )
        ],
    }
    if not rejected:
        bundle["draft_updates"] = [
            {
                "draft_id": row["draft_id"],
                "expected_status": DRAFT_CANDIDATE,
                "fields": {"status": DRAFT_SUPERSEDED, "usable": False},
            }
            for row in existing
        ]
        bundle["events"].append(
            _event(
                scope_id=plan.scope_id,
                product_id=plan.product_id,
                listing_id=plan.listing_id,
                draft_id=draft_id,
                kind=EVENT_DRAFT_SUPERSEDED,
                detail={
                    "superseded_draft_ids": [row["draft_id"] for row in existing],
                },
            )
        )

    try:
        active_store.commit(bundle)
    except DraftVersionConflictError as exc:
        return _error(
            DRAFT_VERSION_CONFLICT_CODE,
            "同一刊登的该版本号已被占用，本次未写入。",
            409,
            listing_id=exc.listing_id,
            version=exc.version,
            retryable=True,
        )
    except DraftStateChangedError:
        return _error(
            DRAFT_STATE_CHANGED_CODE,
            "草稿状态已被别处改写，本次未写入。",
            409,
            retryable=True,
        )

    stored = active_store.find_draft(plan.scope_id, draft_id)
    citations = active_store.list_citations(plan.scope_id, draft_id)
    return GenerationOutcome(
        200 if not rejected else 422,
        {
            "generation_version": GENERATION_VERSION,
            "capability": CAPABILITY,
            "mode": GENERATION_MODE,
            "model": REPLAY_MODEL_ID,
            "display_name": REPLAY_DISPLAY_NAME,
            "scope_id": plan.scope_id,
            "product_id": plan.product_id,
            "listing_id": plan.listing_id,
            "draft": None if stored is None else _draft_view(stored),
            "citations": [_citation_view(row) for row in citations],
            "excluded_facts": plan.excluded_facts,
            "violations": list(violations),
            "usable": not rejected,
            "approved": False,
            "listing_approved": False,
            "approved_for_export": False,
            "history": _history(active_store, plan.scope_id, plan.product_id, plan.listing_id),
            "guarantees": _guarantees(),
        },
        not rejected,
    )


def generate_listing_draft(
    *,
    scope_id: str,
    product_id: str,
    listing_id: str | None = None,
    thread_id: str | None = None,
    style: str = STYLE,
    store: GenerationStore | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
    workflow_store: Any | None = None,
) -> GenerationOutcome:
    """只读计划 + 提交；任何闸门不通过都在只读阶段返回，不产生写入。"""
    planned = plan_generation(
        scope_id=scope_id,
        product_id=product_id,
        listing_id=listing_id,
        thread_id=thread_id,
        style=style,
        store=store,
        review_store=review_store,
        listing_source=listing_source,
        workflow_store=workflow_store,
    )
    if not planned.succeeded or planned.plan is None:
        return planned
    return commit_generation(planned.plan, store=store, review_store=review_store)


# --- 事实变更影响（任务 28 AC4） ---------------------------------------


IMPACT_SOURCE_OBSERVATION = "reimport_observation"
IMPACT_SOURCE_FACT_RECHECK = "fact_recheck"
SUPPLY_SOURCE_KIND = "supply_change"


def _affected_sources(
    facts: list[dict[str, Any]], observations: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """把待复核观测与待复核事实折成「受影响事实 → 来源」映射。"""
    sources: dict[str, list[dict[str, Any]]] = {}
    for row in observations:
        if str(row["status"]) != evidence_review.OBS_STATUS_PENDING_REVIEW:
            continue
        fact_id = row.get("conflicts_with")
        if not fact_id:
            continue
        sources.setdefault(str(fact_id), []).append(
            {
                "source_kind": IMPACT_SOURCE_OBSERVATION,
                "source_id": str(row["observation_id"]),
                "reason": (
                    f"再次导入给出「{row['attribute_code']}」{row['value']}"
                    f"{row.get('unit') or ''}，与已确认取值不一致，需复核。"
                ),
            }
        )
    for row in facts:
        if not bool(row["needs_recheck"]):
            continue
        sources.setdefault(str(row["fact_id"]), []).append(
            {
                "source_kind": IMPACT_SOURCE_FACT_RECHECK,
                "source_id": f"fact:{row['fact_id']}",
                "reason": "已确认事实被标记为待复核。",
            }
        )
    return sources


def mark_impacts(
    *,
    scope_id: str,
    product_id: str,
    supply_changes: Any = None,
    store: GenerationStore | None = None,
    review_store: Any | None = None,
) -> GenerationOutcome:
    """标出受影响的刊登与字段：旧稿原样保留并标记待更新，内容不重写。

    纯供货变动（价格、库存）只留痕，**不触碰任何草稿内容，也不改变草稿状态**。
    """
    active_store = store if store is not None else _resolve_store()
    active_review = _resolve_review_store(review_store)

    facts = active_review.list_facts(scope_id, product_id)
    observations = active_review.list_observations(scope_id, product_id)
    sources = _affected_sources(facts, observations)

    drafts = active_store.list_drafts(scope_id, product_id)
    impacts: list[dict[str, Any]] = []
    draft_updates: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    touched_listings: dict[str, list[str]] = {}

    for draft in drafts:
        if draft["status"] != DRAFT_CANDIDATE:
            continue
        citations = active_store.list_citations(scope_id, draft["draft_id"])
        hits: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for citation in citations:
            for source in sources.get(str(citation["fact_id"]), []):
                hits.append((citation, source))
        if not hits:
            continue
        for citation, source in hits:
            impacts.append(
                {
                    "impact_id": f"lgi-{uuid.uuid4().hex[:16]}",
                    "scope_id": scope_id,
                    "product_id": product_id,
                    "listing_id": draft["listing_id"],
                    "draft_id": draft["draft_id"],
                    "field": citation["field"],
                    "fact_id": str(citation["fact_id"]),
                    "fact_revision": int(citation["fact_revision"]),
                    "attribute": citation["attribute"],
                    "caliber": citation["caliber"],
                    "scope_key": citation["scope_key"],
                    "source_kind": source["source_kind"],
                    "source_id": source["source_id"],
                    "reason": _text(source["reason"], MAX_REASON_LENGTH),
                    "status": "PENDING",
                }
            )
        fields = sorted({str(citation["field"]) for citation, _source in hits})
        draft_updates.append(
            {
                "draft_id": draft["draft_id"],
                "expected_status": DRAFT_CANDIDATE,
                # 只改状态：标题、正文与卖点原样保留，不重写。
                "fields": {"status": DRAFT_NEEDS_UPDATE, "usable": False},
            }
        )
        touched_listings.setdefault(draft["listing_id"], []).extend(fields)
        events.append(
            _event(
                scope_id=scope_id,
                product_id=product_id,
                listing_id=draft["listing_id"],
                draft_id=draft["draft_id"],
                kind=EVENT_IMPACT_MARKED,
                detail={
                    "affected_fields": fields,
                    "affected_fact_ids": sorted(
                        {str(citation["fact_id"]) for citation, _source in hits}
                    ),
                    "content_rewritten": False,
                    "status": DRAFT_NEEDS_UPDATE,
                },
            )
        )

    normalized_supply: list[dict[str, Any]] = []
    if supply_changes is not None:
        if not isinstance(supply_changes, (list, tuple)):
            return _error(OUTPUT_INVALID_CODE, "供货变动必须是数组", 422)
        for item in supply_changes:
            if not isinstance(item, dict):
                return _error(OUTPUT_INVALID_CODE, "供货变动条目格式不正确", 422)
            normalized_supply.append(
                {
                    "field": _text(item.get("field"), 40),
                    "old": _text(item.get("old"), 60) or None,
                    "new": _text(item.get("new"), 60) or None,
                }
            )
        if normalized_supply:
            events.append(
                _event(
                    scope_id=scope_id,
                    product_id=product_id,
                    kind=EVENT_SUPPLY_CHANGE_RECORDED,
                    detail={
                        "changes": normalized_supply,
                        # 纯供货变动不重写内容，也不改变任何草稿状态。
                        "content_rewritten": False,
                        "drafts_touched": 0,
                    },
                )
            )

    if impacts or draft_updates or events:
        try:
            active_store.commit(
                {
                    "impacts": impacts,
                    "draft_updates": draft_updates,
                    "events": events,
                }
            )
        except DraftStateChangedError:
            return _error(
                GENERATION_STATE_CHANGED_CODE,
                "草稿状态已被别处改写，本次未标记。",
                409,
                retryable=True,
            )

    stored_impacts = active_store.list_impacts(scope_id, product_id)
    stored_drafts = active_store.list_drafts(scope_id, product_id)
    return GenerationOutcome(
        200,
        {
            "generation_version": GENERATION_VERSION,
            "capability": CAPABILITY,
            "mode": GENERATION_MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "affected_listings": [
                {
                    "listing_id": listing_id,
                    "affected_fields": sorted(set(fields)),
                    "status": DRAFT_NEEDS_UPDATE,
                    "content_rewritten": False,
                }
                for listing_id, fields in sorted(touched_listings.items())
            ],
            "impacts": [_impact_view(row) for row in stored_impacts],
            "drafts": [_draft_view(row) for row in stored_drafts],
            "supply_changes": normalized_supply,
            "supply_content_rewritten": False,
            "content_rewritten": False,
            "guarantees": _guarantees(),
        },
        True,
    )


# --- 只读视图 -----------------------------------------------------------


def read_generation_state(
    *,
    scope_id: str,
    product_id: str,
    listing_id: str | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
    store: GenerationStore | None = None,
) -> dict[str, Any]:
    """读取候选版本、逐条引用与完整历史；只读，不推进任何状态。"""
    active_store = store if store is not None else _resolve_store()
    bounded = max(1, min(int(limit), MAX_HISTORY_LIMIT))
    drafts = active_store.list_drafts(scope_id, product_id, listing_id)
    views: list[dict[str, Any]] = []
    for row in drafts:
        view = _draft_view(row)
        view["citations"] = [
            _citation_view(item)
            for item in active_store.list_citations(scope_id, row["draft_id"])
        ]
        views.append(view)
    events = active_store.list_events(scope_id, product_id, listing_id)
    current = next(
        (item for item in reversed(views) if item["usable"]),
        None,
    )
    return {
        "generation_version": GENERATION_VERSION,
        "capability": CAPABILITY,
        "mode": GENERATION_MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": REPLAY_DISPLAY_NAME,
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": listing_id,
        "drafts": views,
        "current_draft": current,
        "history": [_event_view(row) for row in events[-bounded:]],
        "history_truncated": len(events) > bounded,
        "guarantees": _guarantees(),
    }


def read_impact_state(
    *,
    scope_id: str,
    product_id: str,
    listing_id: str | None = None,
    store: GenerationStore | None = None,
    review_store: Any | None = None,
) -> dict[str, Any]:
    """读取受影响标记；只读，不推进任何状态。"""
    active_store = store if store is not None else _resolve_store()
    active_review = _resolve_review_store(review_store)
    impacts = active_store.list_impacts(scope_id, product_id, listing_id)
    facts = active_review.list_facts(scope_id, product_id)
    observations = active_review.list_observations(scope_id, product_id)
    pending = _affected_sources(facts, observations)
    by_listing: dict[str, dict[str, Any]] = {}
    for row in impacts:
        entry = by_listing.setdefault(
            row["listing_id"], {"listing_id": row["listing_id"], "fields": set(), "draft_ids": set()}
        )
        entry["fields"].add(row["field"])
        entry["draft_ids"].add(row["draft_id"])
    return {
        "generation_version": GENERATION_VERSION,
        "capability": CAPABILITY,
        "mode": GENERATION_MODE,
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": listing_id,
        "impacts": [_impact_view(row) for row in impacts],
        "affected_listings": [
            {
                "listing_id": listing_id_key,
                "affected_fields": sorted(entry["fields"]),
                "draft_ids": sorted(entry["draft_ids"]),
                "content_rewritten": False,
            }
            for listing_id_key, entry in sorted(by_listing.items())
        ],
        "pending_fact_ids": sorted(pending),
        "supply_content_rewritten": False,
        "guarantees": _guarantees(),
    }
