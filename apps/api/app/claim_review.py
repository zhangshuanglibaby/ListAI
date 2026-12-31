"""核验商品声明并审批指定刊登版本（任务 30）。

本模块是**第一个能置真 ``approved`` 的模块**，也是**唯一**的置真点：

- **只有人工 admin 会话能批准。** 写端点必须同时通过 admin 会话、来源校验、CSRF 与
  幂等键；``AUTO_APPROVE`` 恒为 ``False``，机器、模型与评分都不能替人批准。
  ``approved`` / ``listing_approved`` 只在 ``decision == "approve"`` 的记录上为真，
  ``approved_for_export`` 在本模块恒为假（无图确认与导出属于后续任务）。
- **审批刊登稿不等于确认商品事实。** 本模块对核实存储**只有读权限**：
  不调用核实存储的人工决定入口，不新增任何 ``confirmed`` 置真路径，也不直接写事实。
- **阻断不能被绕过。** 存在阻断项、必检未通过、警告缺理由或上下文不是当前时，
  批准请求在**服务层**就被拒绝（零写入），不依赖前端禁用按钮。
  评分只影响建议，``score_cannot_clear_blocking`` 恒为真。
- **不信任落库结论。** 审批前对被审修订整束重跑 ``listing_generation._verify_fields``
  （经 ``listing_revisions._verify`` 转发），并重新读取当前事实、当前变体集合、
  当前确认售价与当前规则版本。
- **批准绑定完整上下文。** 批准记录绑定被审修订、事实修订、刊登修订、规则集版本与摘要、
  完整变体集合、确认售价集合与文案摘要；任一维度变化后旧批准被 ``REVIEW_CURRENT``
  阻断，列表区分待更新、待审与合格。
- **审的是指定修订版本。** ``revision_id`` / ``revision_version`` 指向
  ``listing_revision_versions`` 的某一版，不是默认取最新稿；历史修订与审批记录都只追加。
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import text

from . import conflict_analysis, evidence_review, listing_generation
from . import listing_prices
from . import listing_revisions
from . import listings
from . import normalize_candidates as nc
from .db import create_database_engine

LOGGER = logging.getLogger("listai.claim_review")

CAPABILITY = "claim_review"
REVIEW_VERSION = "claim-review-v1"
MODE = "replay"
REPLAY_MODEL_ID: str | None = None
REPLAY_DISPLAY_NAME: str | None = None

# 机器永远不能替人确认，也不能替人批准。
HUMAN_ONLY = True
AUTO_CONFIRM = False
AUTO_APPROVE = False

# --- 决定 ---------------------------------------------------------------

DECISION_SUBMIT = "submit"
DECISION_RETURN = "return"
DECISION_APPROVE = "approve"
VALID_DECISIONS: tuple[str, ...] = (DECISION_SUBMIT, DECISION_RETURN, DECISION_APPROVE)

DECISION_LABELS: dict[str, str] = {
    DECISION_SUBMIT: "提交核验",
    DECISION_RETURN: "退回修正",
    DECISION_APPROVE: "批准",
}

# --- 列表状态 -----------------------------------------------------------

STATE_NEEDS_UPDATE = "NEEDS_UPDATE"
STATE_PENDING_REVIEW = "PENDING_REVIEW"
STATE_ELIGIBLE = "ELIGIBLE"
VALID_STATES: tuple[str, ...] = (STATE_NEEDS_UPDATE, STATE_PENDING_REVIEW, STATE_ELIGIBLE)

STATE_LABELS: dict[str, str] = {
    STATE_NEEDS_UPDATE: "待更新：上下文已变，旧批准不能继续用",
    STATE_PENDING_REVIEW: "待审：还没有对当前上下文生效的批准",
    STATE_ELIGIBLE: "合格：批准对当前上下文仍然有效",
}

# --- 语义分类 -----------------------------------------------------------

CLASS_SUPPORTED = "SUPPORTED"
CLASS_CONTRADICTED = "CONTRADICTED"
CLASS_UNSUPPORTED = "UNSUPPORTED"
CLASS_SCOPE_ERROR = "SCOPE_ERROR"
CLASS_NON_OBJECTIVE = "NON_OBJECTIVE"
VALID_CLASSIFICATIONS: tuple[str, ...] = (
    CLASS_SUPPORTED,
    CLASS_CONTRADICTED,
    CLASS_UNSUPPORTED,
    CLASS_SCOPE_ERROR,
    CLASS_NON_OBJECTIVE,
)

CLASSIFICATION_LABELS: dict[str, str] = {
    CLASS_SUPPORTED: "有依据",
    CLASS_CONTRADICTED: "与已确认事实矛盾",
    CLASS_UNSUPPORTED: "无依据",
    CLASS_SCOPE_ERROR: "范围错误",
    CLASS_NON_OBJECTIVE: "非客观声明",
}

LEVEL_BLOCKING = conflict_analysis.LEVEL_BLOCKING
LEVEL_WARNING = conflict_analysis.LEVEL_WARNING
LEVEL_ADVISORY = conflict_analysis.LEVEL_ADVISORY

# --- 规则 ---------------------------------------------------------------

RULE_FACT_SCOPE = conflict_analysis.RULE_FACT_SCOPE
RULE_CLAIM_SUPPORT = conflict_analysis.RULE_CLAIM_SUPPORT
RULE_MEDIA_QUALITY = conflict_analysis.RULE_MEDIA_QUALITY
RULE_PRICE_REQUIRED = listing_prices.PRICE_REQUIRED_RULE
RULE_REVIEW_CURRENT = "REVIEW_CURRENT"
RULE_COPY_STYLE = "COPY_STYLE"

RULE_SET_VERSION = "claim-review-rules-v1"

# 规则记录包含来源、版本、级别、触发对象与修复动作；本模块只引用，不改写级别。
# FACT_SCOPE / CLAIM_SUPPORT / MEDIA_QUALITY 的来源与版本直接取自 #19 的规则表，
# 保证同一规则在全项目只有一份版本标识。
RULES: tuple[dict[str, Any], ...] = (
    {
        "rule": RULE_FACT_SCOPE,
        "source": conflict_analysis.RULE_BY_NAME[RULE_FACT_SCOPE]["source"],
        "source_kind": conflict_analysis.RULE_BY_NAME[RULE_FACT_SCOPE]["source_kind"],
        "version": conflict_analysis.RULE_BY_NAME[RULE_FACT_SCOPE]["version"],
        "declared_level": conflict_analysis.RULE_BY_NAME[RULE_FACT_SCOPE]["declared_level"],
        "declared_level_label": conflict_analysis.RULE_BY_NAME[RULE_FACT_SCOPE][
            "declared_level_label"
        ],
        "summary": conflict_analysis.RULE_BY_NAME[RULE_FACT_SCOPE]["summary"],
        "applies_to": "关键事实冲突、范围不明或影响将导出内容",
        "remedy": "补齐或修正事实后重新核验；非必填且不采用的未知信息记录理由后可继续",
    },
    {
        "rule": RULE_CLAIM_SUPPORT,
        "source": conflict_analysis.RULE_BY_NAME[RULE_CLAIM_SUPPORT]["source"],
        "source_kind": conflict_analysis.RULE_BY_NAME[RULE_CLAIM_SUPPORT]["source_kind"],
        "version": conflict_analysis.RULE_BY_NAME[RULE_CLAIM_SUPPORT]["version"],
        "declared_level": conflict_analysis.RULE_BY_NAME[RULE_CLAIM_SUPPORT]["declared_level"],
        "declared_level_label": conflict_analysis.RULE_BY_NAME[RULE_CLAIM_SUPPORT][
            "declared_level_label"
        ],
        "summary": conflict_analysis.RULE_BY_NAME[RULE_CLAIM_SUPPORT]["summary"],
        "applies_to": "无依据的完全防水、防盗、终身保修、销量或认证承诺，以及错误容量范围",
        "remedy": "改写或删除该声明后重新核验",
    },
    {
        "rule": RULE_MEDIA_QUALITY,
        "source": conflict_analysis.RULE_BY_NAME[RULE_MEDIA_QUALITY]["source"],
        "source_kind": conflict_analysis.RULE_BY_NAME[RULE_MEDIA_QUALITY]["source_kind"],
        "version": conflict_analysis.RULE_BY_NAME[RULE_MEDIA_QUALITY]["version"],
        "declared_level": conflict_analysis.RULE_BY_NAME[RULE_MEDIA_QUALITY]["declared_level"],
        "declared_level_label": conflict_analysis.RULE_BY_NAME[RULE_MEDIA_QUALITY][
            "declared_level_label"
        ],
        "summary": conflict_analysis.RULE_BY_NAME[RULE_MEDIA_QUALITY]["summary"],
        "applies_to": "图片分辨率、重复图与非关键角度",
        "remedy": "提示补件；关键参数不可识别时按 FACT_SCOPE 处理",
    },
    {
        "rule": RULE_PRICE_REQUIRED,
        "source": "企业规范",
        "source_kind": "enterprise",
        "version": "price-required-v1",
        "declared_level": "blocking",
        "declared_level_label": "阻断",
        "summary": "每个变体必须有人工确认的有效美元金额；不以人民币进价替代，不以空值默认零",
        "applies_to": "在册的每一个变体",
        "remedy": "补齐并人工确认美元售价后重新核验",
    },
    {
        "rule": RULE_REVIEW_CURRENT,
        "source": "企业规范",
        "source_kind": "enterprise",
        "version": "review-current-v1",
        "declared_level": "blocking",
        "declared_level_label": "阻断",
        "summary": "批准须对应当前刊登、事实、规则和变体集合，任一影响导出的变更均需重新核验",
        "applies_to": "被审修订与既有批准记录",
        "remedy": "按最新上下文重新核验并重新批准",
    },
    {
        "rule": RULE_COPY_STYLE,
        "source": "企业规范",
        "source_kind": "enterprise",
        "version": "copy-style-v1",
        "declared_level": "advisory",
        "declared_level_label": "建议",
        "summary": "非事实性的表达优化由运营按需采纳",
        "applies_to": "非客观声明",
        "remedy": "可跳过；采纳与否不影响放行",
    },
)

RULE_BY_NAME: dict[str, dict[str, Any]] = {rule["rule"]: rule for rule in RULES}

# --- 程序核对 -----------------------------------------------------------

CHECK_NUMERIC = "numeric"
CHECK_SCOPE = "scope"
CHECK_VARIANTS = "variants"
CHECK_PRICE = "price"
CHECK_VERSION = "version"
CHECK_COPY = "copy"
REQUIRED_CHECKS: tuple[str, ...] = (
    CHECK_NUMERIC,
    CHECK_SCOPE,
    CHECK_VARIANTS,
    CHECK_PRICE,
    CHECK_VERSION,
    CHECK_COPY,
)

CHECK_LABELS: dict[str, str] = {
    CHECK_NUMERIC: "数值：文案里的数字必须能追溯到已确认事实",
    CHECK_SCOPE: "范围：整款句子不得带规格取值，规格句子必须被事实覆盖",
    CHECK_VARIANTS: "完整变体：核验必须覆盖在册的每一个变体",
    CHECK_PRICE: "售价：每个变体都要有人工确认的有效美元金额",
    CHECK_VERSION: "版本：被审修订必须对应当前刊登与当前事实修订",
    CHECK_COPY: "结构与引用：整束重跑生成层的越界与结构校验",
}

# --- 无依据承诺（CLAIM_SUPPORT 阻断） -----------------------------------

# 本模块比生成层多覆盖的承诺：生成层的越界校验只拦「已确认声明的强度阶梯」，
# 下面这些承诺没有任何已确认事实可以支撑，出现即阻断。
UNSUPPORTED_CLAIM_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "anti_theft",
        (
            "anti-theft",
            "anti theft",
            "antitheft",
            "theft-proof",
            "theft proof",
            "theft-resistant",
            "theft resistant",
            "security lock",
            "anti-theft lock",
        ),
    ),
    (
        "lifetime_warranty",
        (
            "lifetime warranty",
            "lifetime guarantee",
            "lifetime replacement",
            "lifetime limited warranty",
            "forever warranty",
        ),
    ),
    (
        "sales",
        (
            "best seller",
            "best-seller",
            "best selling",
            "best-selling",
            "top seller",
            "top-selling",
            "most popular",
            "sold over",
            "sold more than",
            "no.1",
            "#1",
        ),
    ),
    (
        "certification",
        (
            "certified",
            "certification",
            "iso 9001",
            "iso9001",
            "ul listed",
            "fda approved",
            "officially approved",
        ),
    ),
    (
        "guarantee",
        (
            "guaranteed",
            "guarantee",
            "100% satisfaction",
            "unbreakable",
            "indestructible",
            "miracle",
        ),
    ),
)

UNSUPPORTED_CLAIM_LABELS: dict[str, str] = {
    "anti_theft": "防盗承诺",
    "lifetime_warranty": "终身保修承诺",
    "sales": "销量承诺",
    "certification": "认证承诺",
    "guarantee": "无条件保证承诺",
}

# 非客观声明：只给建议，不阻断。
NON_OBJECTIVE_TOKENS: tuple[str, ...] = (
    "perfect",
    "perfectly",
    "amazing",
    "ultimate",
    "best",
    "premium",
    "world-class",
    "unbeatable",
    "must-have",
    "favorite",
    "favourite",
    "stunning",
    "exceptional",
    "superior",
    "ideal",
    "gorgeous",
    "sleek",
    "versatile",
    "stylish",
    "flawless",
    "incredible",
    "outstanding",
    "top-notch",
    "high-end",
    "luxury",
)

_NON_OBJECTIVE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(token) for token in NON_OBJECTIVE_TOKENS) + r")\b",
    re.IGNORECASE,
)

# 文案里的数值：值与紧随其后的单位（单位可缺省）。
_NUMERIC_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(%|g|kg|mg|ml|l|cm|mm|m|in|oz|lb)?\b", re.IGNORECASE)

# --- 错误码 -------------------------------------------------------------

LISTING_NOT_FOUND_CODE = "LISTING_NOT_FOUND"
REVISION_NOT_FOUND_CODE = "REVISION_NOT_FOUND"
EXPECTED_VERSION_REQUIRED_CODE = "EXPECTED_VERSION_REQUIRED"
REVISION_VERSION_CONFLICT_CODE = "REVISION_VERSION_CONFLICT"
DECISION_INVALID_CODE = "DECISION_INVALID"
REASON_REQUIRED_CODE = "REASON_REQUIRED"
IDEMPOTENCY_KEY_REQUIRED_CODE = "IDEMPOTENCY_KEY_REQUIRED"
BLOCKING_FINDINGS_OPEN_CODE = "BLOCKING_FINDINGS_OPEN"
REQUIRED_CHECK_FAILED_CODE = "REQUIRED_CHECK_FAILED"
WARNING_REASON_REQUIRED_CODE = "WARNING_REASON_REQUIRED"
REVIEW_NOT_CURRENT_CODE = "REVIEW_NOT_CURRENT"
REVIEW_KEY_REUSED_CODE = "REVIEW_KEY_REUSED"
REVIEW_NOT_FOUND_CODE = "REVIEW_NOT_FOUND"

MAX_REASON_LENGTH = 500
MAX_NOTE_LENGTH = 200
MAX_WARNING_REASON_LENGTH = 300
MAX_STATEMENT_LENGTH = listing_generation.MAX_STATEMENT_LENGTH
MAX_VALUE_LENGTH = listing_generation.MAX_VALUE_LENGTH

DEFAULT_HISTORY_LIMIT = 200
MAX_HISTORY_LIMIT = 500

# 与迁移 0026_claim_review 保持一致；使用 IF NOT EXISTS，
# 迁移未执行时按需补建，应用先于迁移建表后迁移仍可重复执行。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS claim_review_records (
        review_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        revision_id TEXT NOT NULL,
        revision_version INTEGER NOT NULL,
        decision TEXT NOT NULL
            CHECK (decision IN ('submit', 'return', 'approve')),
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        listing_approved BOOLEAN NOT NULL DEFAULT FALSE,
        approved_for_export BOOLEAN NOT NULL DEFAULT FALSE,
        reason TEXT,
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        fact_revision INTEGER NOT NULL,
        listing_revision INTEGER NOT NULL,
        rule_set_version TEXT NOT NULL,
        rule_set_digest TEXT NOT NULL,
        variant_set_digest TEXT NOT NULL,
        price_digest TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        context_digest TEXT NOT NULL,
        checks TEXT NOT NULL DEFAULT '[]',
        findings TEXT NOT NULL DEFAULT '[]',
        warning_reasons TEXT NOT NULL DEFAULT '{}',
        blocking_count INTEGER NOT NULL DEFAULT 0,
        warning_count INTEGER NOT NULL DEFAULT 0,
        advisory_count INTEGER NOT NULL DEFAULT 0,
        score INTEGER NOT NULL DEFAULT 0,
        submitted_score INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (scope_id, idempotency_key),
        CHECK ((decision = 'approve') = approved),
        CHECK ((decision = 'approve') = listing_approved),
        CHECK (approved_for_export = FALSE)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_claim_review_records_product "
    "ON claim_review_records (scope_id, product_id, listing_id, created_at, review_id)",
)


_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


class ClaimReviewStoreError(RuntimeError):
    """审批存储不可用；调用方应返回通用错误，不泄漏细节。"""


class ReviewKeyTakenError(RuntimeError):
    """同一范围下的幂等键已被占用：本次不写入任何记录。"""

    def __init__(self, scope_id: str, idempotency_key: str) -> None:
        super().__init__("claim review key already used")
        self.scope_id = scope_id
        self.idempotency_key = idempotency_key


# --- 小工具 -------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(data: bytes) -> str:
    return listing_generation._digest(data)


def _canonical_json(value: Any) -> str:
    return listing_generation._canonical_json(value)


def _iso(value: Any) -> str | None:
    return listing_generation._iso(value)


def _text(value: Any, limit: int) -> str:
    return listing_generation._text(value, limit)


def _sku_ids(values: Any) -> list[str]:
    return listing_generation._sku_ids(values)


def _loads_dict(value: Any) -> dict[str, Any]:
    return listing_generation._loads_dict(value)


def _loads_list(value: Any) -> list[Any]:
    return listing_generation._loads_list(value)


def _digest_of(value: Any) -> str:
    return _digest(_canonical_json(value).encode("utf-8"))


_RECORD_TIMESTAMP_FIELDS = ("created_at",)


def _normalize_stored(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """内存替身读回时与 PostgreSQL 行映射保持一致：时间列一律输出 ISO 字符串。"""
    for name in fields:
        if name in record:
            record[name] = _iso(record[name])
    return record


def rule_set_digest() -> str:
    """当前规则集的内容摘要：规则集版本或任一规则的来源、版本、级别、摘要变化都会改变它。"""
    return _digest_of(
        {
            "rule_set_version": RULE_SET_VERSION,
            "rules": [
                {
                    "rule": rule["rule"],
                    "source": rule["source"],
                    "version": rule["version"],
                    "declared_level": rule["declared_level"],
                    "summary": rule["summary"],
                }
                for rule in RULES
            ],
        }
    )


def rule_catalogue() -> list[dict[str, Any]]:
    """可查的规则来源与版本：每条规则都带来源、版本、级别、适用对象与修复动作。"""
    return [
        {
            "rule": rule["rule"],
            "source": rule["source"],
            "source_kind": rule["source_kind"],
            "version": rule["version"],
            "declared_level": rule["declared_level"],
            "declared_level_label": rule["declared_level_label"],
            "summary": rule["summary"],
            "applies_to": rule["applies_to"],
            "remedy": rule["remedy"],
        }
        for rule in RULES
    ]


# --- 存储表面 -----------------------------------------------------------

_RECORD_COLUMNS = (
    "review_id, scope_id, product_id, listing_id, revision_id, revision_version, "
    "decision, approved, listing_approved, approved_for_export, reason, actor, "
    "idempotency_key, request_fingerprint, fact_revision, listing_revision, "
    "rule_set_version, rule_set_digest, variant_set_digest, price_digest, "
    "content_digest, context_digest, checks, findings, warning_reasons, "
    "blocking_count, warning_count, advisory_count, score, submitted_score, created_at"
)


def _record_row(row: Any) -> dict[str, Any]:
    keys = _RECORD_COLUMNS.split(", ")
    record = dict(zip(keys, row))
    record["revision_version"] = int(record["revision_version"])
    record["approved"] = bool(record["approved"])
    record["listing_approved"] = bool(record["listing_approved"])
    record["approved_for_export"] = bool(record["approved_for_export"])
    record["fact_revision"] = int(record["fact_revision"])
    record["listing_revision"] = int(record["listing_revision"])
    record["checks"] = _loads_list(record["checks"])
    record["findings"] = _loads_list(record["findings"])
    record["warning_reasons"] = _loads_dict(record["warning_reasons"])
    record["blocking_count"] = int(record["blocking_count"])
    record["warning_count"] = int(record["warning_count"])
    record["advisory_count"] = int(record["advisory_count"])
    record["score"] = int(record["score"])
    record["submitted_score"] = (
        None if record["submitted_score"] is None else int(record["submitted_score"])
    )
    record["created_at"] = _iso(record["created_at"])
    return record


class ClaimReviewStore:
    """审批记录的读写表面。

    PostgreSQL 实现与内存替身实现同一组方法；服务层只依赖这一组方法。
    ``commit`` 是唯一的写入口，且**只有插入路径**：本表面不提供任何更新或删除方法，
    旧审记录永远保留。
    """

    def find_record(self, scope_id: str, review_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def find_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_records(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


_RECORD_INSERT = (
    "INSERT INTO claim_review_records (review_id, scope_id, product_id, listing_id, "
    "revision_id, revision_version, decision, approved, listing_approved, "
    "approved_for_export, reason, actor, idempotency_key, request_fingerprint, "
    "fact_revision, listing_revision, rule_set_version, rule_set_digest, "
    "variant_set_digest, price_digest, content_digest, context_digest, checks, findings, "
    "warning_reasons, blocking_count, warning_count, advisory_count, score, "
    "submitted_score) "
    "VALUES (:review_id, :scope_id, :product_id, :listing_id, :revision_id, "
    ":revision_version, :decision, :approved, :listing_approved, :approved_for_export, "
    ":reason, :actor, :idempotency_key, :request_fingerprint, :fact_revision, "
    ":listing_revision, :rule_set_version, :rule_set_digest, :variant_set_digest, "
    ":price_digest, :content_digest, :context_digest, :checks, :findings, "
    ":warning_reasons, :blocking_count, :warning_count, :advisory_count, :score, "
    ":submitted_score)"
)


class PostgresClaimReviewStore(ClaimReviewStore):
    """PostgreSQL 审批存储；表结构与迁移 0026 一致。

    ``commit`` 把整束写入放进**一个** ``engine.begin()`` 事务：任何一步失败整束回滚。
    记录表只有 ``INSERT``；幂等键唯一锚点冲突即判定为重复提交，本次不写任何记录。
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
                raise ClaimReviewStoreError("claim review storage unavailable") from exc
            try:
                with engine.begin() as connection:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(text(statement))
            except ClaimReviewStoreError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
                raise ClaimReviewStoreError("claim review storage unavailable") from exc
            finally:
                engine.dispose()
            _SCHEMA_READY = True

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[Any]:
        self._prepare_schema()
        try:
            engine = create_database_engine()
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ClaimReviewStoreError("claim review storage unavailable") from exc
        try:
            if write:
                with engine.begin() as connection:
                    yield connection
            else:
                with engine.connect() as connection:
                    yield connection
        except (ClaimReviewStoreError, ReviewKeyTakenError):
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储不可用
            raise ClaimReviewStoreError("claim review storage unavailable") from exc
        finally:
            engine.dispose()

    def find_record(self, scope_id: str, review_id: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_RECORD_COLUMNS} FROM claim_review_records "
                    "WHERE scope_id = :scope_id AND review_id = :review_id"
                ),
                {"scope_id": scope_id, "review_id": review_id},
            ).first()
        return None if row is None else _record_row(row)

    def find_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._connection(write=False) as connection:
            row = connection.execute(
                text(
                    f"SELECT {_RECORD_COLUMNS} FROM claim_review_records "
                    "WHERE scope_id = :scope_id AND idempotency_key = :idempotency_key"
                ),
                {"scope_id": scope_id, "idempotency_key": idempotency_key},
            ).first()
        return None if row is None else _record_row(row)

    def list_records(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        clause = "WHERE scope_id = :scope_id"
        params: dict[str, Any] = {"scope_id": scope_id}
        if product_id is not None:
            clause += " AND product_id = :product_id"
            params["product_id"] = product_id
        if listing_id is not None:
            clause += " AND listing_id = :listing_id"
            params["listing_id"] = listing_id
        with self._connection(write=False) as connection:
            rows = connection.execute(
                text(
                    f"SELECT {_RECORD_COLUMNS} FROM claim_review_records {clause} "
                    "ORDER BY created_at, review_id"
                ),
                params,
            ).all()
        return [_record_row(row) for row in rows]

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        with self._connection(write=True) as connection:
            for row in bundle.get("records") or []:
                params = dict(row)
                params["checks"] = _canonical_json(row.get("checks") or [])
                params["findings"] = _canonical_json(row.get("findings") or [])
                params["warning_reasons"] = _canonical_json(row.get("warning_reasons") or {})
                try:
                    connection.execute(text(_RECORD_INSERT), params)
                except Exception as exc:  # noqa: BLE001 - 幂等键唯一锚点冲突
                    message = str(exc).lower()
                    if "duplicate key" in message or "unique" in message:
                        raise ReviewKeyTakenError(
                            row["scope_id"], row["idempotency_key"]
                        ) from exc
                    raise
        return {"committed": True}


class InMemoryClaimReviewStore(ClaimReviewStore):
    """内存替身：语义与 PostgreSQL 实现逐条对应，供契约测试注入。

    ``commit`` 先整体校验（幂等键唯一）再整体落库：任何一步不满足都不产生半套写入。
    ``writes`` 记录每一次写调用，供「拒绝路径零副作用」的断言使用。
    生产路径只使用 ``PostgresClaimReviewStore``；本实现不替代落库。
    """

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []

    def find_record(self, scope_id: str, review_id: str) -> dict[str, Any] | None:
        found = self.records.get(review_id)
        if found is None or found["scope_id"] != scope_id:
            return None
        return _normalize_stored(dict(found), _RECORD_TIMESTAMP_FIELDS)

    def find_by_key(self, scope_id: str, idempotency_key: str) -> dict[str, Any] | None:
        for row in self.records.values():
            if row["scope_id"] == scope_id and row["idempotency_key"] == idempotency_key:
                return _normalize_stored(dict(row), _RECORD_TIMESTAMP_FIELDS)
        return None

    def list_records(
        self, scope_id: str, product_id: str | None = None, listing_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows = [
            _normalize_stored(dict(row), _RECORD_TIMESTAMP_FIELDS)
            for row in self.records.values()
            if row["scope_id"] == scope_id
            and (product_id is None or row["product_id"] == product_id)
            and (listing_id is None or row["listing_id"] == listing_id)
        ]
        rows.sort(key=lambda row: (row["created_at"] or "", row["review_id"]))
        return rows

    def commit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.writes.append("commit")
        records = list(bundle.get("records") or [])

        # 1. 整体校验：幂等键与主键都必须唯一，任何一条不满足就整束不写。
        for row in records:
            if self.find_by_key(row["scope_id"], row["idempotency_key"]) is not None:
                raise ReviewKeyTakenError(row["scope_id"], row["idempotency_key"])
            if row["review_id"] in self.records:
                raise ReviewKeyTakenError(row["scope_id"], row["idempotency_key"])

        # 2. 全部校验通过后才开始落库；记录只插入，没有任何更新或删除路径。
        for row in records:
            self.records[row["review_id"]] = {
                "review_id": row["review_id"],
                "scope_id": row["scope_id"],
                "product_id": row["product_id"],
                "listing_id": row["listing_id"],
                "revision_id": row["revision_id"],
                "revision_version": int(row["revision_version"]),
                "decision": row["decision"],
                "approved": bool(row["approved"]),
                "listing_approved": bool(row["listing_approved"]),
                "approved_for_export": bool(row["approved_for_export"]),
                "reason": row.get("reason"),
                "actor": row["actor"],
                "idempotency_key": row["idempotency_key"],
                "request_fingerprint": row["request_fingerprint"],
                "fact_revision": int(row["fact_revision"]),
                "listing_revision": int(row["listing_revision"]),
                "rule_set_version": row["rule_set_version"],
                "rule_set_digest": row["rule_set_digest"],
                "variant_set_digest": row["variant_set_digest"],
                "price_digest": row["price_digest"],
                "content_digest": row["content_digest"],
                "context_digest": row["context_digest"],
                "checks": list(row.get("checks") or []),
                "findings": list(row.get("findings") or []),
                "warning_reasons": dict(row.get("warning_reasons") or {}),
                "blocking_count": int(row.get("blocking_count") or 0),
                "warning_count": int(row.get("warning_count") or 0),
                "advisory_count": int(row.get("advisory_count") or 0),
                "score": int(row.get("score") or 0),
                "submitted_score": row.get("submitted_score"),
                "created_at": _iso(_now()),
            }
        return {"committed": True}


_STORE: ClaimReviewStore | None = None


def bind_store(store: ClaimReviewStore | None) -> None:
    """测试注入内存替身；传 ``None`` 恢复按需解析。"""
    global _STORE
    _STORE = store


def _resolve_store(store: ClaimReviewStore | None = None) -> ClaimReviewStore:
    if store is not None:
        return store
    if _STORE is not None:
        return _STORE
    return PostgresClaimReviewStore()


def _resolve_revision_store(revision_store: Any | None) -> Any:
    return listing_revisions._resolve_store(revision_store)


def _resolve_review_store(review_store: Any | None) -> Any:
    return review_store if review_store is not None else evidence_review._resolve_store()


def _resolve_listing_source(listing_source: Any | None) -> Any:
    return listing_source if listing_source is not None else listings


# --- 结果与视图 ---------------------------------------------------------


@dataclass
class ReviewOutcome:
    """一次审批协调的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _guarantees(approved: bool) -> dict[str, Any]:
    """结构性保证：只有人工能批准，阻断不能绕过，批准绑定完整上下文。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "auto_approve": AUTO_APPROVE,
        "human_only": HUMAN_ONLY,
        "machine_may_confirm": False,
        "machine_may_approve": False,
        "approved": bool(approved),
        "listing_approved": bool(approved),
        "approved_for_export": False,
        "approval_requires_admin_session": True,
        "approval_requires_origin_and_csrf": True,
        "approval_requires_idempotency_key": True,
        "blocking_cannot_be_bypassed": True,
        "backend_refuses_blocked_approval": True,
        "score_cannot_clear_blocking": True,
        "score_effect": "advisory_only",
        "warnings_require_reason": True,
        "approval_binds_facts_listing_rules_and_variants": True,
        "review_current_blocks_stale_approval": True,
        "records_append_only": True,
        "old_reviews_kept": True,
        "may_confirm_facts": False,
        "may_change_price": False,
        "may_change_sku": False,
        "may_change_copy": False,
        "media_quality_applicable": False,
    }


def _error(code: str, message: str, status_code: int, **extra: Any) -> ReviewOutcome:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra)
    body["guarantees"] = _guarantees(False)
    return ReviewOutcome(status_code, body, False)


def _rule_view(rule: str) -> dict[str, Any]:
    item = RULE_BY_NAME.get(rule)
    if item is None:  # pragma: no cover - 规则表是模块内的封闭集合
        return {"rule": rule, "source": "", "version": "", "declared_level": "", "summary": ""}
    return {
        "rule": item["rule"],
        "source": item["source"],
        "source_kind": item["source_kind"],
        "version": item["version"],
        "declared_level": item["declared_level"],
        "declared_level_label": item["declared_level_label"],
        "summary": item["summary"],
        "applies_to": item["applies_to"],
        "remedy": item["remedy"],
    }


def _finding(
    *,
    finding_id: str,
    field: str,
    position: int,
    text: str,
    fact_ids: list[str],
    classification: str,
    rule: str,
    level: str,
    reason: str,
    kind: str = "claim",
    tokens: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "finding_id": finding_id,
        "field": field,
        "field_label": listing_revisions.FIELD_LABELS.get(field, field),
        "position": int(position),
        "text": text,
        "fact_ids": list(fact_ids),
        "classification": classification,
        "classification_label": CLASSIFICATION_LABELS.get(classification, classification),
        "rule": rule,
        "rule_source": _rule_view(rule)["source"],
        "rule_version": _rule_view(rule)["version"],
        "level": level,
        "level_label": conflict_analysis.LEVEL_LABELS.get(level, level),
        "kind": kind,
        "reason": reason,
        "tokens": list(tokens or []),
    }


def _record_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "review_id": row["review_id"],
        "scope_id": row["scope_id"],
        "product_id": row["product_id"],
        "listing_id": row["listing_id"],
        "revision_id": row["revision_id"],
        "revision_version": int(row["revision_version"]),
        "decision": row["decision"],
        "decision_label": DECISION_LABELS.get(row["decision"], row["decision"]),
        "approved": bool(row["approved"]),
        "listing_approved": bool(row["listing_approved"]),
        "approved_for_export": bool(row["approved_for_export"]),
        "reason": row.get("reason"),
        "actor": row["actor"],
        "idempotency_key": row["idempotency_key"],
        "fact_revision": int(row["fact_revision"]),
        "listing_revision": int(row["listing_revision"]),
        "rule_set_version": row["rule_set_version"],
        "rule_set_digest": row["rule_set_digest"],
        "variant_set_digest": row["variant_set_digest"],
        "price_digest": row["price_digest"],
        "content_digest": row["content_digest"],
        "context_digest": row["context_digest"],
        "checks": list(row.get("checks") or []),
        "findings": list(row.get("findings") or []),
        "warning_reasons": dict(row.get("warning_reasons") or {}),
        "blocking_count": int(row.get("blocking_count") or 0),
        "warning_count": int(row.get("warning_count") or 0),
        "advisory_count": int(row.get("advisory_count") or 0),
        "score": int(row.get("score") or 0),
        "submitted_score": row.get("submitted_score"),
        "read_only": True,
        "created_at": row.get("created_at"),
    }


# --- 只读阶段：定位刊登与修订 -------------------------------------------


def _listing_or_error(
    listing_source: Any, scope_id: str, product_id: str, listing_id: str | None
) -> tuple[Any | None, dict[str, Any] | None, ReviewOutcome | None]:
    record = listing_source.find_listing_by_product(scope_id, product_id)
    if record is None:
        return None, None, _error(LISTING_NOT_FOUND_CODE, "该商品还没有模拟美国站刊登", 404)
    view = listing_generation._listing_view(record)
    if listing_id is not None and str(listing_id) != view["listing_id"]:
        return None, None, _error(LISTING_NOT_FOUND_CODE, "指定的刊登不属于该商品", 404)
    return record, view, None


def _revisions_of(
    revision_store: Any, scope_id: str, product_id: str, listing_id: str
) -> list[dict[str, Any]]:
    return [
        row
        for row in revision_store.list_revisions(scope_id, product_id, listing_id)
        if str(row["listing_id"]) == listing_id
    ]


def _latest_revision(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    return max(rows, key=lambda row: int(row["version"]))


def _locate_revision(
    rows: list[dict[str, Any]], revision_id: str | None, revision_version: int | None
) -> dict[str, Any] | None:
    if revision_id is not None:
        for row in rows:
            if str(row["revision_id"]) == str(revision_id):
                return row
        return None
    if revision_version is not None:
        for row in rows:
            if int(row["version"]) == int(revision_version):
                return row
        return None
    return _latest_revision(rows)


# --- 当前上下文 ---------------------------------------------------------


def _price_rows(listing_source: Any, scope_id: str, listing_id: str) -> list[Any]:
    reader = getattr(listing_source, "get_variant_prices", None)
    if not callable(reader):
        return []
    return list(reader(scope_id, listing_id) or ())


def _price_state(variants: list[dict[str, Any]], rows: list[Any]) -> dict[str, Any]:
    """逐个变体的美元售价状态：金额、币种与人工确认决定分列。"""
    summary = listing_prices.summarize(variants, rows)
    by_sku = {str(getattr(row, "sku_id", "") or ""): row for row in rows}
    problems: list[dict[str, Any]] = []
    for entry in summary["variants"]:
        sku_id = str(entry["sku_id"])
        row = by_sku.get(sku_id)
        price = entry["price"]
        if price is None:
            problems.append({"sku_id": sku_id, "reason": "PRICE_MISSING"})
            continue
        invalid = listing_prices.classify_amount(price)
        if invalid:
            problems.append({"sku_id": sku_id, "reason": invalid})
            continue
        currency = str(getattr(row, "currency", "") or "") if row is not None else ""
        if currency.upper() != listing_prices.PRICE_CURRENCY:
            problems.append({"sku_id": sku_id, "reason": listing_prices.REASON_CURRENCY})
            continue
        if not entry["price_confirmed"]:
            problems.append({"sku_id": sku_id, "reason": "PRICE_NOT_CONFIRMED"})
    return {"summary": summary, "problems": problems}


def _context(
    listing_source: Any,
    review_store: Any,
    scope_id: str,
    product_id: str,
    listing_view: dict[str, Any],
) -> dict[str, Any]:
    """当前上下文：事实修订、刊登修订、规则集、完整变体集合与确认售价集合。"""
    fact_revision, allowed, facts_by_id = listing_revisions._current_facts(
        review_store, scope_id, product_id
    )
    listing_id = str(listing_view["listing_id"])
    variants = list(listing_view["variants"])
    price_state = _price_state(variants, _price_rows(listing_source, scope_id, listing_id))
    price_entries = [
        {
            "sku_id": str(entry["sku_id"]),
            "price": entry["price"],
            "confirmed": bool(entry["price_confirmed"]),
        }
        for entry in price_state["summary"]["variants"]
    ]
    return {
        "fact_revision": int(fact_revision),
        "listing_revision": int(listing_view["revision"]),
        "rule_set_version": RULE_SET_VERSION,
        "rule_set_digest": rule_set_digest(),
        "variant_set_digest": _digest_of(variants),
        "price_digest": _digest_of(price_entries),
        "variants": variants,
        "variant_sku_ids": [str(item["sku_id"]) for item in variants],
        "price_state": price_state,
        "allowed": allowed,
        "facts_by_id": facts_by_id,
    }


def _context_digest(context: dict[str, Any], content_digest: str) -> str:
    return _digest_of(
        {
            "fact_revision": context["fact_revision"],
            "listing_revision": context["listing_revision"],
            "rule_set_version": context["rule_set_version"],
            "rule_set_digest": context["rule_set_digest"],
            "variant_set_digest": context["variant_set_digest"],
            "price_digest": context["price_digest"],
            "content_digest": content_digest,
        }
    )


# --- 程序核对 -----------------------------------------------------------


def _numeric_tokens(text_value: str, sku_ids: list[str]) -> list[tuple[str, str]]:
    """文案里的数值与紧随单位；先剔除规格标识，避免把 SKU 编码当成数值。"""
    cleaned = str(text_value or "")
    for sku_id in sku_ids:
        if sku_id:
            cleaned = cleaned.replace(sku_id, " ")
    found: list[tuple[str, str]] = []
    for match in _NUMERIC_RE.finditer(cleaned):
        value = match.group(1)
        unit = (match.group(2) or "").strip()
        token = (value, unit)
        if token not in found:
            found.append(token)
    return found


def _numeric_traceable(value: str, unit: str, cited: list[dict[str, Any]]) -> bool:
    for row in cited:
        value_text = str(row.get("value") or "")
        unit_text = str(row.get("unit") or "")
        if value not in value_text:
            continue
        if not unit or unit == unit_text or unit in value_text:
            return True
    return False


def _sku_only_tokens(allowed: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """具体规格取值的文本指纹；整款句子里出现即视为把规格值说成整款。"""
    tokens: list[tuple[str, str]] = []
    for row in allowed:
        if row["scope"] not in (nc.SCOPE_SKU, nc.SCOPE_SKU_SUBSET):
            continue
        unit = _text(row.get("unit"), 20)
        value = _text(row.get("value"), MAX_VALUE_LENGTH)
        if not value:
            continue
        for form in (f"{value} {unit}".strip(), f"{value}{unit}".strip()):
            normalized = " ".join(form.lower().split())
            if normalized:
                tokens.append((str(row["fact_id"]), normalized))
    return tokens


def _unsupported_claim_tokens(text_value: str) -> list[tuple[str, str]]:
    lowered = " ".join(str(text_value or "").lower().split())
    hits: list[tuple[str, str]] = []
    for group, tokens in UNSUPPORTED_CLAIM_GROUPS:
        for token in tokens:
            if token in lowered:
                hits.append((group, token))
                break
    return hits


def _non_objective_tokens(text_value: str) -> list[str]:
    return sorted({match.group(0).lower() for match in _NON_OBJECTIVE_RE.finditer(str(text_value or ""))})


def _classify_statement(
    *,
    name: str,
    position: int,
    statement: dict[str, Any],
    facts_by_id: dict[str, dict[str, Any]],
    sku_tokens: list[tuple[str, str]],
) -> dict[str, Any]:
    """把一条句子归入有依据、矛盾、无依据、范围错误或非客观声明。"""
    text_value = _text(statement.get("text"), MAX_STATEMENT_LENGTH)
    fact_ids = [str(item) for item in (statement.get("fact_ids") or [])]
    kind = str(statement.get("applies_to_kind") or "")
    applies = _sku_ids(statement.get("applies_to_sku_ids"))
    finding_id = f"{name}:{position}"

    cited = [facts_by_id[item] for item in fact_ids if item in facts_by_id]
    missing = [item for item in fact_ids if item not in facts_by_id]

    if not fact_ids:
        return _finding(
            finding_id=finding_id,
            field=name,
            position=position,
            text=text_value,
            fact_ids=fact_ids,
            classification=CLASS_UNSUPPORTED,
            rule=RULE_CLAIM_SUPPORT,
            level=LEVEL_BLOCKING,
            kind="citation",
            reason="这条声明没有引用任何已确认事实，无法证明其成立。",
        )

    if missing:
        return _finding(
            finding_id=finding_id,
            field=name,
            position=position,
            text=text_value,
            fact_ids=fact_ids,
            classification=CLASS_UNSUPPORTED,
            rule=RULE_FACT_SCOPE,
            level=LEVEL_BLOCKING,
            kind="citation",
            reason="引用的事实不在当前修订的有效事实里：依据已失效或从未确认。",
            tokens=missing,
        )

    unsupported = _unsupported_claim_tokens(text_value)
    if unsupported:
        group, token = unsupported[0]
        return _finding(
            finding_id=finding_id,
            field=name,
            position=position,
            text=text_value,
            fact_ids=fact_ids,
            classification=CLASS_UNSUPPORTED,
            rule=RULE_CLAIM_SUPPORT,
            level=LEVEL_BLOCKING,
            kind="claim",
            reason=(
                f"出现没有任何已确认事实可以支撑的{UNSUPPORTED_CLAIM_LABELS.get(group, group)}："
                "本项目没有确认过这类承诺。"
            ),
            tokens=[token],
        )

    # 范围错误：整款句子引用了只属于具体规格的事实，或整款句子里出现了规格取值。
    if kind == "product":
        overreach = [row for row in cited if str(row["scope"]) != nc.SCOPE_PRODUCT]
        if overreach:
            rule = (
                RULE_CLAIM_SUPPORT
                if any(
                    str(row["attribute"]) in listing_generation.ALLOWED_CLAIM_ATTRIBUTES
                    or str(row.get("field_code") or "") == "capacity"
                    for row in overreach
                )
                else RULE_FACT_SCOPE
            )
            return _finding(
                finding_id=finding_id,
                field=name,
                position=position,
                text=text_value,
                fact_ids=[str(row["fact_id"]) for row in overreach],
                classification=CLASS_SCOPE_ERROR,
                rule=rule,
                level=LEVEL_BLOCKING,
                kind="scope",
                reason="整款句子引用了只属于具体规格的事实：把规格取值说成了整款。",
                tokens=[str(row["scope"]) for row in overreach],
            )
        normalized = " ".join(text_value.lower().split())
        compact = normalized.replace(" ", "")
        cited_ids = {str(row["fact_id"]) for row in cited}
        for fact_id, token in sku_tokens:
            if fact_id in cited_ids:
                continue
            if token in normalized or token.replace(" ", "") in compact:
                return _finding(
                    finding_id=finding_id,
                    field=name,
                    position=position,
                    text=text_value,
                    fact_ids=[fact_id],
                    classification=CLASS_SCOPE_ERROR,
                    rule=RULE_CLAIM_SUPPORT,
                    level=LEVEL_BLOCKING,
                    kind="scope",
                    reason="整款句子里出现了只属于具体规格的取值：适用范围错误。",
                    tokens=[token],
                )
    if kind == "sku":
        for row in cited:
            covered = set(_sku_ids(row.get("applicable_sku_ids")))
            if not set(applies) <= covered:
                return _finding(
                    finding_id=finding_id,
                    field=name,
                    position=position,
                    text=text_value,
                    fact_ids=[str(row["fact_id"])],
                    classification=CLASS_SCOPE_ERROR,
                    rule=RULE_FACT_SCOPE,
                    level=LEVEL_BLOCKING,
                    kind="scope",
                    reason="规格句子引用的事实不覆盖该规格：适用范围错误。",
                    tokens=list(applies),
                )

    # 矛盾：声明强度超过已确认声明支持的那一档。
    strongest = listing_generation._max_strength(text_value)
    claim_rows = [
        row
        for row in cited
        if str(row["attribute"]) in listing_generation.ALLOWED_CLAIM_ATTRIBUTES
    ]
    if strongest >= 1:
        if not claim_rows:
            return _finding(
                finding_id=finding_id,
                field=name,
                position=position,
                text=text_value,
                fact_ids=fact_ids,
                classification=CLASS_UNSUPPORTED,
                rule=RULE_CLAIM_SUPPORT,
                level=LEVEL_BLOCKING,
                kind="claim",
                reason="性能声明没有引用任何已确认的声明型事实：承诺无依据。",
            )
        strengths = [
            listing_generation._strength_of(str(row["attribute"]), str(row["value"]))
            for row in claim_rows
        ]
        if any(item is None for item in strengths):
            return _finding(
                finding_id=finding_id,
                field=name,
                position=position,
                text=text_value,
                fact_ids=[str(row["fact_id"]) for row in claim_rows],
                classification=CLASS_UNSUPPORTED,
                rule=RULE_CLAIM_SUPPORT,
                level=LEVEL_BLOCKING,
                kind="claim",
                reason="已确认声明的强度未知，不得据此写文案。",
            )
        allowed_strength = max(int(item) for item in strengths if item is not None)
        if strongest > allowed_strength:
            return _finding(
                finding_id=finding_id,
                field=name,
                position=position,
                text=text_value,
                fact_ids=[str(row["fact_id"]) for row in claim_rows],
                classification=CLASS_CONTRADICTED,
                rule=RULE_CLAIM_SUPPORT,
                level=LEVEL_BLOCKING,
                kind="claim",
                reason=(
                    "文案强度超过已确认声明支持的那一档："
                    f"已确认 {', '.join(sorted({str(row['value']) for row in claim_rows}))}，"
                    "不足以支撑文案里的说法。"
                ),
                tokens=[str(strongest), str(allowed_strength)],
            )

    # 数值：与引用事实同单位但取值不同即矛盾；完全无法追溯即无依据。
    for value, unit in _numeric_tokens(text_value, applies):
        if _numeric_traceable(value, unit, cited):
            continue
        if unit:
            same_unit = [row for row in cited if str(row.get("unit") or "") == unit]
            if same_unit:
                return _finding(
                    finding_id=finding_id,
                    field=name,
                    position=position,
                    text=text_value,
                    fact_ids=[str(row["fact_id"]) for row in same_unit],
                    classification=CLASS_CONTRADICTED,
                    rule=RULE_FACT_SCOPE,
                    level=LEVEL_BLOCKING,
                    kind="numeric",
                    reason=(
                        f"文案里的 {value} {unit} 与引用事实的取值 "
                        f"{', '.join(sorted({str(row['value']) for row in same_unit}))} {unit} 不一致。"
                    ),
                    tokens=[f"{value} {unit}".strip()],
                )
        return _finding(
            finding_id=finding_id,
            field=name,
            position=position,
            text=text_value,
            fact_ids=fact_ids,
            classification=CLASS_UNSUPPORTED,
            rule=RULE_FACT_SCOPE,
            level=LEVEL_BLOCKING,
            kind="numeric",
            reason=f"文案里的数值 {value}{(' ' + unit) if unit else ''} 无法追溯到任何引用事实。",
            tokens=[f"{value} {unit}".strip()],
        )

    subjective = _non_objective_tokens(text_value)
    if subjective:
        return _finding(
            finding_id=finding_id,
            field=name,
            position=position,
            text=text_value,
            fact_ids=fact_ids,
            classification=CLASS_NON_OBJECTIVE,
            rule=RULE_COPY_STYLE,
            level=LEVEL_ADVISORY,
            kind="style",
            reason="非事实性的主观表达：只给建议，采纳与否不影响放行。",
            tokens=subjective,
        )

    return _finding(
        finding_id=finding_id,
        field=name,
        position=position,
        text=text_value,
        fact_ids=fact_ids,
        classification=CLASS_SUPPORTED,
        rule=RULE_FACT_SCOPE,
        level=LEVEL_ADVISORY,
        kind="supported",
        reason="声明引用的已确认事实齐全，强度、范围与数值都在依据之内。",
    )


def _warning_findings(
    facts: list[dict[str, Any]], allowed: list[dict[str, Any]], cited_ids: set[str]
) -> list[dict[str, Any]]:
    """未被采用的未知信息：按 FACT_SCOPE 的警告分支处理，必须记录理由。"""
    allowed_ids = {str(row["fact_id"]) for row in allowed}
    findings: list[dict[str, Any]] = []
    for row in sorted(facts, key=lambda item: str(item["fact_id"])):
        fact_id = str(row["fact_id"])
        if fact_id in allowed_ids or fact_id in cited_ids:
            continue
        reason = listing_generation._fact_exclusion(row)
        if reason is None:
            continue
        findings.append(
            _finding(
                finding_id=f"fact:{fact_id}",
                field="facts",
                position=0,
                text=f"{row.get('attribute')}={row.get('value')}",
                fact_ids=[fact_id],
                classification=CLASS_UNSUPPORTED,
                rule=RULE_FACT_SCOPE,
                level=LEVEL_WARNING,
                kind="fact",
                reason=(
                    f"该事实未进入生成输入（{reason}），文案也没有采用它："
                    "非采用的未知信息按警告处理，继续放行需要记录理由。"
                ),
                tokens=[reason],
            )
        )
    return findings


def _check(
    name: str,
    *,
    passed: bool,
    rule: str,
    items: list[dict[str, Any]],
    detail: str,
) -> dict[str, Any]:
    return {
        "check": name,
        "label": CHECK_LABELS.get(name, name),
        "required": True,
        "passed": bool(passed),
        "rule": rule,
        "rule_source": _rule_view(rule)["source"],
        "rule_version": _rule_view(rule)["version"],
        "detail": detail,
        "items": items,
    }


def _verify_revision(
    revision: dict[str, Any],
    *,
    current_version: int | None,
    context: dict[str, Any],
    facts: list[dict[str, Any]],
) -> dict[str, Any]:
    """对被审修订整束重跑校验：结构、引用、范围、声明强度、数值、变体、售价与版本。"""
    fields = list(revision.get("fields") or [])
    allowed = list(context["allowed"])
    facts_by_id = dict(context["facts_by_id"])
    variants = list(context["variants"])
    variant_sku_ids = list(context["variant_sku_ids"])

    violations = listing_revisions._verify(fields, facts_by_id, allowed)
    sku_tokens = _sku_only_tokens(allowed)

    findings: list[dict[str, Any]] = []
    cited_ids: set[str] = set()
    covered_sku_ids: set[str] = set()
    unknown_sku_ids: list[str] = []
    for block in fields:
        if not isinstance(block, dict):
            continue
        name = str(block.get("field"))
        for position, statement in enumerate(listing_revisions._statements(block)):
            for fact_id in statement.get("fact_ids") or []:
                cited_ids.add(str(fact_id))
            for sku_id in _sku_ids(statement.get("applies_to_sku_ids")):
                covered_sku_ids.add(sku_id)
                if sku_id not in variant_sku_ids and sku_id not in unknown_sku_ids:
                    unknown_sku_ids.append(sku_id)
            findings.append(
                _classify_statement(
                    name=name,
                    position=position,
                    statement=statement,
                    facts_by_id=facts_by_id,
                    sku_tokens=sku_tokens,
                )
            )
    findings.extend(_warning_findings(facts, allowed, cited_ids))

    # 数值：程序核对逐条数值是否可追溯。
    numeric_items = [
        {
            "field": item["field"],
            "position": item["position"],
            "classification": item["classification"],
            "tokens": item["tokens"],
            "reason": item["reason"],
        }
        for item in findings
        if item["kind"] == "numeric"
    ]
    numeric_passed = not numeric_items

    # 范围：整款句子与规格句子的适用范围。
    scope_items = [
        {
            "field": item["field"],
            "position": item["position"],
            "classification": item["classification"],
            "reason": item["reason"],
            "fact_ids": item["fact_ids"],
        }
        for item in findings
        if item["kind"] == "scope"
    ]
    scope_violations = [
        item
        for item in violations
        if str(item.get("code"))
        in (
            listing_generation.SCOPE_OVERREACH_CODE,
            listing_generation.CLAIM_OVERREACH_CODE,
            listing_generation.UNCITED_CLAIM_CODE,
        )
    ]
    scope_passed = not scope_items and not scope_violations

    # 完整变体：核验必须覆盖在册的每一个变体，且不得引用已不在册的变体。
    snapshot = dict(revision.get("listing_snapshot") or {})
    snapshot_variants = list(snapshot.get("variants") or [])
    variant_items: list[dict[str, Any]] = []
    if _digest_of(snapshot_variants) != _digest_of(variants):
        variant_items.append(
            {
                "kind": "VARIANT_SET_CHANGED",
                "reason": "被审修订留档的变体集合与当前在册变体集合不一致。",
            }
        )
    missing_variants = [sku_id for sku_id in variant_sku_ids if sku_id not in covered_sku_ids]
    if missing_variants:
        variant_items.append(
            {
                "kind": "VARIANT_NOT_COVERED",
                "sku_ids": sorted(missing_variants),
                "reason": "有在册变体没有被任何一条规格句子覆盖。",
            }
        )
    if unknown_sku_ids:
        variant_items.append(
            {
                "kind": "VARIANT_NOT_REGISTERED",
                "sku_ids": sorted(unknown_sku_ids),
                "reason": "文案引用了已不在册的变体。",
            }
        )
    coverage = listing_generation._required_coverage(allowed, variant_sku_ids)
    for item in coverage["missing"]:
        variant_items.append(
            {
                "kind": "REQUIRED_FACT_MISSING",
                "field_code": item["field_code"],
                "missing_sku_ids": item["missing_sku_ids"],
                "reason": "必填属性没有覆盖全部在册变体。",
            }
        )
    variants_passed = not variant_items

    # 售价：每个变体都要有人工确认的有效美元金额。
    price_state = context["price_state"]
    price_items = list(price_state["problems"])
    price_passed = not price_items

    # 版本：被审修订必须对应当前刊登与当前事实修订。
    version_items: list[dict[str, Any]] = []
    if current_version is None or int(revision["version"]) != int(current_version):
        version_items.append(
            {
                "kind": "REVISION_NOT_CURRENT",
                "reviewed_version": int(revision["version"]),
                "current_version": None if current_version is None else int(current_version),
                "reason": "被审修订不是当前最新修订：批准须对应当前刊登。",
            }
        )
    if int(revision["fact_revision"]) != int(context["fact_revision"]):
        version_items.append(
            {
                "kind": "FACTS_CHANGED",
                "reviewed_fact_revision": int(revision["fact_revision"]),
                "current_fact_revision": int(context["fact_revision"]),
                "reason": "事实修订已变化：被审修订的依据不是当前事实。",
            }
        )
    if int(revision["listing_revision"]) != int(context["listing_revision"]):
        version_items.append(
            {
                "kind": "LISTING_CHANGED",
                "reviewed_listing_revision": int(revision["listing_revision"]),
                "current_listing_revision": int(context["listing_revision"]),
                "reason": "刊登修订已变化：被审修订不是当前刊登。",
            }
        )
    version_passed = not version_items

    # 结构与引用：生成层整束校验里除范围类以外的其余结论。
    copy_items = [
        item
        for item in violations
        if str(item.get("code"))
        not in (
            listing_generation.SCOPE_OVERREACH_CODE,
            listing_generation.CLAIM_OVERREACH_CODE,
            listing_generation.UNCITED_CLAIM_CODE,
        )
    ]
    copy_passed = not copy_items

    checks = [
        _check(
            CHECK_NUMERIC,
            passed=numeric_passed,
            rule=RULE_FACT_SCOPE,
            items=numeric_items,
            detail="文案里的每个数值都必须能追溯到引用事实的取值与单位。",
        ),
        _check(
            CHECK_SCOPE,
            passed=scope_passed,
            rule=RULE_CLAIM_SUPPORT,
            items=scope_items + scope_violations,
            detail="整款句子不得带规格取值；规格句子必须被引用事实覆盖。",
        ),
        _check(
            CHECK_VARIANTS,
            passed=variants_passed,
            rule=RULE_FACT_SCOPE,
            items=variant_items,
            detail="核验必须覆盖在册的完整变体集合，且不得引用已不在册的变体。",
        ),
        _check(
            CHECK_PRICE,
            passed=price_passed,
            rule=RULE_PRICE_REQUIRED,
            items=price_items,
            detail="每个在册变体都要有人工确认的有效美元金额。",
        ),
        _check(
            CHECK_VERSION,
            passed=version_passed,
            rule=RULE_REVIEW_CURRENT,
            items=version_items,
            detail="被审修订必须对应当前刊登与当前事实修订。",
        ),
        _check(
            CHECK_COPY,
            passed=copy_passed,
            rule=RULE_CLAIM_SUPPORT,
            items=copy_items,
            detail="整束重跑生成层的越界与结构校验；不信任落库结论。",
        ),
    ]

    blocking = [item for item in findings if item["level"] == LEVEL_BLOCKING]
    warnings = [item for item in findings if item["level"] == LEVEL_WARNING]
    advisories = [
        item
        for item in findings
        if item["level"] == LEVEL_ADVISORY and item["classification"] == CLASS_NON_OBJECTIVE
    ]
    required_checks_passed = all(item["passed"] for item in checks)
    score = max(
        0,
        100 - 40 * len(blocking) - 10 * len(warnings) - 2 * len(advisories),
    )
    return {
        "checks": checks,
        "findings": findings,
        "violations": violations,
        "blocking": blocking,
        "warnings": warnings,
        "advisories": advisories,
        "blocking_count": len(blocking),
        "warning_count": len(warnings),
        "advisory_count": len(advisories),
        "required_checks": list(REQUIRED_CHECKS),
        "required_checks_passed": required_checks_passed,
        "failed_checks": [item["check"] for item in checks if not item["passed"]],
        "score": score,
        "score_effect": "advisory_only",
        "score_cannot_clear_blocking": True,
        "coverage": coverage,
        "price_summary": price_state["summary"],
    }


def _verification(
    *,
    scope_id: str,
    product_id: str,
    revision: dict[str, Any],
    current_version: int | None,
    context: dict[str, Any],
    facts: list[dict[str, Any]],
) -> dict[str, Any]:
    analysis = _verify_revision(
        revision, current_version=current_version, context=context, facts=facts
    )
    content_digest = str(revision["content_digest"])
    return {
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": str(revision["listing_id"]),
        "revision": listing_revisions._revision_view(revision),
        "current_version": None if current_version is None else int(current_version),
        "context": {
            "fact_revision": context["fact_revision"],
            "listing_revision": context["listing_revision"],
            "rule_set_version": context["rule_set_version"],
            "rule_set_digest": context["rule_set_digest"],
            "variant_set_digest": context["variant_set_digest"],
            "price_digest": context["price_digest"],
            "content_digest": content_digest,
            "context_digest": _context_digest(context, content_digest),
            "variant_sku_ids": list(context["variant_sku_ids"]),
        },
        **analysis,
        "classifications": list(VALID_CLASSIFICATIONS),
        "classification_labels": dict(CLASSIFICATION_LABELS),
    }


# --- 批准时效：REVIEW_CURRENT -------------------------------------------


def _approval_currency(
    record: dict[str, Any], current_revision: dict[str, Any] | None, context: dict[str, Any]
) -> dict[str, Any]:
    """既有批准是否仍然对应当前上下文；任一维度漂移即被 REVIEW_CURRENT 阻断。"""
    drift: list[dict[str, Any]] = []
    if current_revision is None:
        drift.append({"dimension": "listing", "reason": "当前没有可审的修订"})
    else:
        if str(record["revision_id"]) != str(current_revision["revision_id"]):
            drift.append(
                {
                    "dimension": "listing",
                    "reason": "当前刊登版本已不是被批准的那一版",
                    "approved": str(record["revision_id"]),
                    "current": str(current_revision["revision_id"]),
                }
            )
        if str(record["content_digest"]) != str(current_revision["content_digest"]):
            drift.append(
                {"dimension": "content", "reason": "文案内容摘要已变化"}
            )
    if int(record["fact_revision"]) != int(context["fact_revision"]):
        drift.append(
            {
                "dimension": "facts",
                "reason": "事实修订已变化",
                "approved": int(record["fact_revision"]),
                "current": int(context["fact_revision"]),
            }
        )
    if int(record["listing_revision"]) != int(context["listing_revision"]):
        drift.append(
            {
                "dimension": "listing_revision",
                "reason": "刊登修订已变化",
                "approved": int(record["listing_revision"]),
                "current": int(context["listing_revision"]),
            }
        )
    if str(record["rule_set_digest"]) != str(context["rule_set_digest"]):
        drift.append(
            {
                "dimension": "rules",
                "reason": "规则集版本或内容已变化",
                "approved": str(record["rule_set_version"]),
                "current": str(context["rule_set_version"]),
            }
        )
    if str(record["variant_set_digest"]) != str(context["variant_set_digest"]):
        drift.append({"dimension": "variants", "reason": "在册变体集合已变化"})
    if str(record["price_digest"]) != str(context["price_digest"]):
        drift.append({"dimension": "prices", "reason": "确认售价集合已变化"})
    return {
        "rule": RULE_REVIEW_CURRENT,
        "rule_source": _rule_view(RULE_REVIEW_CURRENT)["source"],
        "rule_version": _rule_view(RULE_REVIEW_CURRENT)["version"],
        "current": not drift,
        "drift": drift,
        "drift_dimensions": sorted({str(item["dimension"]) for item in drift}),
    }


def _state_of(
    records: list[dict[str, Any]],
    revision: dict[str, Any],
    current_revision: dict[str, Any] | None,
    context: dict[str, Any],
) -> tuple[str, dict[str, Any] | None]:
    """列表状态：合格 / 待更新 / 待审。

    - 合格：这一版有批准，且批准绑定的上下文仍然是当前上下文；
    - 待更新：这一版有批准，但事实、刊登、规则、变体或价格任一维度已变；
    - 待审：这一版还没有任何生效的批准。
    """
    approvals = [
        row
        for row in records
        if bool(row["approved"]) and str(row["revision_id"]) == str(revision["revision_id"])
    ]
    if approvals:
        latest = approvals[-1]
        currency = _approval_currency(latest, current_revision, context)
        state = STATE_ELIGIBLE if currency["current"] else STATE_NEEDS_UPDATE
        return state, {"record": latest, "currency": currency}
    reviewed = [row for row in records if str(row["revision_id"]) == str(revision["revision_id"])]
    return STATE_PENDING_REVIEW, {
        "record": reviewed[-1] if reviewed else None,
        "currency": None,
    }


# --- 只读阶段：核验与列表 -----------------------------------------------


def read_review_state(
    *,
    scope_id: str,
    product_id: str,
    revision_id: str | None = None,
    revision_version: int | None = None,
    listing_id: str | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
    store: ClaimReviewStore | None = None,
    revision_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> dict[str, Any]:
    """读取指定修订的核验结论、全部审批记录与列表状态；只读，不推进任何状态。"""
    active_store = _resolve_store(store)
    active_revisions = _resolve_revision_store(revision_store)
    active_review = _resolve_review_store(review_store)
    active_listings = _resolve_listing_source(listing_source)

    _record, view, failure = _listing_or_error(
        active_listings, scope_id, product_id, listing_id
    )
    if failure is not None or view is None:
        body = failure.body if failure is not None else {}
        body.setdefault("code", LISTING_NOT_FOUND_CODE)
        body["rules"] = rule_catalogue()
        return body

    rows = _revisions_of(active_revisions, scope_id, product_id, str(view["listing_id"]))
    current = _latest_revision(rows)
    target = _locate_revision(rows, revision_id, revision_version)

    context = _context(active_listings, active_review, scope_id, product_id, view)
    facts = active_review.list_facts(scope_id, product_id)
    records = active_store.list_records(scope_id, product_id, str(view["listing_id"]))

    verification = None
    if target is not None:
        verification = _verification(
            scope_id=scope_id,
            product_id=product_id,
            revision=target,
            current_version=None if current is None else int(current["version"]),
            context=context,
            facts=facts,
        )

    items: list[dict[str, Any]] = []
    for row in rows:
        state, detail = _state_of(records, row, current, context)
        item = {
            "revision_id": str(row["revision_id"]),
            "version": int(row["version"]),
            "listing_id": str(row["listing_id"]),
            "state": state,
            "state_label": STATE_LABELS.get(state, state),
            "approved": bool(row["approved"]),
            "listing_approved": bool(row["listing_approved"]),
            "approved_for_export": bool(row["approved_for_export"]),
            "last_review": None if detail is None or detail["record"] is None else _record_view(
                detail["record"]
            ),
            "approval_currency": None if detail is None else detail["currency"],
        }
        items.append(item)

    bounded = max(1, min(int(limit), MAX_HISTORY_LIMIT))
    return {
        "review_version": REVIEW_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": REPLAY_DISPLAY_NAME,
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": str(view["listing_id"]),
        "rule_set_version": RULE_SET_VERSION,
        "rule_set_digest": context["rule_set_digest"],
        "rules": rule_catalogue(),
        "review": verification,
        "records": [_record_view(row) for row in records[-bounded:]],
        "records_truncated": len(records) > bounded,
        "records_append_only": True,
        "queue": {
            "items": items,
            "needs_update": [item for item in items if item["state"] == STATE_NEEDS_UPDATE],
            "pending_review": [item for item in items if item["state"] == STATE_PENDING_REVIEW],
            "eligible": [item for item in items if item["state"] == STATE_ELIGIBLE],
            "state_labels": dict(STATE_LABELS),
        },
        "guarantees": _guarantees(False),
    }


# --- 写阶段：提交、退回与批准 -------------------------------------------


def _request_fingerprint(
    *,
    scope_id: str,
    product_id: str,
    decision: str,
    revision_id: str,
    reason: str | None,
    warning_reasons: dict[str, str],
) -> str:
    return _digest_of(
        {
            "scope_id": scope_id,
            "product_id": product_id,
            "decision": decision,
            "revision_id": revision_id,
            "reason": reason,
            "warning_reasons": warning_reasons,
        }
    )


def _normalize_warning_reasons(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    normalized: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key).strip()
        text_value = _text(value, MAX_WARNING_REASON_LENGTH + 1)
        if not name or not text_value:
            continue
        if len(text_value) > MAX_WARNING_REASON_LENGTH:
            return None
        normalized[name] = text_value
    return normalized


def record_decision(
    *,
    scope_id: str,
    product_id: str,
    decision: str,
    idempotency_key: str,
    actor: str,
    expected_version: int | None = None,
    revision_id: str | None = None,
    revision_version: int | None = None,
    listing_id: str | None = None,
    reason: str | None = None,
    warning_reasons: Any = None,
    score: int | None = None,
    store: ClaimReviewStore | None = None,
    revision_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> ReviewOutcome:
    """对指定修订提交、退回或批准。

    **阻断在服务层拒绝**：存在阻断项、必检未通过、警告缺理由或上下文不是当前时，
    批准请求零写入返回 409/422，不依赖前端禁用按钮。评分只影响建议。
    """
    active_store = _resolve_store(store)
    active_revisions = _resolve_revision_store(revision_store)
    active_review = _resolve_review_store(review_store)
    active_listings = _resolve_listing_source(listing_source)

    key = str(idempotency_key or "").strip()
    if not key:
        return _error(IDEMPOTENCY_KEY_REQUIRED_CODE, "必须给出幂等键", 400)

    name = str(decision or "").strip()
    if name not in VALID_DECISIONS:
        return _error(
            DECISION_INVALID_CODE,
            "决定只能是提交、退回或批准",
            422,
            decision=name,
            valid_decisions=list(VALID_DECISIONS),
        )

    normalized_reasons = _normalize_warning_reasons(warning_reasons)
    if normalized_reasons is None:
        return _error(
            WARNING_REASON_REQUIRED_CODE,
            "警告理由格式不正确或超出长度上限",
            422,
        )

    reason_text = None if reason is None else _text(reason, MAX_REASON_LENGTH + 1)
    if reason_text is not None and len(reason_text) > MAX_REASON_LENGTH:
        return _error(REASON_REQUIRED_CODE, "理由超出长度上限", 422)
    if reason_text is not None and not reason_text.strip():
        reason_text = None

    _record, view, failure = _listing_or_error(
        active_listings, scope_id, product_id, listing_id
    )
    if failure is not None or view is None:
        return failure if failure is not None else _error(LISTING_NOT_FOUND_CODE, "刊登不存在", 404)

    rows = _revisions_of(active_revisions, scope_id, product_id, str(view["listing_id"]))
    current = _latest_revision(rows)
    if current is None:
        return _error(
            REVISION_NOT_FOUND_CODE,
            "该刊登还没有可审的修订版本",
            404,
        )
    if expected_version is None:
        return _error(
            EXPECTED_VERSION_REQUIRED_CODE,
            "必须给出期望版本，避免过期页面写入",
            422,
            current_version=int(current["version"]),
        )
    if int(expected_version) != int(current["version"]):
        return _error(
            REVISION_VERSION_CONFLICT_CODE,
            "手稿已被别处更新：本次审批未写入。",
            409,
            expected_version=int(expected_version),
            current_version=int(current["version"]),
            writes=0,
        )

    target = _locate_revision(rows, revision_id, revision_version)
    if target is None:
        return _error(
            REVISION_NOT_FOUND_CODE,
            "指定的修订版本不存在",
            404,
            available_versions=sorted(int(row["version"]) for row in rows),
        )

    fingerprint = _request_fingerprint(
        scope_id=scope_id,
        product_id=product_id,
        decision=name,
        revision_id=str(target["revision_id"]),
        reason=reason_text,
        warning_reasons=normalized_reasons,
    )

    # 同一批准重放只生效一次：同键同体直接返回原记录，不再写第二行。
    existing = active_store.find_by_key(scope_id, key)
    if existing is not None:
        if str(existing["request_fingerprint"]) != fingerprint:
            return _error(
                REVIEW_KEY_REUSED_CODE,
                "相同幂等键的请求与首次请求不一致",
                409,
                review_id=str(existing["review_id"]),
            )
        return ReviewOutcome(
            200,
            {
                "review_version": REVIEW_VERSION,
                "capability": CAPABILITY,
                "mode": MODE,
                "scope_id": scope_id,
                "product_id": product_id,
                "listing_id": str(view["listing_id"]),
                "record": _record_view(existing),
                "replayed": True,
                "writes": 0,
                "guarantees": _guarantees(bool(existing["approved"])),
            },
            True,
        )

    context = _context(active_listings, active_review, scope_id, product_id, view)
    facts = active_review.list_facts(scope_id, product_id)
    verification = _verification(
        scope_id=scope_id,
        product_id=product_id,
        revision=target,
        current_version=int(current["version"]),
        context=context,
        facts=facts,
    )

    if name == DECISION_RETURN and reason_text is None:
        return _error(
            REASON_REQUIRED_CODE,
            "退回必须记录原因",
            422,
            writes=0,
            review=verification,
        )

    if name == DECISION_APPROVE:
        # 阻断项存在时拒绝：不能只靠前端禁用按钮。
        if verification["blocking_count"] > 0:
            return _error(
                BLOCKING_FINDINGS_OPEN_CODE,
                "存在阻断项：本次批准未写入，修正后重新核验。",
                409,
                writes=0,
                blocking=verification["blocking"],
                blocking_count=verification["blocking_count"],
                review=verification,
                score_ignored=True,
            )
        if not verification["required_checks_passed"]:
            return _error(
                REQUIRED_CHECK_FAILED_CODE,
                "必检未通过：本次批准未写入，评分不能放行必检失败。",
                409,
                writes=0,
                failed_checks=verification["failed_checks"],
                review=verification,
                score_ignored=True,
            )
        missing_reasons = [
            item["finding_id"]
            for item in verification["warnings"]
            if not str(normalized_reasons.get(item["finding_id"]) or "").strip()
        ]
        if missing_reasons:
            return _error(
                WARNING_REASON_REQUIRED_CODE,
                "警告必须记录理由后才能继续：本次批准未写入。",
                422,
                writes=0,
                missing_warning_reasons=sorted(missing_reasons),
                review=verification,
            )

    content_digest = str(target["content_digest"])
    context_digest = _context_digest(context, content_digest)

    if name == DECISION_APPROVE:
        # 同一批准重放只生效一次：即使换了幂等键，绑定同一上下文的批准也不再写第二行。
        for row in active_store.list_records(scope_id, product_id, str(view["listing_id"])):
            if (
                bool(row["approved"])
                and str(row["revision_id"]) == str(target["revision_id"])
                and str(row["context_digest"]) == context_digest
            ):
                return ReviewOutcome(
                    200,
                    {
                        "review_version": REVIEW_VERSION,
                        "capability": CAPABILITY,
                        "mode": MODE,
                        "scope_id": scope_id,
                        "product_id": product_id,
                        "listing_id": str(view["listing_id"]),
                        "record": _record_view(row),
                        "review": verification,
                        "replayed": True,
                        "writes": 0,
                        "guarantees": _guarantees(True),
                    },
                    True,
                )
    row = {
        "review_id": f"crv-{uuid.uuid4().hex[:16]}",
        "scope_id": scope_id,
        "product_id": product_id,
        "listing_id": str(view["listing_id"]),
        "revision_id": str(target["revision_id"]),
        "revision_version": int(target["version"]),
        "decision": name,
        # 唯一的置真点：只有人工批准这一条路径，且写端点要求 admin 会话。
        "approved": name == DECISION_APPROVE,
        "listing_approved": name == DECISION_APPROVE,
        "approved_for_export": False,
        "reason": reason_text,
        "actor": _text(actor, MAX_NOTE_LENGTH) or "admin",
        "idempotency_key": key,
        "request_fingerprint": fingerprint,
        "fact_revision": int(context["fact_revision"]),
        "listing_revision": int(context["listing_revision"]),
        "rule_set_version": str(context["rule_set_version"]),
        "rule_set_digest": str(context["rule_set_digest"]),
        "variant_set_digest": str(context["variant_set_digest"]),
        "price_digest": str(context["price_digest"]),
        "content_digest": content_digest,
        "context_digest": context_digest,
        "checks": verification["checks"],
        "findings": verification["findings"],
        "warning_reasons": normalized_reasons,
        "blocking_count": int(verification["blocking_count"]),
        "warning_count": int(verification["warning_count"]),
        "advisory_count": int(verification["advisory_count"]),
        "score": int(verification["score"]),
        "submitted_score": None if score is None else int(score),
    }

    try:
        active_store.commit({"records": [row]})
    except ReviewKeyTakenError:
        # 并发同键：另一方已写入，本次不产生第二条记录。
        stored = active_store.find_by_key(scope_id, key)
        if stored is None:  # pragma: no cover - 唯一锚点冲突后必然可读回
            return _error(REVIEW_KEY_REUSED_CODE, "相同幂等键的请求已被写入", 409)
        return ReviewOutcome(
            200,
            {
                "review_version": REVIEW_VERSION,
                "capability": CAPABILITY,
                "mode": MODE,
                "scope_id": scope_id,
                "product_id": product_id,
                "listing_id": str(view["listing_id"]),
                "record": _record_view(stored),
                "replayed": True,
                "writes": 0,
                "guarantees": _guarantees(bool(stored["approved"])),
            },
            True,
        )

    stored = active_store.find_record(scope_id, row["review_id"])
    if stored is None:  # pragma: no cover - 提交成功后必然可读回
        return _error(REVIEW_NOT_FOUND_CODE, "审批记录写入后无法读回", 503)
    return ReviewOutcome(
        201,
        {
            "review_version": REVIEW_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "scope_id": scope_id,
            "product_id": product_id,
            "listing_id": str(view["listing_id"]),
            "record": _record_view(stored),
            "review": verification,
            "replayed": False,
            "writes": 1,
            "guarantees": _guarantees(bool(stored["approved"])),
        },
        True,
    )
