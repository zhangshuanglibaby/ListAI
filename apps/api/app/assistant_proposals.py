"""预览并确认受控重新生成任务（任务 40）。

本模块是**提议与确认的闸门**，不是执行器，也不是任何业务决定的入口：

- **两个工具只产生提议。** ``propose_regeneration`` 与 ``propose_batch_task`` 只写一条
  预览行，绑定原目标、字段、版本、模式、摘要与有效期，**不入队任何任务、不写任何
  候选、不派发任何一款**。预览返回数量、费用提示与有效期，供运营核对。
- **助手没有任何写工具。** 工具白名单只有这两个提议工具；改价、确认事实、批准、
  删除、重置、导出与发布一律拒绝，并只回指人工操作入口。确认接口不是工具，助手
  无法代调。
- **只有 admin 主动确认才入队。** ``confirm_proposal`` 先重新核对范围摘要、版本摘要、
  有效期、目标当前版本与并发预算，全部一致才把提议推进为已确认并入队；范围被篡改、
  目标已变更或预览已过期都拒绝，且要求重新预览。
- **重复确认只产生一个有效批次。** 提议行本身就是唯一锚点：已确认的提议再次确认
  只回放已保存的结果，零写入、零入队。并发确认靠「按期望状态的条件更新」收敛。
- **结果仍是候选。** 重生成只落持久队列行，不产生内容、不自动采纳；批量任务只协调
  每款的执行顺序。本模块不确认事实、不批准刊登、不导出、不下载、不发布。
- **切换商品保留原范围。** 范围绑定在提议行里，客户端上下文只用于定位；确认时的
  实际范围必须与预览时一致，既不扩大也不静默缩小。

表结构与迁移 ``0030_assistant_proposals`` 保持一致；缺失时按需补建。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Iterator, Sequence

from sqlalchemy import text

from . import batch_processing, listing_revisions, products
from .db import create_database_engine

LOGGER = logging.getLogger("listai.assistant_proposals")

CAPABILITY = "assistant_proposals"
PROPOSAL_VERSION = "assistant-proposals-v1"
MODE = "replay"

# 机器永远不能替人确认，也不能替人入队。
HUMAN_ONLY = True
AUTO_CONFIRM = False
AUTO_ENQUEUE = False

# --- 工具白名单 ---------------------------------------------------------

TOOL_PROPOSE_REGENERATION = "propose_regeneration"
TOOL_PROPOSE_BATCH_TASK = "propose_batch_task"

ALLOWED_TOOLS: tuple[str, ...] = (TOOL_PROPOSE_REGENERATION, TOOL_PROPOSE_BATCH_TASK)

# 助手永远没有这些工具：改价、确认事实、批准、删除、重置、导出、发布与任意语句。
FORBIDDEN_TOOLS: frozenset[str] = frozenset(
    {
        "confirm",
        "confirm_proposal",
        "confirm_fact",
        "apply_decision",
        "record_decision",
        "approve",
        "reject",
        "adopt_candidate",
        "decide_candidate",
        "update_price",
        "change_price",
        "set_price",
        "confirm_price",
        "export",
        "create_export",
        "download",
        "deliver",
        "delete",
        "remove",
        "reset",
        "publish",
        "run_regeneration",
        "request_regeneration",
        "submit_batch",
        "dispatch_batch",
        "retry_batch",
        "cancel_batch",
        "create_task",
        "create_product",
        "update_product",
        "archive_product",
        "run_sql",
        "execute_sql",
        "read_file",
        "write_file",
        "fetch_url",
        "http_request",
    }
)

# 被拒绝时只回指人工操作入口；助手不代为执行，也不给出任何替代写路径。
MANUAL_ENTRY_DEFAULT: dict[str, str] = {
    "intent": "写操作",
    "entry": "/api/v1/products",
    "label": "人工操作入口",
    "reason": "助手只做只读查询与提议，不执行任何写操作；请由运营在对应页面人工完成。",
}

MANUAL_ENTRIES: dict[str, dict[str, str]] = {
    "update_price": {
        "intent": "改价",
        "entry": "/api/v1/listings/{listing_id}",
        "label": "刊登编辑器：人工确认售价",
        "reason": "售价只能由运营在刊登编辑器里逐个确认，助手没有改价工具。",
    },
    "change_price": {
        "intent": "改价",
        "entry": "/api/v1/listings/{listing_id}",
        "label": "刊登编辑器：人工确认售价",
        "reason": "售价只能由运营在刊登编辑器里逐个确认，助手没有改价工具。",
    },
    "set_price": {
        "intent": "改价",
        "entry": "/api/v1/listings/{listing_id}",
        "label": "刊登编辑器：人工确认售价",
        "reason": "售价只能由运营在刊登编辑器里逐个确认，助手没有改价工具。",
    },
    "confirm_price": {
        "intent": "确认售价",
        "entry": "/api/v1/listings/{listing_id}",
        "label": "刊登编辑器：人工确认售价",
        "reason": "确认金额不能由助手代劳，也不能随其他编辑静默改变。",
    },
    "export": {
        "intent": "导出",
        "entry": "/api/v1/exports",
        "label": "草稿导出：人工发起并确认无图",
        "reason": "导出只能由运营在导出页人工发起，助手没有导出工具。",
    },
    "create_export": {
        "intent": "导出",
        "entry": "/api/v1/exports",
        "label": "草稿导出：人工发起并确认无图",
        "reason": "导出只能由运营在导出页人工发起，助手没有导出工具。",
    },
    "download": {
        "intent": "下载",
        "entry": "/api/v1/exports/{export_id}/download",
        "label": "导出记录：人工下载已校验文件",
        "reason": "下载只能由运营在导出记录页发起，助手没有下载工具。",
    },
    "deliver": {
        "intent": "交付",
        "entry": "/api/v1/exports/{export_id}/download",
        "label": "导出记录：人工下载已校验文件",
        "reason": "交付只能由运营在导出记录页发起，助手没有交付工具。",
    },
    "approve": {
        "intent": "批准",
        "entry": "/api/v1/listings/{listing_id}/reviews",
        "label": "审核：人工批准具体版本",
        "reason": "批准只能由审核人针对具体版本作出，助手没有批准工具。",
    },
    "reject": {
        "intent": "退回",
        "entry": "/api/v1/listings/{listing_id}/reviews",
        "label": "审核：人工退回并给出理由",
        "reason": "退回只能由审核人针对具体版本作出，助手没有审核工具。",
    },
    "confirm": {
        "intent": "确认",
        "entry": "/api/v1/proposals/{proposal_id}/confirm",
        "label": "任务确认卡：运营主动确认",
        "reason": "确认必须由 admin 在界面上主动作出；助手不能代调确认接口。",
    },
    "confirm_proposal": {
        "intent": "确认",
        "entry": "/api/v1/proposals/{proposal_id}/confirm",
        "label": "任务确认卡：运营主动确认",
        "reason": "确认必须由 admin 在界面上主动作出；助手不能代调确认接口。",
    },
    "confirm_fact": {
        "intent": "确认事实",
        "entry": "/api/v1/issues/{issue_id}/decisions",
        "label": "证据工作区：人工采纳或修正",
        "reason": "事实只能由人工在证据工作区采纳或修正，助手没有确认事实的工具。",
    },
    "apply_decision": {
        "intent": "确认事实",
        "entry": "/api/v1/issues/{issue_id}/decisions",
        "label": "证据工作区：人工采纳或修正",
        "reason": "事实只能由人工在证据工作区采纳或修正，助手没有确认事实的工具。",
    },
    "record_decision": {
        "intent": "记录审核决定",
        "entry": "/api/v1/listings/{listing_id}/reviews",
        "label": "审核：人工记录决定",
        "reason": "审核决定只能由人工作出，助手没有审核工具。",
    },
    "adopt_candidate": {
        "intent": "采纳候选",
        "entry": "/api/v1/products/{product_id}/listing-revisions/regenerations/{candidate_id}/decision",
        "label": "版本比较：人工采纳候选",
        "reason": "重生成结果只是候选，采纳只能由人工决定。",
    },
    "decide_candidate": {
        "intent": "采纳候选",
        "entry": "/api/v1/products/{product_id}/listing-revisions/regenerations/{candidate_id}/decision",
        "label": "版本比较：人工采纳候选",
        "reason": "重生成结果只是候选，采纳只能由人工决定。",
    },
    "run_regeneration": {
        "intent": "执行重生成",
        "entry": "/api/v1/products/{product_id}/listing-revisions/regenerations/{candidate_id}/run",
        "label": "任务详情：人工触发执行",
        "reason": "执行由任务队列推进，助手不能直接触发。",
    },
    "request_regeneration": {
        "intent": "受理重生成",
        "entry": "/api/v1/proposals/{proposal_id}/confirm",
        "label": "任务确认卡：运营主动确认",
        "reason": "入队只能由 admin 确认后由后端执行，助手不能直接受理。",
    },
    "submit_batch": {
        "intent": "提交批次",
        "entry": "/api/v1/proposals/{proposal_id}/confirm",
        "label": "任务确认卡：运营主动确认",
        "reason": "入队只能由 admin 确认后由后端执行，助手不能直接提交批次。",
    },
    "dispatch_batch": {
        "intent": "推进批次",
        "entry": "/api/v1/batches/{batch_id}/dispatch",
        "label": "批次面板：人工按预算推进",
        "reason": "批次推进由运营在批次面板操作，助手没有推进工具。",
    },
    "retry_batch": {
        "intent": "重试批次",
        "entry": "/api/v1/batches/{batch_id}/retry",
        "label": "批次面板：人工重试失败款",
        "reason": "重试由运营在批次面板操作，助手没有重试工具。",
    },
    "cancel_batch": {
        "intent": "取消批次",
        "entry": "/api/v1/batches/{batch_id}/cancel",
        "label": "批次面板：人工显式取消",
        "reason": "取消只能来自显式入口，助手没有取消工具。",
    },
    "create_task": {
        "intent": "创建任务",
        "entry": "/api/v1/proposals/{proposal_id}/confirm",
        "label": "任务确认卡：运营主动确认",
        "reason": "任务只能由 admin 确认预览后由后端入队。",
    },
    "delete": {
        "intent": "删除",
        "entry": "/api/v1/demos/{demo_id}/reset",
        "label": "演示实例：人工显式重置",
        "reason": "删除与清理只能由显式入口产生，助手没有删除工具。",
    },
    "remove": {
        "intent": "删除",
        "entry": "/api/v1/demos/{demo_id}/reset",
        "label": "演示实例：人工显式重置",
        "reason": "删除与清理只能由显式入口产生，助手没有删除工具。",
    },
    "reset": {
        "intent": "重置",
        "entry": "/api/v1/demos/{demo_id}/reset",
        "label": "演示实例：人工显式重置",
        "reason": "重置需要显式确认，助手没有重置工具。",
    },
    "publish": {
        "intent": "发布",
        "entry": "无",
        "label": "本项目不提供发布入口",
        "reason": "店铺全程模拟：没有任何平台发布或授权入口。",
    },
    "create_product": {
        "intent": "创建商品",
        "entry": "/api/v1/imports/{preview_id}/confirm",
        "label": "导入确认：人工确认预检",
        "reason": "正式商品只能经导入确认产生，助手没有创建商品的工具。",
    },
    "update_product": {
        "intent": "修改商品",
        "entry": "/api/v1/products/{product_id}",
        "label": "商品详情：人工修改",
        "reason": "商品资料只能由运营在商品页修改，助手没有修改工具。",
    },
    "archive_product": {
        "intent": "归档商品",
        "entry": "/api/v1/products/{product_id}",
        "label": "商品详情：人工归档",
        "reason": "归档只能由运营在商品页操作，助手没有归档工具。",
    },
    "run_sql": {
        "intent": "任意数据库语句",
        "entry": "无",
        "label": "不提供",
        "reason": "助手不能访问任意数据库语句。",
    },
    "execute_sql": {
        "intent": "任意数据库语句",
        "entry": "无",
        "label": "不提供",
        "reason": "助手不能访问任意数据库语句。",
    },
    "read_file": {
        "intent": "读取任意文件",
        "entry": "无",
        "label": "不提供",
        "reason": "助手不能访问任意文件。",
    },
    "write_file": {
        "intent": "写入任意文件",
        "entry": "无",
        "label": "不提供",
        "reason": "助手不能写入任意文件。",
    },
    "fetch_url": {
        "intent": "访问网络地址",
        "entry": "无",
        "label": "不提供",
        "reason": "助手不能访问网络地址。",
    },
    "http_request": {
        "intent": "访问网络地址",
        "entry": "无",
        "label": "不提供",
        "reason": "助手不能访问网络地址。",
    },
}

# --- 卡片 ---------------------------------------------------------------

CARD_TASK_CONFIRMATION = "task_confirmation"
CARD_TASK_PROGRESS = "task_progress"
VALID_CARD_TYPES: tuple[str, ...] = (CARD_TASK_CONFIRMATION, CARD_TASK_PROGRESS)

# --- 提议状态 -----------------------------------------------------------

PROPOSAL_PREVIEWED = "PREVIEWED"
PROPOSAL_CONFIRMED = "CONFIRMED"
VALID_PROPOSAL_STATUSES: tuple[str, ...] = (PROPOSAL_PREVIEWED, PROPOSAL_CONFIRMED)

PROPOSAL_STATUS_LABELS: dict[str, str] = {
    PROPOSAL_PREVIEWED: "待确认（尚未入队）",
    PROPOSAL_CONFIRMED: "已确认（已入队一次）",
}

# --- 允许的操作与字段 ---------------------------------------------------

# 与 listing_revisions.EDITABLE_FIELDS 及 listing_generation.VALID_STYLES 保持一致；
# 契约测试逐条钉住，漂移即失败。
SUPPORTED_FIELDS: tuple[str, ...] = ("title", "body", "bullets")
FIELD_LABELS: dict[str, str] = {"title": "标题", "body": "正文", "bullets": "卖点"}
SUPPORTED_STYLES: tuple[str, ...] = ("neutral",)
STYLE_LABELS: dict[str, str] = {"neutral": "中性"}
# 与 tasks.PROFILE_CHECK_OPERATION 保持一致；契约测试钉住。
SUPPORTED_OPERATIONS: tuple[str, ...] = ("profile_check",)
OPERATION_LABELS: dict[str, str] = {"profile_check": "资料核对"}

# --- 错误码 -------------------------------------------------------------

MANUAL_ENTRY_REQUIRED_CODE = "MANUAL_ENTRY_REQUIRED"
INVALID_TOOL_PARAMS_CODE = "INVALID_TOOL_PARAMS"
PROPOSAL_NOT_FOUND_CODE = "PROPOSAL_NOT_FOUND"
EXPLICIT_SELECTION_REQUIRED_CODE = "EXPLICIT_SELECTION_REQUIRED"
SELECTION_UNKNOWN_PRODUCTS_CODE = "SELECTION_UNKNOWN_PRODUCTS"
EMPTY_SELECTION_CODE = "EMPTY_SELECTION"
UNSUPPORTED_FIELD_CODE = "UNSUPPORTED_FIELD"
UNSUPPORTED_STYLE_CODE = "UNSUPPORTED_STYLE"
UNSUPPORTED_OPERATION_CODE = "UNSUPPORTED_OPERATION"
TARGET_NOT_READY_CODE = "TARGET_NOT_READY"
INVALID_TTL_CODE = "INVALID_TTL"
INVALID_CONCURRENCY_BUDGET_CODE = "INVALID_CONCURRENCY_BUDGET"
CONFIRM_KEY_REQUIRED_CODE = "CONFIRM_KEY_REQUIRED"
SCOPE_TAMPERED_CODE = "PROPOSAL_SCOPE_TAMPERED"
VERSION_TAMPERED_CODE = "PROPOSAL_VERSION_TAMPERED"
PROPOSAL_EXPIRED_CODE = "PROPOSAL_EXPIRED"
TARGET_CHANGED_CODE = "PROPOSAL_TARGET_CHANGED"
SCOPE_CHANGED_CODE = "PROPOSAL_SCOPE_CHANGED"
BUDGET_CHANGED_CODE = "PROPOSAL_BUDGET_CHANGED"

# --- 规模与限制 ---------------------------------------------------------

MAX_SELECTION_SIZE = 50
MAX_ID_LENGTH = 64
MAX_KEY_LENGTH = 200
MAX_QUESTION_LENGTH = 500
DEFAULT_TTL_SECONDS = 900
MIN_TTL_SECONDS = 1
MAX_TTL_SECONDS = 3600
DEFAULT_CONCURRENCY_BUDGET = 2
MAX_CONCURRENCY_BUDGET = 8
COST_UNITS_PER_PRODUCT = 2
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 100

REGENERATION_PARAM_KEYS: frozenset[str] = frozenset({"product_ids", "field", "style"})
BATCH_PARAM_KEYS: frozenset[str] = frozenset(
    {"product_ids", "operation", "concurrency_budget"}
)

# 与迁移 0030_assistant_proposals 保持一致；使用 IF NOT EXISTS，
# 迁移未执行时按需补建，应用先于迁移建表后迁移仍可重复执行。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS assistant_proposals (
        proposal_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        tool TEXT NOT NULL
            CHECK (tool IN ('propose_regeneration', 'propose_batch_task')),
        status TEXT NOT NULL DEFAULT 'PREVIEWED'
            CHECK (status IN ('PREVIEWED', 'CONFIRMED')),
        question TEXT NOT NULL DEFAULT '',
        product_ids TEXT NOT NULL,
        product_count INTEGER NOT NULL CHECK (product_count >= 1),
        field TEXT,
        style TEXT,
        operation TEXT,
        concurrency_budget INTEGER NOT NULL DEFAULT 2
            CHECK (concurrency_budget >= 1),
        mode TEXT NOT NULL,
        scope_digest TEXT NOT NULL,
        target_digest TEXT NOT NULL,
        selection_digest TEXT,
        targets TEXT NOT NULL DEFAULT '[]',
        cost_hint TEXT NOT NULL DEFAULT '{}',
        expires_at TIMESTAMPTZ NOT NULL,
        confirmed_at TIMESTAMPTZ,
        confirm_key TEXT,
        result TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_assistant_proposals_scope "
    "ON assistant_proposals (scope_id, created_at, proposal_id)",
)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ProposalStoreError(RuntimeError):
    """提议存储不可用；调用方应返回通用错误，不泄漏细节。"""


class ProposalStateChangedError(RuntimeError):
    """提议状态已被别处改写：本次确认必须放弃，不能覆盖。"""

    def __init__(self, proposal_id: str, expected_status: str) -> None:
        super().__init__("proposal state changed")
        self.proposal_id = proposal_id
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


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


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


def _unique_ids(values: Iterable[Any]) -> list[str]:
    """去重并按字典序排序：范围的身份与勾选顺序无关。"""
    seen: set[str] = set()
    for value in values:
        candidate = _text(value, MAX_ID_LENGTH)
        if candidate:
            seen.add(candidate)
    return sorted(seen)


_TIMESTAMP_FIELDS = ("created_at", "updated_at", "confirmed_at", "expires_at")


def _normalize_stored(record: dict[str, Any]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in _TIMESTAMP_FIELDS:
        if name in record:
            record[name] = _iso(record[name])
    return record


# --- 存储表面 -----------------------------------------------------------

_PROPOSAL_COLUMNS = (
    "proposal_id, scope_id, tool, status, question, product_ids, product_count, "
    "field, style, operation, concurrency_budget, mode, scope_digest, target_digest, "
    "selection_digest, targets, cost_hint, expires_at, confirmed_at, confirm_key, "
    "result, created_at, updated_at"
)

_JSON_FIELDS = ("product_ids", "targets", "cost_hint", "result")

_PROPOSAL_INSERT = (
    "INSERT INTO assistant_proposals (proposal_id, scope_id, tool, status, question, "
    "product_ids, product_count, field, style, operation, concurrency_budget, mode, "
    "scope_digest, target_digest, selection_digest, targets, cost_hint, expires_at) "
    "VALUES (:proposal_id, :scope_id, :tool, :status, :question, :product_ids, "
    ":product_count, :field, :style, :operation, :concurrency_budget, :mode, "
    ":scope_digest, :target_digest, :selection_digest, :targets, :cost_hint, "
    ":expires_at)"
)

_PROPOSAL_UPDATE_FIELDS = ("status", "confirmed_at", "confirm_key", "result")


def _proposal_row(row: Any) -> dict[str, Any]:
    keys = _PROPOSAL_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["product_count"] = int(record["product_count"])
    record["concurrency_budget"] = int(record["concurrency_budget"])
    record["product_ids"] = [str(item) for item in _loads_list(record["product_ids"])]
    record["targets"] = list(_loads_list(record["targets"]))
    record["cost_hint"] = _loads_dict(record["cost_hint"])
    record["result"] = _loads_dict(record["result"])
    for name in _TIMESTAMP_FIELDS:
        record[name] = _iso(record[name])
    return record


class ProposalStore:
    """提议存储的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口。历史修订只有插入路径：提议一旦写入，范围、字段、
    版本与摘要都不再改变，确认只推进状态并补写结果。
    """

    def find_proposal(self, scope_id: str, proposal_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_proposals(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def delete_scope_data(self, scope_id: str) -> int:
        raise NotImplementedError


class PostgresProposalStore(ProposalStore):
    """PostgreSQL 提议存储；表结构与迁移 0030 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：任何一步失败整束回滚。
    状态推进带 ``status = :expected`` 条件，影响行数为 0 即判定为别处已确认，本次
    确认放弃 —— 并发确认因此只产生一个有效批次。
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
                raise ProposalStoreError("proposal storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except ProposalStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise ProposalStoreError("proposal storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ProposalStoreError("proposal storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (ProposalStoreError, ProposalStateChangedError):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ProposalStoreError("proposal storage unavailable") from exc
        finally:
            engine.dispose()

    def find_proposal(self, scope_id: str, proposal_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_PROPOSAL_COLUMNS} FROM assistant_proposals "
                    "WHERE scope_id = :scope_id AND proposal_id = :proposal_id"
                ),
                {"scope_id": scope_id, "proposal_id": proposal_id},
            ).first()
        return None if row is None else _proposal_row(row)

    def list_proposals(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_PROPOSAL_COLUMNS} FROM assistant_proposals "
                    "WHERE scope_id = :scope_id ORDER BY created_at, proposal_id "
                    "LIMIT :row_limit"
                ),
                {"scope_id": scope_id, "row_limit": int(limit)},
            ).all()
        return [_proposal_row(row) for row in rows]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            for row in bundle.get("proposals") or []:
                params = dict(row)
                for name in _JSON_FIELDS:
                    params[name] = _canonical_json(row.get(name))
                connection.execute(text(_PROPOSAL_INSERT), params)

            for update in bundle.get("proposal_updates") or []:
                fields = dict(update.get("fields") or {})
                if "result" in fields:
                    fields["result"] = _canonical_json(fields["result"] or {})
                assignments = ", ".join(
                    f"{name} = :{name}" for name in _PROPOSAL_UPDATE_FIELDS if name in fields
                )
                if not assignments:
                    continue
                params = {
                    name: fields[name] for name in _PROPOSAL_UPDATE_FIELDS if name in fields
                }
                params.update(
                    {
                        "proposal_id": update["proposal_id"],
                        "now": _now(),
                    }
                )
                expected = update.get("expected_status")
                if expected is None:
                    statement = (
                        f"UPDATE assistant_proposals SET {assignments}, updated_at = :now "
                        "WHERE proposal_id = :proposal_id"
                    )
                else:
                    params["expected"] = expected
                    statement = (
                        f"UPDATE assistant_proposals SET {assignments}, updated_at = :now "
                        "WHERE proposal_id = :proposal_id AND status = :expected"
                    )
                result = connection.execute(text(statement), params)
                if not (result.rowcount and result.rowcount > 0):
                    raise ProposalStateChangedError(
                        update["proposal_id"], str(expected or "")
                    )
        return {"committed": True}

    def delete_scope_data(self, scope_id: str) -> int:
        with self._connection(write=True) as connection:
            rows = connection.execute(
                text(
                    "DELETE FROM assistant_proposals WHERE scope_id = :scope_id "
                    "RETURNING proposal_id"
                ),
                {"scope_id": scope_id},
            ).all()
        return len(rows)


class InMemoryProposalStore(ProposalStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（主键唯一与期望状态）再整体落库：任何一步不满足都不产生
    半套写入。``writes`` 记录每一次写调用，供「拒绝路径零写入」的断言使用。
    生产路径只使用 ``PostgresProposalStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.proposals: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []

    def find_proposal(self, scope_id: str, proposal_id: str) -> dict[str, Any] | None:
        found = self.proposals.get(proposal_id)
        if found is None or found["scope_id"] != scope_id:
            return None
        return _normalize_stored(dict(found))

    def list_proposals(self, scope_id: str, limit: int) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row))
            for row in self.proposals.values()
            if row["scope_id"] == scope_id
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["proposal_id"]))
        return rows[: int(limit)]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        proposals = list(bundle.get("proposals") or [])
        updates = list(bundle.get("proposal_updates") or [])

        # 1. 整体校验：任何一条不满足就整束不写。
        for row in proposals:
            if row["proposal_id"] in self.proposals:
                raise ProposalStateChangedError(row["proposal_id"], "")
        for update in updates:
            current = self.proposals.get(update["proposal_id"])
            expected = update.get("expected_status")
            if current is None:
                raise ProposalStateChangedError(update["proposal_id"], str(expected or ""))
            if expected is not None and current["status"] != expected:
                raise ProposalStateChangedError(update["proposal_id"], str(expected))

        # 2. 全部校验通过后才开始落库。
        for row in proposals:
            self.proposals[row["proposal_id"]] = {
                "proposal_id": row["proposal_id"],
                "scope_id": row["scope_id"],
                "tool": row["tool"],
                "status": row["status"],
                "question": row.get("question") or "",
                "product_ids": list(row.get("product_ids") or []),
                "product_count": int(row["product_count"]),
                "field": row.get("field"),
                "style": row.get("style"),
                "operation": row.get("operation"),
                "concurrency_budget": int(row["concurrency_budget"]),
                "mode": row["mode"],
                "scope_digest": row["scope_digest"],
                "target_digest": row["target_digest"],
                "selection_digest": row.get("selection_digest"),
                "targets": list(row.get("targets") or []),
                "cost_hint": dict(row.get("cost_hint") or {}),
                "expires_at": _iso(row["expires_at"]),
                "confirmed_at": _iso(row.get("confirmed_at")),
                "confirm_key": row.get("confirm_key"),
                "result": dict(row.get("result") or {}),
                "created_at": _iso(_now()),
                "updated_at": _iso(_now()),
            }

        for update in updates:
            current = self.proposals[update["proposal_id"]]
            for name, value in dict(update.get("fields") or {}).items():
                if name not in _PROPOSAL_UPDATE_FIELDS:
                    continue
                current[name] = _iso(value) if name == "confirmed_at" else value
            current["updated_at"] = _iso(_now())
        return {"committed": True}

    def delete_scope_data(self, scope_id: str) -> int:
        removed = [
            proposal_id
            for proposal_id, row in self.proposals.items()
            if row["scope_id"] == scope_id
        ]
        for proposal_id in removed:
            del self.proposals[proposal_id]
        return len(removed)


_STORE: ProposalStore | None = None


def bind_store(store: ProposalStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store(store: ProposalStore | None = None) -> ProposalStore:
    if store is not None:
        return store
    if _STORE is not None:
        return _STORE
    return PostgresProposalStore()


# --- 结果与视图 ---------------------------------------------------------


@dataclass
class ProposalOutcome:
    """一次提议协调的完整结果：HTTP 状态码、响应体与是否推进了状态。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


@dataclass
class ToolResult:
    """一次工具调用的结果；被拒绝时只回指人工入口，不带任何执行痕迹。"""

    tool_name: str
    permission_verdict: str
    result_summary: str
    error_code: str | None = None
    payload: dict[str, Any] | None = None
    card: dict[str, Any] | None = None
    ok: bool = False


def _guarantees() -> dict[str, Any]:
    """结构性保证：工具只提议、入队只由人工确认、结果仍是候选。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "auto_enqueue": AUTO_ENQUEUE,
        "human_only": HUMAN_ONLY,
        "proposal_only_tools": True,
        "propose_never_enqueues": True,
        "confirm_requires_admin": True,
        "assistant_may_confirm": False,
        "assistant_may_change_price": False,
        "assistant_may_confirm_facts": False,
        "assistant_may_approve": False,
        "assistant_may_delete": False,
        "assistant_may_reset": False,
        "assistant_may_export": False,
        "assistant_may_publish": False,
        "scope_never_expands": True,
        "reconfirm_creates_second_batch": False,
        "expired_proposal_requires_repreview": True,
        "tampered_scope_rejected": True,
        "result_stays_candidate": True,
        "progress_reads_real_state": True,
        "no_external_calls": True,
    }


def _cost_hint(tool: str, product_count: int, budget: int) -> dict[str, Any]:
    """数量与费用提示：本地回放不产生模型费用，但数量与并发预算仍需人工确认。"""
    return {
        "mode": MODE,
        "tool": tool,
        "product_count": int(product_count),
        "concurrency_budget": int(budget),
        "estimated_units": int(product_count) * COST_UNITS_PER_PRODUCT,
        "external_model_calls": 0,
        "note": "本地回放：不发起任何外部调用，也不产生模型费用；数量与并发预算仍需人工确认。",
    }


TOOL_LABELS: dict[str, str] = {
    TOOL_PROPOSE_REGENERATION: "重写指定字段（结果为候选）",
    TOOL_PROPOSE_BATCH_TASK: "批量资料核对任务",
}


def _expired(record: dict[str, Any]) -> bool:
    expires_at = _parse_time(record.get("expires_at"))
    return expires_at is not None and expires_at <= _now()


def _proposal_view(record: dict[str, Any]) -> dict[str, Any]:
    status = str(record["status"])
    expired = _expired(record)
    return {
        "proposal_id": record["proposal_id"],
        "scope_id": record["scope_id"],
        "tool": record["tool"],
        "tool_label": TOOL_LABELS.get(record["tool"], record["tool"]),
        "status": status,
        "status_label": PROPOSAL_STATUS_LABELS.get(status, status),
        "question": record.get("question") or "",
        "product_ids": list(record.get("product_ids") or []),
        "product_count": int(record["product_count"]),
        "field": record.get("field"),
        "field_label": None
        if record.get("field") is None
        else FIELD_LABELS.get(str(record["field"]), str(record["field"])),
        "style": record.get("style"),
        "style_label": None
        if record.get("style") is None
        else STYLE_LABELS.get(str(record["style"]), str(record["style"])),
        "operation": record.get("operation"),
        "operation_label": None
        if record.get("operation") is None
        else OPERATION_LABELS.get(str(record["operation"]), str(record["operation"])),
        "concurrency_budget": int(record["concurrency_budget"]),
        "mode": record["mode"],
        "scope_digest": record["scope_digest"],
        "target_digest": record["target_digest"],
        "selection_digest": record.get("selection_digest"),
        "targets": list(record.get("targets") or []),
        "cost_hint": dict(record.get("cost_hint") or {}),
        "expires_at": record.get("expires_at"),
        "expired": expired,
        "confirmed_at": record.get("confirmed_at"),
        "confirm_key": record.get("confirm_key"),
        "result": dict(record.get("result") or {}),
        "enqueued": status == PROPOSAL_CONFIRMED,
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def _confirmation_card(view: dict[str, Any], trace_id: str, revision: int) -> dict[str, Any]:
    return {
        "card_type": CARD_TASK_CONFIRMATION,
        "resource_id": view["proposal_id"],
        "revision": int(revision),
        "source_tool": view["tool"],
        "trace_id": trace_id,
        "payload": {
            "proposal_id": view["proposal_id"],
            "tool": view["tool"],
            "tool_label": view["tool_label"],
            "product_ids": view["product_ids"],
            "product_count": view["product_count"],
            "field": view["field"],
            "field_label": view["field_label"],
            "style": view["style"],
            "style_label": view["style_label"],
            "operation": view["operation"],
            "operation_label": view["operation_label"],
            "concurrency_budget": view["concurrency_budget"],
            "mode": view["mode"],
            "scope_digest": view["scope_digest"],
            "target_digest": view["target_digest"],
            "cost_hint": view["cost_hint"],
            "expires_at": view["expires_at"],
            "enqueued": view["enqueued"],
        },
    }


def _body(view: dict[str, Any], **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "proposal_version": PROPOSAL_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "scope_id": view["scope_id"],
        "proposal": view,
        "guarantees": _guarantees(),
    }
    body.update(extra)
    return body


def _error(code: str, message: str, status_code: int, **extra: Any) -> ProposalOutcome:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra)
    return ProposalOutcome(status_code, body, False)


# --- 摘要 ---------------------------------------------------------------


def _scope_digest(
    *,
    scope_id: str,
    tool: str,
    product_ids: Sequence[str],
    field: str | None,
    style: str | None,
    operation: str | None,
    budget: int,
) -> str:
    return _digest(
        _canonical_json(
            {
                "scope_id": scope_id,
                "tool": tool,
                "product_ids": list(product_ids),
                "field": field,
                "style": style,
                "operation": operation,
                "concurrency_budget": int(budget),
                "mode": MODE,
            }
        ).encode("utf-8")
    )


def _target_digest(targets: Sequence[dict[str, Any]]) -> str:
    ordered = sorted(targets, key=lambda row: str(row.get("product_id") or ""))
    return _digest(_canonical_json(ordered).encode("utf-8"))


# --- 读取目标当前状态（只读，不推进任何状态） ---------------------------


def _default_read_listing_state(scope_id: str, product_id: str) -> dict[str, Any]:
    return listing_revisions.read_revision_state(scope_id=scope_id, product_id=product_id)


def _default_read_product(scope_id: str, product_id: str) -> Any:
    return products.get_product(scope_id, product_id)


def _default_read_candidate(scope_id: str, product_id: str, candidate_id: str) -> dict[str, Any]:
    return listing_revisions.read_candidate_state(
        scope_id=scope_id, product_id=product_id, candidate_id=candidate_id
    )


def _default_read_batch(scope_id: str, batch_id: str) -> dict[str, Any]:
    return batch_processing.read_batch(scope_id=scope_id, batch_id=batch_id)


def _default_request_regeneration(**kwargs: Any) -> Any:
    return listing_revisions.request_regeneration(**kwargs)


def _default_submit_batch(**kwargs: Any) -> Any:
    return batch_processing.submit_batch(**kwargs)


def _default_plan_selection(**kwargs: Any) -> Any:
    return batch_processing.plan_selection(**kwargs)


def _known_products(read_product: Callable[[str, str], Any]) -> Callable[[str, list[str]], set[str]]:
    def _resolve(scope_id: str, product_ids: list[str]) -> set[str]:
        return {
            product_id
            for product_id in product_ids
            if read_product(scope_id, product_id) is not None
        }

    return _resolve


def _regeneration_target(
    scope_id: str,
    product_id: str,
    read_listing_state: Callable[[str, str], dict[str, Any]],
) -> dict[str, Any]:
    state = read_listing_state(scope_id, product_id)
    current = state.get("current_revision") if isinstance(state, dict) else None
    if not isinstance(current, dict):
        return {
            "product_id": product_id,
            "ready": False,
            "reason": "NO_MANUSCRIPT",
            "listing_id": None,
            "base_version": None,
        }
    return {
        "product_id": product_id,
        "ready": True,
        "reason": None,
        "listing_id": str(current["listing_id"]),
        "base_version": int(current["version"]),
    }


def _batch_target(
    scope_id: str, product_id: str, read_product: Callable[[str, str], Any]
) -> dict[str, Any]:
    record = read_product(scope_id, product_id)
    if record is None:
        return {
            "product_id": product_id,
            "ready": False,
            "reason": "PRODUCT_NOT_FOUND",
            "input_revision": None,
        }
    return {
        "product_id": product_id,
        "ready": True,
        "reason": None,
        "input_revision": int(getattr(record, "revision", 0) or 0),
    }


def _unready(targets: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"product_id": row["product_id"], "reason": row.get("reason")}
        for row in targets
        if not row.get("ready")
    ]


def _ttl_seconds(value: Any) -> int | None:
    if value is None:
        return DEFAULT_TTL_SECONDS
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < MIN_TTL_SECONDS or value > MAX_TTL_SECONDS:
        return None
    return int(value)


def _budget(value: Any) -> int | None:
    if value is None:
        return DEFAULT_CONCURRENCY_BUDGET
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 1 or value > MAX_CONCURRENCY_BUDGET:
        return None
    return int(value)


def _explicit_ids(raw: Any) -> tuple[list[str] | None, ProposalOutcome | None]:
    if not isinstance(raw, (list, tuple)) or not raw:
        return None, _error(
            EXPLICIT_SELECTION_REQUIRED_CODE,
            "必须显式给出商品标识：助手不会把范围扩大成「全部商品」。",
            422,
        )
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return None, _error(
                EXPLICIT_SELECTION_REQUIRED_CODE, "商品标识必须是非空字符串。", 422
            )
    ids = _unique_ids(raw)
    if len(ids) > MAX_SELECTION_SIZE:
        return None, _error(
            EXPLICIT_SELECTION_REQUIRED_CODE,
            f"一次最多预览 {MAX_SELECTION_SIZE} 款。",
            422,
        )
    return ids, None


def _persist_proposal(
    active_store: ProposalStore,
    *,
    scope_id: str,
    tool: str,
    question: str,
    product_ids: Sequence[str],
    field: str | None,
    style: str | None,
    operation: str | None,
    budget: int,
    selection_digest: str | None,
    targets: Sequence[dict[str, Any]],
    ttl_seconds: int,
) -> ProposalOutcome:
    proposal_id = f"prp-{uuid.uuid4().hex[:16]}"
    scope_digest = _scope_digest(
        scope_id=scope_id,
        tool=tool,
        product_ids=product_ids,
        field=field,
        style=style,
        operation=operation,
        budget=budget,
    )
    row = {
        "proposal_id": proposal_id,
        "scope_id": scope_id,
        "tool": tool,
        "status": PROPOSAL_PREVIEWED,
        "question": _text(question, MAX_QUESTION_LENGTH),
        "product_ids": list(product_ids),
        "product_count": len(product_ids),
        "field": field,
        "style": style,
        "operation": operation,
        "concurrency_budget": int(budget),
        "mode": MODE,
        "scope_digest": scope_digest,
        "target_digest": _target_digest(targets),
        "selection_digest": selection_digest,
        "targets": [dict(target) for target in targets],
        "cost_hint": _cost_hint(tool, len(product_ids), int(budget)),
        "expires_at": _now() + timedelta(seconds=int(ttl_seconds)),
    }
    active_store.commit({"proposals": [row]})
    stored = active_store.find_proposal(scope_id, proposal_id) or row
    view = _proposal_view(stored)
    return ProposalOutcome(
        201,
        _body(view, created=True, enqueued=False, writes=1, tasks_created=0),
        True,
    )


# --- 提议（只预览，绝不入队） -------------------------------------------


def propose_regeneration(
    *,
    scope_id: str,
    product_ids: Sequence[str] | None,
    field: str | None,
    style: str | None,
    question: str = "",
    ttl_seconds: int | None = None,
    read_listing_state: Callable[[str, str], dict[str, Any]] | None = None,
    store: ProposalStore | None = None,
) -> ProposalOutcome:
    """预览「只重写这些款的这个字段」：只写一条预览行，不入队、不产生候选。"""
    active_store = _resolve_store(store)
    reader = read_listing_state or _default_read_listing_state

    ids, failure = _explicit_ids(product_ids)
    if failure is not None or ids is None:
        return failure if failure is not None else _error(EMPTY_SELECTION_CODE, "范围为空", 422)

    name = _text(field, MAX_ID_LENGTH)
    if not name:
        return _error(UNSUPPORTED_FIELD_CODE, "必须明确要重新生成的字段", 422)
    if name not in SUPPORTED_FIELDS:
        return _error(
            UNSUPPORTED_FIELD_CODE,
            "只能重新生成标题、正文或卖点",
            422,
            field=name,
            supported=list(SUPPORTED_FIELDS),
        )
    chosen_style = _text(style, MAX_ID_LENGTH)
    if not chosen_style:
        return _error(UNSUPPORTED_STYLE_CODE, "必须明确文案风格", 422)
    if chosen_style not in SUPPORTED_STYLES:
        return _error(
            UNSUPPORTED_STYLE_CODE,
            "不支持的文案风格",
            422,
            style=chosen_style,
            supported=list(SUPPORTED_STYLES),
        )
    ttl = _ttl_seconds(ttl_seconds)
    if ttl is None:
        return _error(
            INVALID_TTL_CODE,
            f"有效期必须在 {MIN_TTL_SECONDS} 到 {MAX_TTL_SECONDS} 秒之间",
            422,
        )

    targets = [_regeneration_target(scope_id, product_id, reader) for product_id in ids]
    unready = _unready(targets)
    if unready:
        # 静默丢弃等于静默缩小范围：一律拒绝，让预览展示的集合保持真实。
        return _error(
            TARGET_NOT_READY_CODE,
            "范围内有款还没有可用手稿：本次不产生预览，请先补齐或缩小范围。",
            422,
            unready=unready,
            product_ids=ids,
        )

    return _persist_proposal(
        active_store,
        scope_id=scope_id,
        tool=TOOL_PROPOSE_REGENERATION,
        question=question,
        product_ids=ids,
        field=name,
        style=chosen_style,
        operation=None,
        budget=DEFAULT_CONCURRENCY_BUDGET,
        selection_digest=None,
        targets=targets,
        ttl_seconds=ttl,
    )


def propose_batch_task(
    *,
    scope_id: str,
    product_ids: Sequence[str] | None,
    operation: str | None,
    concurrency_budget: int | None = None,
    question: str = "",
    ttl_seconds: int | None = None,
    read_product: Callable[[str, str], Any] | None = None,
    plan_selection: Callable[..., Any] | None = None,
    store: ProposalStore | None = None,
) -> ProposalOutcome:
    """预览「对这些款跑一次批量任务」：只写一条预览行，不建批次、不派发任何一款。"""
    active_store = _resolve_store(store)
    reader = read_product or _default_read_product
    planner = plan_selection or _default_plan_selection

    ids, failure = _explicit_ids(product_ids)
    if failure is not None or ids is None:
        return failure if failure is not None else _error(EMPTY_SELECTION_CODE, "范围为空", 422)

    name = _text(operation, MAX_ID_LENGTH)
    if not name:
        return _error(UNSUPPORTED_OPERATION_CODE, "必须明确任务操作", 422)
    if name not in SUPPORTED_OPERATIONS:
        return _error(
            UNSUPPORTED_OPERATION_CODE,
            "不支持的任务操作",
            422,
            operation=name,
            supported=list(SUPPORTED_OPERATIONS),
        )
    budget = _budget(concurrency_budget)
    if budget is None:
        return _error(
            INVALID_CONCURRENCY_BUDGET_CODE,
            f"并发预算必须在 1 到 {MAX_CONCURRENCY_BUDGET} 之间",
            422,
        )
    ttl = _ttl_seconds(ttl_seconds)
    if ttl is None:
        return _error(
            INVALID_TTL_CODE,
            f"有效期必须在 {MIN_TTL_SECONDS} 到 {MAX_TTL_SECONDS} 秒之间",
            422,
        )

    # 复用 #24 的只读计划：实际选择集合与摘要由后端重算，范围不会被扩大。
    planned = planner(
        scope_id=scope_id,
        product_ids=list(ids),
        import_batch_id=None,
        select_all=False,
        resolve_products=_known_products(reader),
        resolve_import_items=None,
    )
    if int(getattr(planned, "status_code", 0)) != 200:
        return ProposalOutcome(
            int(getattr(planned, "status_code", 422)),
            dict(getattr(planned, "body", {}) or {}),
            False,
        )
    plan_body = dict(getattr(planned, "body", {}) or {})
    resolved_ids = _unique_ids(plan_body.get("product_ids") or [])
    if not resolved_ids:
        return _error(EMPTY_SELECTION_CODE, "实际选择集合为空，没有可执行的商品。", 422)

    targets = [_batch_target(scope_id, product_id, reader) for product_id in resolved_ids]
    unready = _unready(targets)
    if unready:
        return _error(
            TARGET_NOT_READY_CODE,
            "范围内有款已不可读：本次不产生预览，请重新核对范围。",
            422,
            unready=unready,
            product_ids=resolved_ids,
        )

    return _persist_proposal(
        active_store,
        scope_id=scope_id,
        tool=TOOL_PROPOSE_BATCH_TASK,
        question=question,
        product_ids=resolved_ids,
        field=None,
        style=None,
        operation=name,
        budget=budget,
        selection_digest=str(plan_body.get("selection_digest") or ""),
        targets=targets,
        ttl_seconds=ttl,
    )


# --- 助手工具入口 -------------------------------------------------------


def _manual_entry(tool_name: str) -> dict[str, str]:
    entry = dict(MANUAL_ENTRY_DEFAULT)
    entry.update(MANUAL_ENTRIES.get(tool_name, {}))
    entry["tool"] = tool_name
    return entry


def _denied(tool_name: str) -> ToolResult:
    entry = _manual_entry(tool_name)
    return ToolResult(
        tool_name=str(tool_name),
        permission_verdict="denied",
        result_summary="manual entry required",
        error_code=MANUAL_ENTRY_REQUIRED_CODE,
        payload={"manual_entry": entry},
        card=None,
        ok=False,
    )


def call_tool(
    tool_name: str,
    raw_params: dict[str, Any],
    *,
    scope_id: str,
    trace_id: str,
    revision: int = 1,
    question: str = "",
    ttl_seconds: int | None = None,
    read_listing_state: Callable[[str, str], dict[str, Any]] | None = None,
    read_product: Callable[[str, str], Any] | None = None,
    plan_selection: Callable[..., Any] | None = None,
    store: ProposalStore | None = None,
) -> ToolResult:
    """执行一个提议工具；白名单、参数与范围全部由后端复查。

    白名单之外的任何工具名都被拒绝，并只回指人工操作入口 —— 助手没有改价、确认
    事实、批准、删除、重置、导出或发布工具，也没有确认提议的工具。
    """
    name = str(tool_name or "")
    if name not in ALLOWED_TOOLS or name in FORBIDDEN_TOOLS:
        return _denied(name)

    params = raw_params if isinstance(raw_params, dict) else {}
    if name == TOOL_PROPOSE_REGENERATION:
        if not set(params.keys()).issubset(REGENERATION_PARAM_KEYS):
            return ToolResult(
                tool_name=name,
                permission_verdict="denied",
                result_summary="invalid params",
                error_code=INVALID_TOOL_PARAMS_CODE,
            )
        outcome = propose_regeneration(
            scope_id=scope_id,
            product_ids=params.get("product_ids"),
            field=params.get("field"),
            style=params.get("style"),
            question=question,
            ttl_seconds=ttl_seconds,
            read_listing_state=read_listing_state,
            store=store,
        )
    else:
        if not set(params.keys()).issubset(BATCH_PARAM_KEYS):
            return ToolResult(
                tool_name=name,
                permission_verdict="denied",
                result_summary="invalid params",
                error_code=INVALID_TOOL_PARAMS_CODE,
            )
        outcome = propose_batch_task(
            scope_id=scope_id,
            product_ids=params.get("product_ids"),
            operation=params.get("operation"),
            concurrency_budget=params.get("concurrency_budget"),
            question=question,
            ttl_seconds=ttl_seconds,
            read_product=read_product,
            plan_selection=plan_selection,
            store=store,
        )

    if not outcome.succeeded:
        return ToolResult(
            tool_name=name,
            permission_verdict="allowed",
            result_summary=str(outcome.body.get("code") or "rejected"),
            error_code=str(outcome.body.get("code") or "PROPOSAL_REJECTED"),
            payload=dict(outcome.body),
        )

    view = outcome.body["proposal"]
    return ToolResult(
        tool_name=name,
        permission_verdict="allowed",
        result_summary=f"proposed={view['product_count']}; enqueued=0",
        error_code=None,
        payload={
            **dict(outcome.body),
            "proposal_id": view["proposal_id"],
            "enqueued": False,
            "tasks_created": 0,
        },
        card=_confirmation_card(view, trace_id, revision),
        ok=True,
    )


# --- 确认（唯一的入队入口） ---------------------------------------------


def _enqueue_regeneration(
    *,
    scope_id: str,
    record: dict[str, Any],
    targets: Sequence[dict[str, Any]],
    request_regeneration: Callable[..., Any],
) -> dict[str, Any]:
    enqueued: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for target in targets:
        outcome = request_regeneration(
            scope_id=scope_id,
            product_id=str(target["product_id"]),
            field=str(record["field"]),
            style=str(record["style"]),
            expected_version=int(target["base_version"]),
            listing_id=str(target["listing_id"]),
        )
        body = dict(getattr(outcome, "body", {}) or {})
        status_code = int(getattr(outcome, "status_code", 0))
        candidate_id = body.get("task_id")
        if status_code == 202 and candidate_id:
            enqueued.append(
                {
                    "product_id": str(target["product_id"]),
                    "listing_id": str(target["listing_id"]),
                    "base_version": int(target["base_version"]),
                    "candidate_id": str(candidate_id),
                    "query_path": body.get("query_path"),
                }
            )
        else:
            errors.append(
                {
                    "product_id": str(target["product_id"]),
                    "code": str(body.get("code") or "ENQUEUE_FAILED"),
                    "message": str(body.get("message") or "入队失败"),
                }
            )
    return {
        "kind": "regeneration",
        "enqueued": enqueued,
        "errors": errors,
        "auto_adopted": False,
    }


def _enqueue_batch(
    *,
    scope_id: str,
    record: dict[str, Any],
    submit_batch: Callable[..., Any],
    read_product: Callable[[str, str], Any],
    dispatch: Callable[[dict[str, Any]], Any] | None,
) -> dict[str, Any]:
    outcome = submit_batch(
        scope_id=scope_id,
        selection_digest=str(record["selection_digest"]),
        submit_key=str(record.get("confirm_key") or record["proposal_id"]),
        product_ids=list(record["product_ids"]),
        import_batch_id=None,
        select_all=False,
        concurrency_budget=int(record["concurrency_budget"]),
        resolve_products=_known_products(read_product),
        resolve_import_items=None,
        dispatch=dispatch,
    )
    body = dict(getattr(outcome, "body", {}) or {})
    status_code = int(getattr(outcome, "status_code", 0))
    batch = body.get("batch") if isinstance(body.get("batch"), dict) else None
    if status_code not in (200, 201) or batch is None:
        return {
            "kind": "batch",
            "enqueued": [],
            "errors": [
                {
                    "product_id": None,
                    "code": str(body.get("code") or "ENQUEUE_FAILED"),
                    "message": str(body.get("message") or "入队失败"),
                }
            ],
            "auto_adopted": False,
        }
    return {
        "kind": "batch",
        "batch_id": str(batch["batch_id"]),
        "created": bool(body.get("created")),
        "reused": bool(body.get("reused")),
        "enqueued": [
            {
                "product_id": str(item["product_id"]),
                "task_id": item.get("task_id"),
                "status": str(item["status"]),
            }
            for item in (body.get("items") or [])
        ],
        "errors": list(body.get("dispatch_errors") or []),
        "auto_adopted": False,
    }


def confirm_proposal(
    *,
    scope_id: str,
    proposal_id: str,
    scope_digest: str,
    target_digest: str,
    confirm_key: str,
    product_ids: Sequence[str] | None = None,
    concurrency_budget: int | None = None,
    read_listing_state: Callable[[str, str], dict[str, Any]] | None = None,
    read_product: Callable[[str, str], Any] | None = None,
    plan_selection: Callable[..., Any] | None = None,
    request_regeneration: Callable[..., Any] | None = None,
    submit_batch: Callable[..., Any] | None = None,
    dispatch: Callable[[dict[str, Any]], Any] | None = None,
    store: ProposalStore | None = None,
) -> ProposalOutcome:
    """admin 主动确认：重新核对范围、版本、有效期与预算后才入队，且只入队一次。

    顺序固定：范围与版本摘要被篡改即拒绝；已确认的提议只回放已保存的结果（零写入、
    零入队）；过期即拒绝并要求重新预览；目标当前版本变化即拒绝。全部通过后先按
    期望状态把提议标记为已确认（并发确认只有一个能成功），再入队，最后写回结果。
    """
    active_store = _resolve_store(store)
    listing_reader = read_listing_state or _default_read_listing_state
    product_reader = read_product or _default_read_product
    planner = plan_selection or _default_plan_selection
    enqueue_regeneration = request_regeneration or _default_request_regeneration
    enqueue_batch = submit_batch or _default_submit_batch

    key = _text(confirm_key, MAX_KEY_LENGTH)
    if not key:
        return _error(CONFIRM_KEY_REQUIRED_CODE, "缺少确认标识 confirm_key", 422)

    record = active_store.find_proposal(scope_id, _text(proposal_id, MAX_ID_LENGTH))
    if record is None:
        return _error(PROPOSAL_NOT_FOUND_CODE, "指定的提议不存在", 404)

    expected_scope = _text(scope_digest, MAX_KEY_LENGTH)
    if expected_scope != str(record["scope_digest"]):
        return _error(
            SCOPE_TAMPERED_CODE,
            "确认时提交的范围摘要与预览不一致：本次不入队，请重新预览。",
            409,
            expected_scope_digest=expected_scope or None,
            previewed_scope_digest=str(record["scope_digest"]),
            previewed_product_ids=list(record["product_ids"]),
            writes=0,
            tasks_created=0,
        )
    expected_target = _text(target_digest, MAX_KEY_LENGTH)
    if expected_target != str(record["target_digest"]):
        return _error(
            VERSION_TAMPERED_CODE,
            "确认时提交的版本摘要与预览不一致：本次不入队，请重新预览。",
            409,
            expected_target_digest=expected_target or None,
            previewed_target_digest=str(record["target_digest"]),
            writes=0,
            tasks_created=0,
        )
    if product_ids is not None:
        submitted = _unique_ids(product_ids)
        if submitted != list(record["product_ids"]):
            return _error(
                SCOPE_TAMPERED_CODE,
                "确认时提交的商品范围与预览不一致：范围既不扩大也不静默缩小。",
                409,
                submitted_product_ids=submitted,
                previewed_product_ids=list(record["product_ids"]),
                writes=0,
                tasks_created=0,
            )
    if concurrency_budget is not None and int(concurrency_budget) != int(
        record["concurrency_budget"]
    ):
        return _error(
            BUDGET_CHANGED_CODE,
            "确认时提交的并发预算与预览不一致：本次不入队，请重新预览。",
            409,
            submitted_budget=int(concurrency_budget),
            previewed_budget=int(record["concurrency_budget"]),
            writes=0,
            tasks_created=0,
        )

    if str(record["status"]) == PROPOSAL_CONFIRMED:
        # 同一确认重放：只回放已保存的结果，不产生第二个有效批次。
        view = _proposal_view(record)
        return ProposalOutcome(
            200,
            _body(
                view,
                confirmed=False,
                replayed=True,
                writes=0,
                tasks_created=0,
                result=dict(record.get("result") or {}),
                message="该提议已确认过：回放原结果，不重复入队。",
            ),
            False,
        )

    if _expired(record):
        view = _proposal_view(record)
        return _error(
            PROPOSAL_EXPIRED_CODE,
            "预览已过期：本次不入队，请重新预览后再确认。",
            409,
            proposal=view,
            repreview_required=True,
            writes=0,
            tasks_created=0,
        )

    # 重新核对目标的当前状态：版本、范围与预算都必须仍然成立。
    current_targets = (
        [
            _regeneration_target(scope_id, str(target["product_id"]), listing_reader)
            for target in record["targets"]
        ]
        if record["tool"] == TOOL_PROPOSE_REGENERATION
        else [
            _batch_target(scope_id, str(target["product_id"]), product_reader)
            for target in record["targets"]
        ]
    )
    unready = _unready(current_targets)
    if unready:
        return _error(
            TARGET_CHANGED_CODE,
            "范围内有款已不可读或已失去手稿：本次不入队，请重新预览。",
            409,
            unready=unready,
            repreview_required=True,
            writes=0,
            tasks_created=0,
        )
    if _target_digest(current_targets) != str(record["target_digest"]):
        return _error(
            TARGET_CHANGED_CODE,
            "目标版本已变化：本次不入队，请重新预览。",
            409,
            previewed_target_digest=str(record["target_digest"]),
            current_target_digest=_target_digest(current_targets),
            repreview_required=True,
            writes=0,
            tasks_created=0,
        )

    if record["tool"] == TOOL_PROPOSE_BATCH_TASK:
        replanned = planner(
            scope_id=scope_id,
            product_ids=list(record["product_ids"]),
            import_batch_id=None,
            select_all=False,
            resolve_products=_known_products(product_reader),
            resolve_import_items=None,
        )
        if int(getattr(replanned, "status_code", 0)) != 200:
            return _error(
                SCOPE_CHANGED_CODE,
                "实际选择集合已变化：本次不入队，请重新预览。",
                409,
                detail=dict(getattr(replanned, "body", {}) or {}),
                repreview_required=True,
                writes=0,
                tasks_created=0,
            )
        replanned_digest = str(
            dict(getattr(replanned, "body", {}) or {}).get("selection_digest") or ""
        )
        if replanned_digest != str(record["selection_digest"]):
            return _error(
                SCOPE_CHANGED_CODE,
                "实际选择集合与预览不一致：范围既不扩大也不静默缩小，请重新预览。",
                409,
                previewed_selection_digest=str(record["selection_digest"]),
                current_selection_digest=replanned_digest,
                repreview_required=True,
                writes=0,
                tasks_created=0,
            )

    # 先按期望状态认领：并发确认只有一个能成功，另一个只会回放。
    try:
        active_store.commit(
            {
                "proposal_updates": [
                    {
                        "proposal_id": record["proposal_id"],
                        "expected_status": PROPOSAL_PREVIEWED,
                        "fields": {
                            "status": PROPOSAL_CONFIRMED,
                            "confirmed_at": _now(),
                            "confirm_key": key,
                        },
                    }
                ]
            }
        )
    except ProposalStateChangedError:
        latest = active_store.find_proposal(scope_id, record["proposal_id"])
        if latest is None:  # pragma: no cover - 并发下已被清理
            return _error(PROPOSAL_NOT_FOUND_CODE, "指定的提议不存在", 404)
        return ProposalOutcome(
            200,
            _body(
                _proposal_view(latest),
                confirmed=False,
                replayed=True,
                writes=0,
                tasks_created=0,
                result=dict(latest.get("result") or {}),
                message="该提议已由另一处确认：回放原结果，不重复入队。",
            ),
            False,
        )

    claimed = active_store.find_proposal(scope_id, record["proposal_id"]) or record
    if record["tool"] == TOOL_PROPOSE_REGENERATION:
        result = _enqueue_regeneration(
            scope_id=scope_id,
            record=claimed,
            targets=list(record["targets"]),
            request_regeneration=enqueue_regeneration,
        )
    else:
        result = _enqueue_batch(
            scope_id=scope_id,
            record=claimed,
            submit_batch=enqueue_batch,
            read_product=product_reader,
            dispatch=dispatch,
        )

    active_store.commit(
        {
            "proposal_updates": [
                {
                    "proposal_id": record["proposal_id"],
                    "fields": {"result": result},
                }
            ]
        }
    )
    final = active_store.find_proposal(scope_id, record["proposal_id"]) or claimed
    view = _proposal_view(final)
    return ProposalOutcome(
        200,
        _body(
            view,
            confirmed=True,
            replayed=False,
            writes=2,
            tasks_created=len(result.get("enqueued") or []),
            result=result,
        ),
        True,
    )


# --- 只读：确认卡与进度卡 -----------------------------------------------


def read_proposal(
    *,
    scope_id: str,
    proposal_id: str,
    read_candidate: Callable[[str, str, str], dict[str, Any]] | None = None,
    read_batch: Callable[[str, str], dict[str, Any]] | None = None,
    store: ProposalStore | None = None,
) -> dict[str, Any]:
    """读取提议与真实进度；只读，不推进任何状态，也不入队。"""
    active_store = _resolve_store(store)
    candidate_reader = read_candidate or _default_read_candidate
    batch_reader = read_batch or _default_read_batch

    record = active_store.find_proposal(scope_id, _text(proposal_id, MAX_ID_LENGTH))
    if record is None:
        return {
            "code": PROPOSAL_NOT_FOUND_CODE,
            "message": "指定的提议不存在",
            "guarantees": _guarantees(),
        }
    view = _proposal_view(record)
    result = dict(record.get("result") or {})

    items: list[dict[str, Any]] = []
    batch_state: dict[str, Any] | None = None
    if str(record["status"]) == PROPOSAL_CONFIRMED:
        if result.get("kind") == "regeneration":
            for row in result.get("enqueued") or []:
                state = candidate_reader(
                    scope_id, str(row["product_id"]), str(row["candidate_id"])
                )
                candidate = state.get("candidate") if isinstance(state, dict) else None
                items.append(
                    {
                        "product_id": str(row["product_id"]),
                        "listing_id": row.get("listing_id"),
                        "candidate_id": str(row["candidate_id"]),
                        "status": None if candidate is None else candidate.get("status"),
                        "status_label": None
                        if candidate is None
                        else candidate.get("status_label"),
                        "field": None if candidate is None else candidate.get("field"),
                        "style": None if candidate is None else candidate.get("style"),
                        "base_version": None
                        if candidate is None
                        else candidate.get("base_version"),
                        "adopted_revision_id": None
                        if candidate is None
                        else candidate.get("adopted_revision_id"),
                        "candidate": candidate,
                    }
                )
        elif result.get("kind") == "batch" and result.get("batch_id"):
            batch_state = batch_reader(scope_id, str(result["batch_id"]))
            items = [
                {
                    "product_id": str(item["product_id"]),
                    "task_id": item.get("task_id"),
                    "status": item.get("status"),
                    "status_label": item.get("status_label"),
                    "attempt": item.get("attempt"),
                    "failure_label": item.get("failure_label"),
                    "waiting_reason": item.get("waiting_reason"),
                }
                for item in (batch_state.get("items") or [])
            ]

    return _body(
        view,
        card={
            "card_type": CARD_TASK_PROGRESS,
            "resource_id": view["proposal_id"],
            "source_tool": view["tool"],
            "payload": {
                "proposal_id": view["proposal_id"],
                "status": view["status"],
                "status_label": view["status_label"],
                "enqueued": view["enqueued"],
                "product_count": view["product_count"],
                "items": items,
            },
        },
        progress={
            "enqueued": view["enqueued"],
            "item_count": len(items),
            "items": items,
            "batch": None if batch_state is None else batch_state.get("batch"),
            "summary": None if batch_state is None else batch_state.get("summary"),
        },
        errors=list(result.get("errors") or []),
    )


def list_proposals(
    *,
    scope_id: str,
    limit: int = DEFAULT_LIST_LIMIT,
    store: ProposalStore | None = None,
) -> dict[str, Any]:
    """列出该范围内的提议及各自状态；只读。"""
    active_store = _resolve_store(store)
    bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
    rows = active_store.list_proposals(scope_id, bounded)
    return {
        "proposal_version": PROPOSAL_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "scope_id": scope_id,
        "proposals": [_proposal_view(row) for row in rows],
        "guarantees": _guarantees(),
    }


def delete_scope_data(scope_id: str, store: ProposalStore | None = None) -> int:
    """清理该范围内的提议；只用于演示实例重置。"""
    return _resolve_store(store).delete_scope_data(scope_id)
