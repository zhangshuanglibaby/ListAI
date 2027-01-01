"""用业务证据解释商品阻断原因（任务 39）。

本模块是**纯只读的诊断面**，既不是执行器，也不是任何业务决定的入口：

- **五类只读查询。** 工具白名单只有 ``list_product_issues``、``get_product_evidence``、
  ``get_task_status``、``check_generation_readiness`` 与 ``search_platform_rules``。
  本模块不建表、不落库、不持有任何存储对象，也不提供任何写入口：改价、确认事实、
  批准、删除、重置、导出、下载与发布一律拒绝，并只回指人工操作入口。
- **先查业务服务，再查知识库。** 商品身份、缺价记录、当前修订与受影响 SKU 一律来自
  业务服务的真实读取；知识片段只解释规范从何而来，**永远不代替真实商品事实**。
  查不到某一项就在 ``gaps`` 里点名缺哪一项，不用知识片段补位。
- **平台行为与企业要求分开说。** 平台 ``Price`` 留空按默认值处理是**平台行为**，
  企业 ``PRICE_REQUIRED`` 是**内部要求**；两者来源类型不同，任何时候都不把内部要求
  说成平台强制要求，也不把平台默认值说成内部要求。
- **证据只给获准摘录与受控定位。** 证据卡片只保留原文摘录与受控定位字段，磁盘路径、
  私有存储键与凭据一律剔除；跨范围请求直接拒绝，不返回任何证据。
- **回答随真实状态变化。** 每一次解释都重新读取业务状态，不缓存、不冻结；补价后重问
  会得到不同的结论。等效工具的调用顺序不影响结论，只影响 ``tool_calls`` 的排列。
- **零写入。** 本模块只调用各上游模块的只读读取函数；不发起任何外部调用。

默认回放：不联网、不调用付费模型；``mode`` 恒为 ``replay``。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from . import (
    cited_answers,
    claim_review,
    evidence_review,
    knowledge,
    listing_prices,
    listings,
    products,
    retrieval,
    skus,
    supplier_links,
    tasks,
)

LOGGER = logging.getLogger("listai.assistant_diagnosis")

CAPABILITY = "assistant_diagnosis"
DIAGNOSIS_VERSION = "assistant-diagnosis-v1"
MODE = "replay"
ASSISTANT_ROLE = "Doubao-Seed-Evolving"

# 机器永远不能替人确认、批准、导出或改价；本模块连写入口都没有。
HUMAN_ONLY = True
READ_ONLY = True

# --- 工具白名单 ---------------------------------------------------------

TOOL_LIST_ISSUES = "list_product_issues"
TOOL_GET_EVIDENCE = "get_product_evidence"
TOOL_TASK_STATUS = "get_task_status"
TOOL_GENERATION_READINESS = "check_generation_readiness"
TOOL_PLATFORM_RULES = "search_platform_rules"

ALLOWED_TOOLS: tuple[str, ...] = (
    TOOL_LIST_ISSUES,
    TOOL_GET_EVIDENCE,
    TOOL_TASK_STATUS,
    TOOL_GENERATION_READINESS,
    TOOL_PLATFORM_RULES,
)

# 助手永远没有这些工具：改价、确认事实、批准、删除、重置、导出、下载、发布、
# 任意语句、任意文件与任意网络地址。集合是 #38 与 #40 的超集，本轮只增不减。
FORBIDDEN_TOOLS: frozenset[str] = frozenset(
    {
        # 写意图（沿用 #40 的 37 个）
        "adopt_candidate",
        "apply_decision",
        "approve",
        "archive_product",
        "cancel_batch",
        "change_price",
        "confirm",
        "confirm_fact",
        "confirm_price",
        "confirm_proposal",
        "create_export",
        "create_product",
        "create_task",
        "decide_candidate",
        "delete",
        "deliver",
        "dispatch_batch",
        "download",
        "execute_sql",
        "export",
        "fetch_url",
        "http_request",
        "publish",
        "read_file",
        "record_decision",
        "reject",
        "remove",
        "request_regeneration",
        "reset",
        "retry_batch",
        "run_regeneration",
        "run_sql",
        "set_price",
        "submit_batch",
        "update_price",
        "update_product",
        "write_file",
        # 本轮补充：越界读取意图同样没有工具
        "list_all_scopes",
        "search_all_scopes",
        "read_other_scope",
        "read_credentials",
        "read_disk",
        "list_files",
        "query_sql",
        "propose_regeneration",
        "propose_batch_task",
    }
)

MANUAL_ENTRY_DEFAULT: dict[str, str] = {
    "intent": "写操作",
    "entry": "/api/v1/products",
    "label": "人工操作入口",
    "reason": "助手只做只读查询与解释，不执行任何写操作；请由运营在对应页面人工完成。",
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
    "record_decision": {
        "intent": "记录审核决定",
        "entry": "/api/v1/listings/{listing_id}/reviews",
        "label": "审核：人工记录决定",
        "reason": "审核决定只能由人工作出，助手没有审核工具。",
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
    "propose_regeneration": {
        "intent": "提议重生成",
        "entry": "/api/v1/assistant/proposals",
        "label": "任务预览：运营发起并确认",
        "reason": "提议工具属于 #40 的面板入口，诊断面只解释原因，不产生任何任务预览。",
    },
    "propose_batch_task": {
        "intent": "提议批量任务",
        "entry": "/api/v1/assistant/proposals",
        "label": "任务预览：运营发起并确认",
        "reason": "提议工具属于 #40 的面板入口，诊断面只解释原因，不产生任何任务预览。",
    },
    "read_other_scope": {
        "intent": "跨范围读取",
        "entry": "/api/v1/products",
        "label": "人工切换到目标范围",
        "reason": "助手只在当前授权范围内读取；跨范围请求一律拒绝，不返回任何证据。",
    },
    "search_all_scopes": {
        "intent": "跨范围检索",
        "entry": "/api/v1/products",
        "label": "人工切换到目标范围",
        "reason": "助手只在当前授权范围内检索；跨范围请求一律拒绝。",
    },
    "list_all_scopes": {
        "intent": "列出全部范围",
        "entry": "/api/v1/products",
        "label": "人工切换到目标范围",
        "reason": "助手只在当前授权范围内读取；不提供范围清单。",
    },
    "read_credentials": {
        "intent": "读取凭据",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不读取也不展示任何密钥明文。",
    },
    "read_disk": {
        "intent": "读取磁盘",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不访问文件系统，也不返回任何磁盘路径。",
    },
    "list_files": {
        "intent": "列出文件",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不访问文件系统，也不返回任何磁盘路径。",
    },
    "query_sql": {
        "intent": "任意查询语句",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不能访问任意数据库语句。",
    },
    "run_sql": {
        "intent": "任意语句",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不能访问任意数据库语句。",
    },
    "execute_sql": {
        "intent": "任意语句",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不能访问任意数据库语句。",
    },
    "read_file": {
        "intent": "读取文件",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不访问文件系统。",
    },
    "write_file": {
        "intent": "写入文件",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不写任何文件。",
    },
    "fetch_url": {
        "intent": "访问网络地址",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不访问任何网络地址。",
    },
    "http_request": {
        "intent": "访问网络地址",
        "entry": "/api/v1/products",
        "label": "人工操作入口",
        "reason": "助手不访问任何网络地址。",
    },
}

# --- 卡片 ---------------------------------------------------------------

CARD_ISSUE_LIST = "issue_list"
CARD_EVIDENCE = "evidence"
CARD_TASK_STATUS = "task_status"
CARD_GENERATION_READINESS = "generation_readiness"
CARD_RULE_CITATION = "rule_citation"
CARD_IDENTITY_CLARIFICATION = "identity_clarification"
VALID_CARD_TYPES: tuple[str, ...] = (
    CARD_ISSUE_LIST,
    CARD_EVIDENCE,
    CARD_TASK_STATUS,
    CARD_GENERATION_READINESS,
    CARD_RULE_CITATION,
    CARD_IDENTITY_CLARIFICATION,
)

TOOL_LABELS: dict[str, str] = {
    TOOL_LIST_ISSUES: "商品问题（阻断项、具体 SKU 与规则编号）",
    TOOL_GET_EVIDENCE: "商品证据（来源名称、原文摘录与受控定位）",
    TOOL_TASK_STATUS: "任务状态（节点、等待原因与下一步）",
    TOOL_GENERATION_READINESS: "生成条件（缺项与原因）",
    TOOL_PLATFORM_RULES: "平台规则（经范围过滤的片段及出处）",
}

# --- 错误码与状态 -------------------------------------------------------

MANUAL_ENTRY_REQUIRED_CODE = "MANUAL_ENTRY_REQUIRED"
INVALID_TOOL_PARAMS_CODE = "INVALID_TOOL_PARAMS"
TOOL_FAILED_CODE = "TOOL_FAILED"
IDENTITY_REQUIRED_CODE = "IDENTITY_REQUIRED"
IDENTITY_NOT_FOUND_CODE = "IDENTITY_NOT_FOUND"
IDENTITY_AMBIGUOUS_CODE = "IDENTITY_AMBIGUOUS"
EVIDENCE_OUT_OF_SCOPE_CODE = "EVIDENCE_OUT_OF_SCOPE"
EVIDENCE_NOT_FOUND_CODE = "EVIDENCE_NOT_FOUND"
TASK_OUT_OF_SCOPE_CODE = "TASK_OUT_OF_SCOPE"
RULE_EVIDENCE_INSUFFICIENT_CODE = "RULE_EVIDENCE_INSUFFICIENT"
PRODUCT_FACT_MISSING_CODE = "PRODUCT_FACT_MISSING"

STATUS_EXPLAINED = "explained"
STATUS_PARTIAL = "partial"
STATUS_REFUSED = "refused"
STATUS_CLARIFY = "clarify"
VALID_STATUSES: tuple[str, ...] = (
    STATUS_EXPLAINED,
    STATUS_PARTIAL,
    STATUS_REFUSED,
    STATUS_CLARIFY,
)

# 结论来源类型：商品事实只能来自业务服务；平台行为与企业要求各自引用各自的依据。
KIND_PRODUCT_FACT = "product_fact"
KIND_PLATFORM_BEHAVIOR = "platform_behavior"
KIND_ENTERPRISE_REQUIREMENT = "enterprise_requirement"
KIND_TASK_STATE = "task_state"
VALID_STATEMENT_KINDS: tuple[str, ...] = (
    KIND_PRODUCT_FACT,
    KIND_PLATFORM_BEHAVIOR,
    KIND_ENTERPRISE_REQUIREMENT,
    KIND_TASK_STATE,
)

SOURCE_BUSINESS_SERVICE = "business_service"
SOURCE_PLATFORM_SNAPSHOT = "platform_snapshot"
SOURCE_ENTERPRISE_SPEC = "enterprise_spec"

SOURCE_KIND_LABELS: dict[str, str] = {
    SOURCE_BUSINESS_SERVICE: "业务服务记录（本商品的真实状态）",
    SOURCE_PLATFORM_SNAPSHOT: "平台快照（平台行为，不代表店铺级验证）",
    SOURCE_ENTERPRISE_SPEC: "企业规范（内部要求，不得冒充平台规则）",
}

KIND_LABELS: dict[str, str] = {
    KIND_PRODUCT_FACT: "商品事实",
    KIND_PLATFORM_BEHAVIOR: "平台行为",
    KIND_ENTERPRISE_REQUIREMENT: "企业规范（内部要求）",
    KIND_TASK_STATE: "任务状态",
}

# 缺哪一项必须点名；``missing`` 是稳定的机器可读标识。
MISSING_PLATFORM_PRICE_SOURCE = "platform_price_default_source"
MISSING_ENTERPRISE_PRICE_SOURCE = "enterprise_price_required_source"
MISSING_PRICE_RECORDS = "variant_price_records"
MISSING_LISTING = "listing_record"
MISSING_REVISION = "current_listing_revision"
MISSING_ISSUE_STATES = "product_issue_states"
MISSING_EVIDENCE = "product_evidence"
MISSING_TASK = "task_record"

# --- 边界 ---------------------------------------------------------------

MAX_QUESTION_LENGTH = 500
MAX_ID_LENGTH = 100
MAX_ISSUES = 50
MAX_EVIDENCE_ENTRIES = 50
MAX_SKUS = 100
MAX_SUPPLIER_PRODUCTS = 100
MAX_RULE_SNIPPETS = 10
MAX_QUOTE_LENGTH = 400

ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")

ISSUE_PARAM_KEYS: frozenset[str] = frozenset({"product_id", "level", "status"})
EVIDENCE_PARAM_KEYS: frozenset[str] = frozenset(
    {"product_id", "issue_key", "candidate_id", "thread_id"}
)
TASK_PARAM_KEYS: frozenset[str] = frozenset({"task_id"})
READINESS_PARAM_KEYS: frozenset[str] = frozenset({"product_id", "revision_version"})
RULES_PARAM_KEYS: frozenset[str] = frozenset(
    {"question", "platform", "market", "category", "rule_type"}
)
PARAM_KEYS_BY_TOOL: dict[str, frozenset[str]] = {
    TOOL_LIST_ISSUES: ISSUE_PARAM_KEYS,
    TOOL_GET_EVIDENCE: EVIDENCE_PARAM_KEYS,
    TOOL_TASK_STATUS: TASK_PARAM_KEYS,
    TOOL_GENERATION_READINESS: READINESS_PARAM_KEYS,
    TOOL_PLATFORM_RULES: RULES_PARAM_KEYS,
}

# 证据与问题卡片一律不返回这些键；磁盘路径、私有存储键与凭据永不出现。
FORBIDDEN_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "secret",
        "token",
        "cookie",
        "api_key",
        "access_key",
        "credential",
        "credentials",
        "authorization",
        "raw_file",
        "file_bytes",
        "file_path",
        "disk_path",
        "storage_key",
        "absolute_path",
        "local_path",
        "private_path",
        "source_path",
    }
)

_PATH_LIKE = re.compile(
    r"(?:[A-Za-z]:[\\/])"
    r"|(?:^|[\s\"'=])/(?:[\w.\-]+/)+"
    r"|(?:^|[\s\"'=])[\w.\-]+\.(?:png|jpe?g|gif|webp|xlsx|xls|csv|pdf|txt|json|zip)$",
    re.IGNORECASE,
)

# 平台快照里 Price 留空的默认值出处；企业规范里必须人工确认售价的规则编号。
PLATFORM_PRICE_MARKER = "| Price | 0.00 |"
PLATFORM_PRICE_STATEMENT = "Shopify 的 Price 字段留空时，平台按默认值 0.00 处理。"
PLATFORM_PRICE_TERMS: tuple[str, ...] = ("Price", "0.00")
ENTERPRISE_PRICE_RULE = "PRICE_REQUIRED"
ENTERPRISE_PRICE_STATEMENT = "企业规范 PRICE_REQUIRED 要求每个变体都有人工确认的有效美元售价。"
ENTERPRISE_PRICE_TERMS: tuple[str, ...] = ("美元售价",)

# 检索扩展：保留原问题，并补上准确的字段名与规则编号（字段名与规则编号优先精确匹配）。
# 本轮只解释 PRICE_REQUIRED 这一条阻断的规范出处。
PRICE_TOPIC_TERMS: tuple[str, ...] = (
    "PRICE_REQUIRED",
    "Price",
    "美元售价",
    "留空",
    "默认值",
)

# 阻断规则对应的人工修复入口；助手只回指入口，不代为执行。
RULE_MANUAL_TOOLS: dict[str, str] = {
    "PRICE_REQUIRED": "update_price",
    "REVIEW_CURRENT": "approve",
    "CLAIM_SUPPORT": "confirm_fact",
    "FACT_SCOPE": "confirm_fact",
    "SKU_IDENTITY": "confirm_fact",
    "MEDIA_QUALITY": "confirm_fact",
}

RULE_TYPE_SOURCE_TYPES: dict[str, tuple[str, ...]] = {
    "platform": ("platform_snapshot",),
    "enterprise": ("enterprise_spec",),
    "domain": ("domain_terms",),
}

REFUSAL_MESSAGE = "关键依据缺失，本次不下结论；缺口见 gaps，请补充依据后重试。"
PARTIAL_MESSAGE = "部分依据缺失，只解释可证实部分；缺口见 gaps。"
CLARIFY_MESSAGE = "不同供应商使用了相同货号，需要先澄清具体商品后才能继续解释。"
NO_BLOCKING_MESSAGE = "当前没有阻断项：按本次读取到的真实记录，生成条件已满足。"
PRICE_POLICY_NOTICE = (
    "知识库只说明字段默认值与内部规范的不同来源，不推断任何具体商品的实际美元售价。"
)
SCOPE_NOTICE = "本次只读取当前授权范围内的记录；跨范围请求一律拒绝，不返回任何证据。"


class DiagnosisParamError(ValueError):
    """工具参数不合格；调用方应记录失败并说明原因。"""


@dataclass
class ToolResult:
    """一次只读工具调用的结果；被拒绝时只回指人工入口，不带任何执行痕迹。"""

    tool_name: str
    permission_verdict: str
    result_summary: str
    error_code: str | None = None
    payload: dict[str, Any] | None = None
    card: dict[str, Any] | None = None
    ok: bool = False


@dataclass
class DiagnosisOutcome:
    """一次解释的完整结果：HTTP 状态码、响应体与是否给出了结论。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


@dataclass
class IdentityOutcome:
    """商品身份核实的结论：唯一命中、需澄清或未找到。"""

    status_code: int
    body: dict[str, Any]
    resolved: bool


# --- 读取来源 -----------------------------------------------------------


@dataclass
class Sources:
    """全部只读来源；每一项都只调用上游模块的读取函数。

    缺省实现直接调用各模块的公开只读入口；测试与端点可以逐项注入替身。
    本模块**没有任何写入来源**，也不接受写入回调。
    """

    read_product: Callable[..., Any] | None = None
    read_supplier_products: Callable[..., Any] | None = None
    read_skus: Callable[..., Any] | None = None
    read_issues: Callable[..., Any] | None = None
    read_evidence: Callable[..., Any] | None = None
    read_task: Callable[..., Any] | None = None
    read_price_state: Callable[..., Any] | None = None
    read_review_state: Callable[..., Any] | None = None
    read_rule_chunks: Callable[..., Any] | None = None


_BOUND_SOURCES: Sources = Sources()


def bind_sources(sources: Sources | None) -> None:
    """绑定模块级默认来源；传 None 恢复为各模块的公开只读入口。"""
    global _BOUND_SOURCES
    _BOUND_SOURCES = sources if sources is not None else Sources()


def _resolve_sources(sources: Sources | None) -> Sources:
    active = sources if sources is not None else _BOUND_SOURCES
    return Sources(
        read_product=active.read_product or _default_read_product,
        read_supplier_products=active.read_supplier_products
        or _default_read_supplier_products,
        read_skus=active.read_skus or _default_read_skus,
        read_issues=active.read_issues or _default_read_issues,
        read_evidence=active.read_evidence or _default_read_evidence,
        read_task=active.read_task or _default_read_task,
        read_price_state=active.read_price_state or _default_read_price_state,
        read_review_state=active.read_review_state or _default_read_review_state,
        read_rule_chunks=active.read_rule_chunks or _default_read_rule_chunks,
    )


def _as_dict(record: Any) -> dict[str, Any]:
    if record is None:
        return {}
    if isinstance(record, dict):
        return dict(record)
    payload = getattr(record, "to_payload", None)
    if callable(payload):
        try:
            value = payload()
        except Exception:  # noqa: BLE001 - 读取失败按缺项处理，不编造内容
            value = None
        if isinstance(value, dict):
            return dict(value)
    return {
        name: getattr(record, name)
        for name in dir(record)
        if not name.startswith("_") and not callable(getattr(record, name, None))
    }


def _default_read_product(scope_id: str, product_id: str) -> dict[str, Any] | None:
    record = products.get_product(scope_id, product_id)
    return None if record is None else _as_dict(record)


def _default_read_supplier_products(
    scope_id: str, product_id: str | None = None
) -> list[dict[str, Any]]:
    rows, _cursor = supplier_links.list_supplier_products(
        scope_id, product_id=product_id, limit=MAX_SUPPLIER_PRODUCTS
    )
    return [_as_dict(row) for row in rows]


def _default_read_skus(scope_id: str, product_id: str) -> list[dict[str, Any]]:
    rows, _cursor = skus.list_skus(scope_id, product_id, limit=MAX_SKUS)
    return [_as_dict(row) for row in rows]


def _default_read_issues(
    scope_id: str, product_id: str, *, level: str | None = None, status: str | None = None
) -> dict[str, Any]:
    outcome = evidence_review.build_queue(
        scope_id=scope_id,
        product_id=product_id,
        level=level,
        status=status,
        limit=MAX_ISSUES,
    )
    return dict(outcome.body)


def _default_read_evidence(
    scope_id: str,
    product_id: str,
    *,
    thread_id: str | None = None,
    issue_key: str | None = None,
    candidate_id: str | None = None,
) -> dict[str, Any] | None:
    if not thread_id:
        return None
    outcome = evidence_review.build_workspace(
        scope_id=scope_id,
        product_id=product_id,
        thread_id=thread_id,
        issue_key=issue_key,
        candidate_id=candidate_id,
    )
    if outcome.status_code != 200:
        return None
    return dict(outcome.body)


def _default_read_task(scope_id: str, task_id: str) -> dict[str, Any] | None:
    record = tasks.get_task(scope_id, task_id)
    return None if record is None else _as_dict(record)


def _default_read_price_state(scope_id: str, product_id: str) -> dict[str, Any] | None:
    record = listings.find_listing_by_product(scope_id, product_id)
    if record is None:
        return None
    variants = [dict(item) for item in (getattr(record, "variants", ()) or ())]
    rows = listings.get_variant_prices(scope_id, str(record.listing_id))
    return {
        "listing_id": str(record.listing_id),
        "listing_revision": int(getattr(record, "revision", 0) or 0),
        "summary": listing_prices.summarize(variants, rows),
    }


def _default_read_review_state(
    scope_id: str, product_id: str, *, revision_version: int | None = None
) -> dict[str, Any]:
    return claim_review.read_review_state(
        scope_id=scope_id, product_id=product_id, revision_version=revision_version
    )


def _default_read_rule_chunks(
    scope_id: str,
    *,
    platform: str | None = None,
    market: str | None = None,
    category: str | None = None,
) -> list[Any]:
    return list(
        knowledge.list_retrieval_rows(
            scope_id,
            access_scope=retrieval.DEFAULT_ACCESS_SCOPE,
            platform=platform,
            market=market,
            category=category,
        )
    )


# --- 小工具 -------------------------------------------------------------


def _clean(value: Any, limit: int = MAX_ID_LENGTH) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _opt(value: Any, limit: int = MAX_ID_LENGTH) -> str | None:
    """可选文本：缺失时保持 None，不伪造空字符串。"""
    if not isinstance(value, str):
        return None
    candidate = value.strip()[:limit]
    return candidate or None


def _field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _text_of(item: Any, name: str) -> str:
    value = _field(item, name, "")
    return value if isinstance(value, str) else ""


def _looks_like_path(value: str) -> bool:
    return bool(_PATH_LIKE.search(value))


def _scrub(value: Any) -> Any:
    """剔除凭据键与任何磁盘路径样式的值；受控定位字段原样保留。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in FORBIDDEN_PAYLOAD_KEYS:
                continue
            cleaned[str(key)] = _scrub(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    if isinstance(value, str) and _looks_like_path(value):
        return None
    return value


def _option_label(options: Any) -> str:
    values: list[str] = []
    for option in options or ():
        if isinstance(option, dict):
            value = option.get("value")
        else:
            value = getattr(option, "value", None)
        if isinstance(value, str) and value.strip():
            values.append(value.strip())
    return " / ".join(values)


def _sku_label(sku_id: str, options: Any) -> str:
    label = _option_label(options)
    return f"{label}（{sku_id}）" if label else sku_id


def _guarantees() -> dict[str, Any]:
    """结构性保证：只读、零写入、来源分列、缺项点名、证据不出范围。"""
    return {
        "read_only": READ_ONLY,
        "writes": 0,
        "human_only": HUMAN_ONLY,
        "mode": MODE,
        "auto_confirm": False,
        "auto_approve": False,
        "auto_export": False,
        "assistant_may_change_price": False,
        "assistant_may_confirm_facts": False,
        "assistant_may_approve": False,
        "assistant_may_export": False,
        "assistant_may_download": False,
        "assistant_may_publish": False,
        "assistant_may_delete": False,
        "assistant_may_reset": False,
        "knowledge_never_substitutes_product_fact": True,
        "internal_requirement_never_presented_as_platform_rule": True,
        "platform_default_is_not_internal_requirement": True,
        "missing_basis_is_named": True,
        "evidence_never_leaves_scope": True,
        "no_disk_paths_in_evidence": True,
        "no_credentials_in_payload": True,
        "tool_order_does_not_change_conclusion": True,
        "answer_reads_live_state": True,
        "no_external_calls": True,
    }


def _manual_entry(tool_name: str) -> dict[str, str]:
    entry = dict(MANUAL_ENTRY_DEFAULT)
    entry.update(MANUAL_ENTRIES.get(tool_name, {}))
    entry["tool"] = tool_name
    return entry


def _denied(tool_name: str) -> ToolResult:
    return ToolResult(
        tool_name=str(tool_name),
        permission_verdict="denied",
        result_summary="manual entry required",
        error_code=MANUAL_ENTRY_REQUIRED_CODE,
        payload={"manual_entry": _manual_entry(tool_name)},
        card=None,
        ok=False,
    )


def _invalid(tool_name: str) -> ToolResult:
    return ToolResult(
        tool_name=str(tool_name),
        permission_verdict="denied",
        result_summary="invalid params",
        error_code=INVALID_TOOL_PARAMS_CODE,
    )


def _failed(tool_name: str) -> ToolResult:
    LOGGER.warning("assistant diagnosis tool failed: %s", tool_name)
    return ToolResult(
        tool_name=str(tool_name),
        permission_verdict="denied",
        result_summary="tool failed",
        error_code=TOOL_FAILED_CODE,
    )


def _card(
    card_type: str,
    resource_id: str,
    source_tool: str,
    trace_id: str,
    revision: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    return {
        "card_type": card_type,
        "resource_id": str(resource_id),
        "revision": int(revision),
        "source_tool": source_tool,
        "trace_id": str(trace_id),
        "payload": payload,
    }


def _quote_line(content: str, needle: str) -> str:
    """从片段正文里取一行真实原文作为引用；引用永远是原文的连续子串。"""
    for line in (content or "").splitlines():
        if needle in line:
            candidate = line.strip()
            if candidate:
                return candidate[:MAX_QUOTE_LENGTH]
    return ""


def _manual_entry_for_rule(rule: str) -> dict[str, str]:
    return _manual_entry(RULE_MANUAL_TOOLS.get(rule, "approve"))


def _gap(code: str, missing: str, message: str, **extra: Any) -> dict[str, Any]:
    entry = {"code": code, "missing": missing, "message": message}
    entry.update(extra)
    return entry


# --- 商品身份 -----------------------------------------------------------


def resolve_identity(
    *,
    scope_id: str,
    product_id: str | None = None,
    supplier_product_no: str | None = None,
    sources: Sources | None = None,
) -> IdentityOutcome:
    """核实商品身份；不同供应商使用同一货号时先澄清，不继续解释。

    客户端给的选择只用于定位；身份一律由后端在当前范围内重新读取。
    """
    active = _resolve_sources(sources)
    wanted_product = _clean(product_id)
    wanted_no = _clean(supplier_product_no)

    if not wanted_product and not wanted_no:
        return IdentityOutcome(
            400,
            {
                "code": IDENTITY_REQUIRED_CODE,
                "message": "需要提供商品标识或供应商货号才能核实身份。",
            },
            False,
        )

    rows = active.read_supplier_products(scope_id)
    candidates: list[dict[str, Any]] = []
    for row in rows or ():
        record = _as_dict(row)
        row_no = _clean(record.get("supplier_product_no"))
        row_product = _clean(record.get("product_id"))
        if wanted_product and row_product != wanted_product:
            continue
        if wanted_no and row_no != wanted_no:
            continue
        candidates.append(record)

    if wanted_no:
        suppliers = sorted({_clean(item.get("supplier_id")) for item in candidates})
        if len(suppliers) > 1:
            return IdentityOutcome(
                200,
                {
                    "code": IDENTITY_AMBIGUOUS_CODE,
                    "message": CLARIFY_MESSAGE,
                    "supplier_product_no": wanted_no,
                    "supplier_ids": suppliers,
                    "candidates": [
                        {
                            "supplier_product_id": _clean(item.get("supplier_product_id")),
                            "supplier_id": _clean(item.get("supplier_id")),
                            "product_id": _clean(item.get("product_id")),
                            "supplier_product_no": _clean(item.get("supplier_product_no")),
                        }
                        for item in sorted(
                            candidates,
                            key=lambda item: (
                                _clean(item.get("supplier_id")),
                                _clean(item.get("supplier_product_id")),
                            ),
                        )
                    ],
                },
                False,
            )

    if wanted_product:
        product = active.read_product(scope_id, wanted_product)
        if not product:
            return IdentityOutcome(
                404,
                {
                    "code": IDENTITY_NOT_FOUND_CODE,
                    "message": "当前范围内未找到该商品，或该商品不在授权范围内。",
                },
                False,
            )
        product_view = _as_dict(product)
    else:
        if not candidates:
            return IdentityOutcome(
                404,
                {
                    "code": IDENTITY_NOT_FOUND_CODE,
                    "message": "当前范围内没有使用该货号的货源商品。",
                },
                False,
            )
        product_view = _as_dict(
            active.read_product(scope_id, _clean(candidates[0].get("product_id")))
        )
        if not product_view:
            return IdentityOutcome(
                404,
                {
                    "code": IDENTITY_NOT_FOUND_CODE,
                    "message": "当前范围内未找到该货号对应的内部商品。",
                },
                False,
            )

    resolved_product_id = _clean(product_view.get("product_id"))
    matched = [
        item for item in candidates if _clean(item.get("product_id")) == resolved_product_id
    ]
    return IdentityOutcome(
        200,
        {
            "product_id": resolved_product_id,
            "name": _clean(product_view.get("name"), 200),
            "internal_code": _clean(product_view.get("internal_code")),
            "archive_status": _clean(product_view.get("archive_status")),
            "product_revision": int(product_view.get("revision") or 0),
            "supplier_product_no": (
                wanted_no or (_clean(matched[0].get("supplier_product_no")) if matched else "")
            ),
            "supplier_id": _clean(matched[0].get("supplier_id")) if matched else "",
            "supplier_product_id": (
                _clean(matched[0].get("supplier_product_id")) if matched else ""
            ),
            "clarified": True,
        },
        True,
    )


# --- 五个只读工具 -------------------------------------------------------


def _tool_list_issues(
    params: dict[str, Any],
    *,
    scope_id: str,
    trace_id: str,
    revision: int,
    active: Sources,
) -> ToolResult:
    product_id = _clean(params.get("product_id"))
    if not product_id or not ID_PATTERN.fullmatch(product_id):
        return _invalid(TOOL_LIST_ISSUES)
    body = active.read_issues(
        scope_id,
        product_id,
        level=_clean(params.get("level")) or None,
        status=_clean(params.get("status")) or None,
    )
    if not isinstance(body, dict):
        return _failed(TOOL_LIST_ISSUES)
    sku_labels: dict[str, str] = {}
    for raw_sku in active.read_skus(scope_id, product_id) or ():
        sku = _as_dict(raw_sku)
        sku_id = _clean(sku.get("sku_id"))
        if sku_id:
            sku_labels[sku_id] = _sku_label(sku_id, sku.get("options"))
    items: list[dict[str, Any]] = []
    for raw in (body.get("items") or [])[:MAX_ISSUES]:
        row = _as_dict(raw)
        items.append(
            {
                "issue_key": _clean(row.get("issue_key"), 200),
                "rule": _clean(row.get("rule")),
                "category": _clean(row.get("category")),
                "category_label": _clean(row.get("category_label"), 200),
                "level": _clean(row.get("level")),
                "level_label": _clean(row.get("level_label"), 200),
                "blocking": bool(row.get("blocking")),
                "code": _clean(row.get("code")),
                "status": _clean(row.get("status")),
                "status_label": _clean(row.get("status_label"), 200),
                "resolved": bool(row.get("resolved")),
                "reason": _clean(row.get("reason"), MAX_QUOTE_LENGTH),
                "issue_reason": _clean(row.get("issue_reason"), MAX_QUOTE_LENGTH),
                "remediation": _clean(row.get("remediation"), MAX_QUOTE_LENGTH),
                "candidate_ids": [
                    _clean(item) for item in (row.get("candidate_ids") or []) if _clean(item)
                ],
                "related_sku_ids": [
                    _clean(item) for item in (row.get("related_sku_ids") or []) if _clean(item)
                ],
                "related_sku_labels": [
                    sku_labels.get(_clean(item), _clean(item))
                    for item in (row.get("related_sku_ids") or [])
                    if _clean(item)
                ],
                "thread_id": _clean(row.get("thread_id")),
                "occurrence": int(row.get("occurrence") or 0),
                "locate": _scrub(row.get("locate") or {}),
            }
        )
    blocking_open = [
        item for item in items if item["blocking"] and not item["resolved"]
    ]
    payload = {
        "product_id": product_id,
        "items": items,
        "total": len(items),
        "blocking_open": blocking_open,
        "blocking_open_count": len(blocking_open),
    }
    return ToolResult(
        tool_name=TOOL_LIST_ISSUES,
        permission_verdict="allowed",
        result_summary=f"issues={len(items)}; blocking_open={len(blocking_open)}",
        error_code=None,
        payload=payload,
        card=_card(CARD_ISSUE_LIST, product_id, TOOL_LIST_ISSUES, trace_id, revision, payload),
        ok=True,
    )


def _evidence_entries(body: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    columns = body.get("columns") or {}
    for raw in (columns.get("evidence") or [])[:MAX_EVIDENCE_ENTRIES]:
        row = _as_dict(raw)
        entries.append(
            {
                "evidence_id": _clean(row.get("evidence_id"), 200),
                "candidate_id": _clean(row.get("candidate_id"), 200),
                "role": _clean(row.get("role")),
                "source_kind": _clean(row.get("source_kind")),
                "asset_id": _clean(row.get("asset_id")),
                "image_id": _clean(row.get("image_id")),
                "locator": _scrub(row.get("locator")),
                "region": _scrub(row.get("region")),
                "region_available": bool(row.get("region_available")),
                "quote": _clean(row.get("quote"), MAX_QUOTE_LENGTH),
                "verified": row.get("verified"),
            }
        )
    for raw in (body.get("facts") or [])[:MAX_EVIDENCE_ENTRIES]:
        fact = _as_dict(raw)
        for evidence in fact.get("evidence") or []:
            if not isinstance(evidence, dict):
                continue
            entries.append(
                {
                    "evidence_id": _clean(evidence.get("evidence_id"), 200)
                    or _clean(fact.get("fact_id"), 200),
                    "candidate_id": _clean(fact.get("fact_id"), 200),
                    "role": "confirmed_fact",
                    "source_kind": _clean(evidence.get("source_kind")),
                    "asset_id": _opt(evidence.get("asset_id")),
                    "image_id": _opt(evidence.get("image_id")),
                    "locator": _scrub(evidence.get("locator")),
                    "region": _scrub(evidence.get("region")),
                    "region_available": isinstance(evidence.get("region"), dict),
                    "quote": _clean(evidence.get("quote"), MAX_QUOTE_LENGTH),
                    "verified": evidence.get("verified"),
                }
            )
    entries.sort(key=lambda item: (item["role"] != "focus", item["evidence_id"]))
    return entries[:MAX_EVIDENCE_ENTRIES]


def _tool_get_evidence(
    params: dict[str, Any],
    *,
    scope_id: str,
    trace_id: str,
    revision: int,
    active: Sources,
) -> ToolResult:
    product_id = _clean(params.get("product_id"))
    if not product_id or not ID_PATTERN.fullmatch(product_id):
        return _invalid(TOOL_GET_EVIDENCE)
    product = active.read_product(scope_id, product_id)
    if not product:
        return ToolResult(
            tool_name=TOOL_GET_EVIDENCE,
            permission_verdict="denied",
            result_summary="out of scope",
            error_code=EVIDENCE_OUT_OF_SCOPE_CODE,
            payload={
                "code": EVIDENCE_OUT_OF_SCOPE_CODE,
                "message": "该商品不在当前授权范围内，本次不返回任何证据。",
                "product_id": product_id,
                "evidence": [],
            },
        )
    thread_id = _clean(params.get("thread_id")) or None
    if thread_id is None:
        # 没有显式线程时，从当前范围的问题状态里定位；只读，不推进任何状态。
        located = active.read_issues(scope_id, product_id)
        for raw in (located or {}).get("items") or []:
            candidate_thread = _clean(_as_dict(raw).get("thread_id"))
            if candidate_thread:
                thread_id = candidate_thread
                break
    body = active.read_evidence(
        scope_id,
        product_id,
        thread_id=thread_id,
        issue_key=_clean(params.get("issue_key"), 200) or None,
        candidate_id=_clean(params.get("candidate_id"), 200) or None,
    )
    if not isinstance(body, dict):
        return ToolResult(
            tool_name=TOOL_GET_EVIDENCE,
            permission_verdict="allowed",
            result_summary="evidence=0",
            error_code=EVIDENCE_NOT_FOUND_CODE,
            payload={
                "code": EVIDENCE_NOT_FOUND_CODE,
                "message": "当前范围内没有可展示的获准摘录；缺的是商品证据，不是知识片段。",
                "product_id": product_id,
                "evidence": [],
                "missing": MISSING_EVIDENCE,
            },
        )
    entries = _evidence_entries(body)
    payload = {
        "product_id": product_id,
        "thread_id": _clean(body.get("thread_id")),
        "evidence": entries,
        "evidence_count": len(entries),
        "controlled_locator_only": True,
    }
    return ToolResult(
        tool_name=TOOL_GET_EVIDENCE,
        permission_verdict="allowed",
        result_summary=f"evidence={len(entries)}",
        error_code=None,
        payload=payload,
        card=_card(CARD_EVIDENCE, product_id, TOOL_GET_EVIDENCE, trace_id, revision, payload),
        ok=True,
    )


_TASK_NEXT_STEP: dict[str, str] = {
    "PENDING": "任务仍在排队，由任务队列按预算领取。",
    "RUNNING": "任务正在执行，等待节点结果。",
    "WAITING_HUMAN": "任务在等待人工处理：请在对应页面完成人工步骤后恢复。",
    "SUCCEEDED": "任务已成功结束，无需再处理。",
    "FAILED": "任务失败：请在任务面板按失败原因重试或改由人工处理。",
    "CANCELLED": "任务已取消，如需继续请重新发起。",
}


def _tool_task_status(
    params: dict[str, Any],
    *,
    scope_id: str,
    trace_id: str,
    revision: int,
    active: Sources,
) -> ToolResult:
    task_id = _clean(params.get("task_id"))
    if not task_id or not ID_PATTERN.fullmatch(task_id):
        return _invalid(TOOL_TASK_STATUS)
    record = active.read_task(scope_id, task_id)
    if not record:
        return ToolResult(
            tool_name=TOOL_TASK_STATUS,
            permission_verdict="denied",
            result_summary="out of scope",
            error_code=TASK_OUT_OF_SCOPE_CODE,
            payload={
                "code": TASK_OUT_OF_SCOPE_CODE,
                "message": "该任务不在当前授权范围内，本次不返回任何任务状态。",
                "task_id": task_id,
            },
        )
    view = _as_dict(record)
    status = _clean(view.get("status"))
    payload = {
        "task_id": _clean(view.get("task_id")) or task_id,
        "product_id": _clean(view.get("product_id")),
        "operation": _clean(view.get("operation")),
        "status": status,
        "node": _clean(view.get("operation")),
        "waiting_reason": "WAITING_HUMAN" if status == "WAITING_HUMAN" else None,
        "failure_category": view.get("failure_category"),
        "attempt": int(view.get("attempt") or 0),
        "max_attempts": int(view.get("max_attempts") or 0),
        "retryable": bool(view.get("retryable")),
        "next_step": _TASK_NEXT_STEP.get(status, "请由人工核对任务状态。"),
    }
    return ToolResult(
        tool_name=TOOL_TASK_STATUS,
        permission_verdict="allowed",
        result_summary=f"status={status}",
        error_code=None,
        payload=payload,
        card=_card(CARD_TASK_STATUS, task_id, TOOL_TASK_STATUS, trace_id, revision, payload),
        ok=True,
    )


def _price_records(price_state: Any) -> list[dict[str, Any]]:
    if not isinstance(price_state, dict):
        return []
    summary = price_state.get("summary")
    if not isinstance(summary, dict):
        return []
    records: list[dict[str, Any]] = []
    for entry in summary.get("variants") or []:
        row = _as_dict(entry)
        sku_id = _clean(row.get("sku_id"))
        if not sku_id:
            continue
        price = row.get("price")
        records.append(
            {
                "sku_id": sku_id,
                "options": [dict(item) for item in (row.get("options") or []) if isinstance(item, dict)],
                "option_label": _option_label(row.get("options")),
                "label": _sku_label(sku_id, row.get("options")),
                "price": price if isinstance(price, str) else None,
                "currency": _clean(row.get("currency")) or listing_prices.PRICE_CURRENCY,
                "price_confirmed": bool(row.get("price_confirmed")),
                "confirmed_by": row.get("confirmed_by"),
            }
        )
    return records


def _tool_generation_readiness(
    params: dict[str, Any],
    *,
    scope_id: str,
    trace_id: str,
    revision: int,
    active: Sources,
) -> ToolResult:
    product_id = _clean(params.get("product_id"))
    if not product_id or not ID_PATTERN.fullmatch(product_id):
        return _invalid(TOOL_GENERATION_READINESS)
    raw_version = params.get("revision_version")
    revision_version: int | None = None
    if raw_version is not None:
        if isinstance(raw_version, bool) or not isinstance(raw_version, int):
            return _invalid(TOOL_GENERATION_READINESS)
        revision_version = int(raw_version)

    price_state = active.read_price_state(scope_id, product_id)
    review_state = active.read_review_state(
        scope_id, product_id, revision_version=revision_version
    )
    if not isinstance(review_state, dict):
        review_state = {}

    records = _price_records(price_state)
    missing_records = [item for item in records if not item["price_confirmed"]]
    review = review_state.get("review")
    verification = review if isinstance(review, dict) else None
    failed_checks = list((verification or {}).get("failed_checks") or [])
    blocking_findings = list((verification or {}).get("blocking") or [])
    queue = review_state.get("queue") if isinstance(review_state.get("queue"), dict) else {}
    eligible = list(queue.get("eligible") or [])

    missing: list[dict[str, Any]] = []
    if price_state is None:
        missing.append(
            {
                "missing": MISSING_LISTING,
                "message": "该商品还没有模拟刊登记录，无法核对变体售价。",
            }
        )
    for item in missing_records:
        missing.append(
            {
                "missing": MISSING_PRICE_RECORDS,
                "sku_id": item["sku_id"],
                "label": item["label"],
                "rule": listing_prices.PRICE_REQUIRED_RULE,
                "message": f"变体 {item['label']} 没有人工确认的有效美元售价记录。",
            }
        )
    if verification is None:
        missing.append(
            {
                "missing": MISSING_REVISION,
                "message": "当前没有可核验的刊登修订，无法判断生成条件。",
            }
        )

    affected = sorted({item["sku_id"] for item in missing_records})
    ready = (
        price_state is not None
        and not missing_records
        and verification is not None
        and not failed_checks
        and not blocking_findings
    )
    payload = {
        "product_id": product_id,
        "listing_id": _clean((price_state or {}).get("listing_id")),
        "listing_revision": int((price_state or {}).get("listing_revision") or 0),
        "current_revision": None
        if verification is None
        else _as_dict(verification.get("revision")),
        "current_version": None
        if verification is None
        else verification.get("current_version"),
        "ready": bool(ready),
        "missing": missing,
        "failed_checks": [str(item) for item in failed_checks],
        "blocking_finding_count": len(blocking_findings),
        "eligible_revision_count": len(eligible),
        "price_records": records,
        "missing_price_records": missing_records,
        "affected_sku_ids": affected,
        "rule": listing_prices.PRICE_REQUIRED_RULE,
    }
    return ToolResult(
        tool_name=TOOL_GENERATION_READINESS,
        permission_verdict="allowed",
        result_summary=f"ready={int(bool(ready))}; missing_price={len(missing_records)}",
        error_code=None,
        payload=payload,
        card=_card(
            CARD_GENERATION_READINESS,
            product_id,
            TOOL_GENERATION_READINESS,
            trace_id,
            revision,
            payload,
        ),
        ok=True,
    )


def _resolve_chunk(candidates: Sequence[Any], selector: dict[str, Any]) -> Any | None:
    for item in candidates:
        expected_source = selector.get("source_type")
        if expected_source and _text_of(item, "source_type") != expected_source:
            continue
        expected_rule = selector.get("rule_number")
        if expected_rule and _text_of(item, "rule_number") != expected_rule:
            continue
        contains = selector.get("content_contains")
        if contains and contains not in _text_of(item, "content"):
            continue
        if _text_of(item, "chunk_id").strip():
            return item
    return None


def _snippet_view(item: Any) -> dict[str, Any]:
    source_type = _text_of(item, "source_type")
    return {
        "chunk_id": _text_of(item, "chunk_id"),
        "document_id": _text_of(item, "document_id"),
        "document_title": _text_of(item, "document_title"),
        "version_id": _text_of(item, "version_id"),
        "version_label": _text_of(item, "version_label"),
        "chunk_index": int(_field(item, "chunk_index", 0) or 0),
        "parent_section": _text_of(item, "parent_section"),
        "rule_number": _field(item, "rule_number"),
        "term": _field(item, "term"),
        "source_type": source_type,
        "source_label": cited_answers.source_label(source_type),
        "source_url": _field(item, "source_url"),
        "language": _text_of(item, "language"),
        "quote": _text_of(item, "content")[:MAX_QUOTE_LENGTH],
    }


def _rule_claim(
    *,
    claim_id: str,
    statement: str,
    source_type: str,
    rule_number: str | None,
    support_terms: Sequence[str],
    quote: str,
    chunk_id: str | None,
    blocking: bool,
    kind: str,
) -> dict[str, Any]:
    return {
        "claim_id": claim_id,
        "statement": statement,
        "source_type": source_type,
        "rule_number": rule_number,
        "support_terms": list(support_terms),
        "citations": [{"chunk_id": chunk_id or "", "quote": quote}],
        "blocking": bool(blocking),
        "kind": kind,
    }


def _tool_platform_rules(
    params: dict[str, Any],
    *,
    scope_id: str,
    trace_id: str,
    revision: int,
    active: Sources,
) -> ToolResult:
    question = _clean(params.get("question"), MAX_QUESTION_LENGTH)
    if not question:
        return _invalid(TOOL_PLATFORM_RULES)
    rule_type = _clean(params.get("rule_type")) or None
    if rule_type is not None and rule_type not in RULE_TYPE_SOURCE_TYPES:
        return _invalid(TOOL_PLATFORM_RULES)

    rows = active.read_rule_chunks(
        scope_id,
        platform=_clean(params.get("platform")) or None,
        market=_clean(params.get("market")) or None,
        category=_clean(params.get("category")) or None,
    )
    candidates = list(rows or ())
    if rule_type is not None:
        allowed = RULE_TYPE_SOURCE_TYPES[rule_type]
        candidates = [
            item for item in candidates if _text_of(item, "source_type") in allowed
        ]

    search_text = (question + " " + " ".join(PRICE_TOPIC_TERMS)).strip()
    visible = cited_answers.visible_candidates_for_question(search_text, candidates)
    snippets = [_snippet_view(item) for item in visible[:MAX_RULE_SNIPPETS]]

    claims: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []

    platform_chunk = _resolve_chunk(
        visible,
        {
            "source_type": SOURCE_PLATFORM_SNAPSHOT,
            "content_contains": PLATFORM_PRICE_MARKER,
        },
    )
    if platform_chunk is not None:
        platform_quote = _quote_line(_text_of(platform_chunk, "content"), PLATFORM_PRICE_MARKER)
        claims.append(
            _rule_claim(
                claim_id="platform-price-default",
                statement=PLATFORM_PRICE_STATEMENT,
                source_type=SOURCE_PLATFORM_SNAPSHOT,
                rule_number=None,
                support_terms=PLATFORM_PRICE_TERMS,
                quote=platform_quote,
                chunk_id=_text_of(platform_chunk, "chunk_id").strip(),
                blocking=True,
                kind="platform_default",
            )
        )
    else:
        gaps.append(
            _gap(
                RULE_EVIDENCE_INSUFFICIENT_CODE,
                MISSING_PLATFORM_PRICE_SOURCE,
                "本次可见候选里没有平台 Price 留空默认值的出处；不能凭印象说明平台行为。",
                statement_id="platform-price-default",
            )
        )

    enterprise_chunk = _resolve_chunk(
        visible,
        {
            "source_type": SOURCE_ENTERPRISE_SPEC,
            "rule_number": ENTERPRISE_PRICE_RULE,
        },
    )
    if enterprise_chunk is not None:
        enterprise_quote = _quote_line(
            _text_of(enterprise_chunk, "content"), ENTERPRISE_PRICE_TERMS[0]
        )
        claims.append(
            _rule_claim(
                claim_id="enterprise-price-required",
                statement=ENTERPRISE_PRICE_STATEMENT,
                source_type=SOURCE_ENTERPRISE_SPEC,
                rule_number=ENTERPRISE_PRICE_RULE,
                support_terms=ENTERPRISE_PRICE_TERMS,
                quote=enterprise_quote,
                chunk_id=_text_of(enterprise_chunk, "chunk_id").strip(),
                blocking=True,
                kind="internal_requirement",
            )
        )
    # 片段缺失不算缺口：内部要求的出处是规则目录（来源与版本可定位），
    # 知识片段只是补充引用。规则目录本身缺失才点名。

    verification = cited_answers.verify_claims(claims, visible)
    payload = {
        "question": question,
        "rule_type": rule_type,
        "snippets": snippets,
        "visible_candidate_count": len(visible),
        "claims": verification["claims"],
        "evidence": verification["evidence"],
        "rejected_citations": verification["rejected_citations"],
        "gaps": list(verification["gaps"]) + gaps,
        "ignored_document_instructions": cited_answers.collect_ignored_instructions(visible),
        "verification_status": verification["status"],
        "blocking_missing": bool(verification["blocking_missing"]),
        "price_policy": PRICE_POLICY_NOTICE,
    }
    return ToolResult(
        tool_name=TOOL_PLATFORM_RULES,
        permission_verdict="allowed",
        result_summary=(
            f"snippets={len(snippets)}; supported={verification['supported_count']}"
        ),
        error_code=None,
        payload=payload,
        card=_card(
            CARD_RULE_CITATION, scope_id, TOOL_PLATFORM_RULES, trace_id, revision, payload
        ),
        ok=True,
    )


_TOOL_HANDLERS: dict[str, Callable[..., ToolResult]] = {
    TOOL_LIST_ISSUES: _tool_list_issues,
    TOOL_GET_EVIDENCE: _tool_get_evidence,
    TOOL_TASK_STATUS: _tool_task_status,
    TOOL_GENERATION_READINESS: _tool_generation_readiness,
    TOOL_PLATFORM_RULES: _tool_platform_rules,
}


def call_tool(
    tool_name: str,
    raw_params: dict[str, Any],
    *,
    scope_id: str,
    trace_id: str,
    revision: int = 1,
    sources: Sources | None = None,
) -> ToolResult:
    """执行一个只读工具；白名单、参数与范围全部由后端复查。

    白名单之外的任何工具名都被拒绝，并只回指人工操作入口 —— 助手没有改价、确认
    事实、批准、删除、重置、导出、下载或发布工具。
    """
    name = str(tool_name or "")
    if name not in ALLOWED_TOOLS or name in FORBIDDEN_TOOLS:
        return _denied(name)

    params = raw_params if isinstance(raw_params, dict) else {}
    if not set(params.keys()).issubset(PARAM_KEYS_BY_TOOL[name]):
        return _invalid(name)

    active = _resolve_sources(sources)
    handler = _TOOL_HANDLERS[name]
    try:
        return handler(
            params,
            scope_id=scope_id,
            trace_id=trace_id,
            revision=int(revision),
            active=active,
        )
    except DiagnosisParamError:
        return _invalid(name)
    except Exception:  # noqa: BLE001 - 存储或工具异常不得泄漏商品事实
        return _failed(name)


# --- 解释 ---------------------------------------------------------------


def _default_plan(
    *, product_id: str, task_id: str | None, question: str, revision_version: int | None
) -> list[dict[str, Any]]:
    plan: list[dict[str, Any]] = [
        {"tool": TOOL_GENERATION_READINESS, "params": _readiness_params(product_id, revision_version)},
        {"tool": TOOL_LIST_ISSUES, "params": {"product_id": product_id}},
        {"tool": TOOL_GET_EVIDENCE, "params": {"product_id": product_id}},
        {"tool": TOOL_PLATFORM_RULES, "params": {"question": question}},
    ]
    if task_id:
        plan.append({"tool": TOOL_TASK_STATUS, "params": {"task_id": task_id}})
    return plan


def _readiness_params(product_id: str, revision_version: int | None) -> dict[str, Any]:
    params: dict[str, Any] = {"product_id": product_id}
    if revision_version is not None:
        params["revision_version"] = int(revision_version)
    return params


def _normalize_plan(
    plan: Sequence[Any] | None,
    *,
    product_id: str,
    task_id: str | None,
    question: str,
    revision_version: int | None,
) -> list[dict[str, Any]]:
    """把调用方给的计划补齐成完整参数；工具顺序原样保留。"""
    if not plan:
        return _default_plan(
            product_id=product_id,
            task_id=task_id,
            question=question,
            revision_version=revision_version,
        )
    normalized: list[dict[str, Any]] = []
    for step in plan:
        if isinstance(step, str):
            name = step.strip()
            params: dict[str, Any] = {}
        elif isinstance(step, dict):
            name = str(step.get("tool") or "").strip()
            raw = step.get("params")
            params = dict(raw) if isinstance(raw, dict) else {}
        else:
            continue
        if name not in ALLOWED_TOOLS:
            normalized.append({"tool": name, "params": params})
            continue
        if name in (TOOL_LIST_ISSUES, TOOL_GET_EVIDENCE, TOOL_GENERATION_READINESS):
            params.setdefault("product_id", product_id)
        if name == TOOL_GENERATION_READINESS and revision_version is not None:
            params.setdefault("revision_version", int(revision_version))
        if name == TOOL_TASK_STATUS and task_id:
            params.setdefault("task_id", task_id)
        if name == TOOL_PLATFORM_RULES:
            params.setdefault("question", question)
        normalized.append({"tool": name, "params": params})
    return normalized


def _call_record(result: ToolResult, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "tool_name": result.tool_name,
        "permission_verdict": result.permission_verdict,
        "result_summary": result.result_summary,
        "error_code": result.error_code,
        "params": {
            key: ("present" if key == "cursor" else value)
            for key, value in sorted(params.items())
            if key in {"product_id", "task_id", "level", "status", "rule_type", "platform"}
        },
    }


def _statement(
    *,
    statement_id: str,
    kind: str,
    source_type: str,
    text: str,
    blocking: bool,
    supported: bool,
    basis: dict[str, Any],
) -> dict[str, Any]:
    return {
        "statement_id": statement_id,
        "kind": kind,
        "kind_label": KIND_LABELS.get(kind, kind),
        "source_type": source_type,
        "source_label": SOURCE_KIND_LABELS.get(source_type, source_type),
        "text": text,
        "blocking": bool(blocking),
        "supported": bool(supported),
        "basis": basis,
    }


def _blocking_item(
    *,
    rule: str,
    rule_view: dict[str, Any],
    affected_sku_ids: Sequence[str],
    affected_labels: Sequence[str],
    reason: str,
    origin: str,
) -> dict[str, Any]:
    return {
        "rule": rule,
        "rule_source": _clean(rule_view.get("source"), 200),
        "rule_source_kind": _clean(rule_view.get("source_kind")),
        "rule_version": _clean(rule_view.get("version")),
        "declared_level": _clean(rule_view.get("declared_level")),
        "declared_level_label": _clean(rule_view.get("declared_level_label"), 200),
        "summary": _clean(rule_view.get("summary"), MAX_QUOTE_LENGTH),
        "remedy": _clean(rule_view.get("remedy"), MAX_QUOTE_LENGTH),
        "affected_sku_ids": list(affected_sku_ids),
        "affected_labels": list(affected_labels),
        "reason": reason,
        "origin": origin,
        "manual_entry": _manual_entry_for_rule(rule),
    }


def _rule_view(rule: str) -> dict[str, Any]:
    for item in claim_review.rule_catalogue():
        if str(item.get("rule")) == rule:
            return dict(item)
    return {}


def explain_blocking(
    *,
    scope_id: str,
    question: str,
    product_id: str | None = None,
    supplier_product_no: str | None = None,
    task_id: str | None = None,
    revision_version: int | None = None,
    plan: Sequence[Any] | None = None,
    trace_id: str = "",
    revision: int = 1,
    sources: Sources | None = None,
) -> DiagnosisOutcome:
    """解释某款商品为什么被阻断；全部结论来自本次真实读取，零写入。

    ``plan`` 只决定工具调用顺序；结论、缺口与卡片内容与顺序无关。
    """
    active = _resolve_sources(sources)
    question_text = _clean(question, MAX_QUESTION_LENGTH)

    identity = resolve_identity(
        scope_id=scope_id,
        product_id=product_id,
        supplier_product_no=supplier_product_no,
        sources=active,
    )
    if not identity.resolved:
        body = dict(identity.body)
        body.update(
            {
                "diagnosis_version": DIAGNOSIS_VERSION,
                "capability": CAPABILITY,
                "mode": MODE,
                "role": ASSISTANT_ROLE,
                "scope_id": scope_id,
                "question": question_text,
                "status": STATUS_CLARIFY
                if identity.body.get("code") == IDENTITY_AMBIGUOUS_CODE
                else STATUS_REFUSED,
                "answer_text": CLARIFY_MESSAGE
                if identity.body.get("code") == IDENTITY_AMBIGUOUS_CODE
                else str(identity.body.get("message") or ""),
                "statements": [],
                "blocking": [],
                "evidence": [],
                "cards": [],
                "tool_calls": [],
                "gaps": [],
                "manual_entries": [],
                "writes": 0,
                "guarantees": _guarantees(),
            }
        )
        if identity.body.get("code") == IDENTITY_AMBIGUOUS_CODE:
            body["cards"] = [
                _card(
                    CARD_IDENTITY_CLARIFICATION,
                    str(identity.body.get("supplier_product_no") or ""),
                    TOOL_LIST_ISSUES,
                    trace_id,
                    revision,
                    {
                        "supplier_product_no": identity.body.get("supplier_product_no"),
                        "supplier_ids": identity.body.get("supplier_ids"),
                        "candidates": identity.body.get("candidates"),
                    },
                )
            ]
        return DiagnosisOutcome(identity.status_code, body, False)

    resolved = dict(identity.body)
    resolved_product_id = str(resolved["product_id"])

    steps = _normalize_plan(
        plan,
        product_id=resolved_product_id,
        task_id=_clean(task_id) or None,
        question=question_text or "为什么这款商品不能导出",
        revision_version=revision_version,
    )

    results: dict[str, ToolResult] = {}
    tool_calls: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    for step in steps:
        name = str(step.get("tool") or "")
        params = step.get("params") if isinstance(step.get("params"), dict) else {}
        result = call_tool(
            name,
            params,
            scope_id=scope_id,
            trace_id=trace_id,
            revision=revision,
            sources=active,
        )
        tool_calls.append(_call_record(result, params))
        if result.error_code in (
            EVIDENCE_OUT_OF_SCOPE_CODE,
            TASK_OUT_OF_SCOPE_CODE,
            MANUAL_ENTRY_REQUIRED_CODE,
        ):
            body = {
                "diagnosis_version": DIAGNOSIS_VERSION,
                "capability": CAPABILITY,
                "mode": MODE,
                "role": ASSISTANT_ROLE,
                "scope_id": scope_id,
                "question": question_text,
                "status": STATUS_REFUSED,
                "code": result.error_code,
                "message": str((result.payload or {}).get("message") or "本次不返回任何证据。"),
                "identity": resolved,
                "statements": [],
                "blocking": [],
                "evidence": [],
                "cards": [],
                "tool_calls": tool_calls,
                "gaps": [],
                "manual_entries": [
                    (result.payload or {}).get("manual_entry") or _manual_entry(name)
                ],
                "writes": 0,
                "scope_notice": SCOPE_NOTICE,
                "guarantees": _guarantees(),
            }
            status_code = 403 if result.error_code == MANUAL_ENTRY_REQUIRED_CODE else 403
            return DiagnosisOutcome(status_code, body, False)
        results.setdefault(name, result)
        if result.card is not None:
            cards.append(result.card)

    body = _compose(
        scope_id=scope_id,
        question=question_text,
        identity=resolved,
        results=results,
        tool_calls=tool_calls,
        cards=cards,
    )
    return DiagnosisOutcome(200, body, body.get("status") != STATUS_REFUSED)


def _compose(
    *,
    scope_id: str,
    question: str,
    identity: dict[str, Any],
    results: dict[str, ToolResult],
    tool_calls: list[dict[str, Any]],
    cards: list[dict[str, Any]],
) -> dict[str, Any]:
    """按工具结果合成结论；只依赖结果集合本身，与调用顺序无关。"""
    statements: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    blocking: list[dict[str, Any]] = []
    manual_entries: list[dict[str, Any]] = []

    readiness = results.get(TOOL_GENERATION_READINESS)
    readiness_payload = (readiness.payload if readiness and readiness.ok else None) or {}
    issues_result = results.get(TOOL_LIST_ISSUES)
    issues_payload = (issues_result.payload if issues_result and issues_result.ok else None) or {}
    evidence_result = results.get(TOOL_GET_EVIDENCE)
    evidence_payload = (
        evidence_result.payload if evidence_result and evidence_result.ok else None
    ) or {}
    rules_result = results.get(TOOL_PLATFORM_RULES)
    rules_payload = (rules_result.payload if rules_result and rules_result.ok else None) or {}
    task_result = results.get(TOOL_TASK_STATUS)
    task_payload = (task_result.payload if task_result and task_result.ok else None) or {}

    # 1) 商品事实：只来自业务服务读取，绝不用知识片段补位。
    missing_records = list(readiness_payload.get("missing_price_records") or [])
    price_rule_view = _rule_view(listing_prices.PRICE_REQUIRED_RULE)
    readiness_missing = list(readiness_payload.get("missing") or [])
    listing_missing = any(
        str(item.get("missing")) == MISSING_LISTING for item in readiness_missing
    )
    readiness_ok = (
        readiness is not None and readiness.ok and not listing_missing
    )
    if not readiness_ok:
        gaps.append(
            _gap(
                PRODUCT_FACT_MISSING_CODE,
                MISSING_PRICE_RECORDS,
                "本次没有读到变体售价记录；缺的是真实商品事实，不能用知识片段代替。",
                statement_id="product-price-records",
            )
        )
    elif missing_records:
        labels = [str(item.get("label") or item.get("sku_id")) for item in missing_records]
        statements.append(
            _statement(
                statement_id="product-price-records",
                kind=KIND_PRODUCT_FACT,
                source_type=SOURCE_BUSINESS_SERVICE,
                text=(
                    "业务服务记录显示，以下变体没有人工确认的有效美元售价："
                    + "、".join(labels)
                    + "。"
                ),
                blocking=True,
                supported=True,
                basis={
                    "tool": TOOL_GENERATION_READINESS,
                    "listing_id": readiness_payload.get("listing_id"),
                    "listing_revision": readiness_payload.get("listing_revision"),
                    "records": missing_records,
                    "affected_sku_ids": list(readiness_payload.get("affected_sku_ids") or []),
                },
            )
        )
        blocking.append(
            _blocking_item(
                rule=listing_prices.PRICE_REQUIRED_RULE,
                rule_view=price_rule_view,
                affected_sku_ids=list(readiness_payload.get("affected_sku_ids") or []),
                affected_labels=labels,
                reason="PRICE_MISSING",
                origin=TOOL_GENERATION_READINESS,
            )
        )
        manual_entries.append(_manual_entry("update_price"))
    else:
        statements.append(
            _statement(
                statement_id="product-price-records",
                kind=KIND_PRODUCT_FACT,
                source_type=SOURCE_BUSINESS_SERVICE,
                text="业务服务记录显示，在册变体都有人工确认的有效美元售价。",
                blocking=False,
                supported=True,
                basis={
                    "tool": TOOL_GENERATION_READINESS,
                    "listing_id": readiness_payload.get("listing_id"),
                    "records": list(readiness_payload.get("price_records") or []),
                },
            )
        )

    # 2) 平台行为：必须有可定位出处；缺出处就点名，不凭印象说明平台行为。
    platform_supported = False
    for claim in rules_payload.get("claims") or []:
        if str(claim.get("claim_id")) != "platform-price-default":
            continue
        if not claim.get("supported"):
            continue
        platform_supported = True
        evidence_entries = [
            item
            for item in (rules_payload.get("evidence") or [])
            if str(_as_dict(item).get("claim_id")) == "platform-price-default"
        ]
        statements.append(
            _statement(
                statement_id="platform-price-default",
                kind=KIND_PLATFORM_BEHAVIOR,
                source_type=SOURCE_PLATFORM_SNAPSHOT,
                text=PLATFORM_PRICE_STATEMENT,
                blocking=True,
                supported=True,
                basis={
                    "tool": TOOL_PLATFORM_RULES,
                    "source_type": SOURCE_PLATFORM_SNAPSHOT,
                    "citations": [_scrub(_as_dict(item)) for item in evidence_entries],
                },
            )
        )
    if not platform_supported:
        gaps.append(
            _gap(
                RULE_EVIDENCE_INSUFFICIENT_CODE,
                MISSING_PLATFORM_PRICE_SOURCE,
                "缺平台 Price 留空默认值的出处；不能把内部要求说成平台强制要求。",
                statement_id="platform-price-default",
            )
        )

    # 3) 企业规范：内部要求，来源类型永远是企业规范。
    enterprise_basis: dict[str, Any] = {
        "tool": TOOL_PLATFORM_RULES,
        "source_type": SOURCE_ENTERPRISE_SPEC,
        "rule_catalogue": price_rule_view,
        "citations": [],
    }
    for claim in rules_payload.get("claims") or []:
        if str(claim.get("claim_id")) != "enterprise-price-required":
            continue
        if not claim.get("supported"):
            continue
        enterprise_basis["citations"] = [
            _scrub(_as_dict(item))
            for item in (rules_payload.get("evidence") or [])
            if str(_as_dict(item).get("claim_id")) == "enterprise-price-required"
        ]
    statements.append(
        _statement(
            statement_id="enterprise-price-required",
            kind=KIND_ENTERPRISE_REQUIREMENT,
            source_type=SOURCE_ENTERPRISE_SPEC,
            text=(
                "企业规范 PRICE_REQUIRED（内部要求，来源："
                + (_clean(price_rule_view.get("source"), 200) or "企业规范")
                + "，版本："
                + (_clean(price_rule_view.get("version")) or "未知")
                + "）要求每个变体都有人工确认的有效美元售价；这是内部要求，不是平台强制要求。"
            ),
            blocking=True,
            supported=bool(price_rule_view),
            basis=enterprise_basis,
        )
    )
    if not price_rule_view:
        gaps.append(
            _gap(
                RULE_EVIDENCE_INSUFFICIENT_CODE,
                MISSING_ENTERPRISE_PRICE_SOURCE,
                "缺企业规范 PRICE_REQUIRED 的来源与版本记录。",
                statement_id="enterprise-price-required",
            )
        )

    # 4) 商品问题：阻断项与规则编号来自真实问题状态。
    issue_items = list(issues_payload.get("items") or [])
    for item in issue_items:
        if not item.get("blocking") or item.get("resolved"):
            continue
        rule = str(item.get("rule") or "")
        blocking.append(
            _blocking_item(
                rule=rule,
                rule_view=_rule_view(rule),
                affected_sku_ids=list(item.get("related_sku_ids") or []),
                affected_labels=list(item.get("related_sku_labels") or []),
                reason=str(item.get("code") or item.get("issue_reason") or ""),
                origin=TOOL_LIST_ISSUES,
            )
        )
    if issues_result is None or not issues_result.ok:
        gaps.append(
            _gap(
                PRODUCT_FACT_MISSING_CODE,
                MISSING_ISSUE_STATES,
                "本次没有读到商品问题状态；缺的是真实问题记录。",
            )
        )

    # 5) 任务状态：只读，不推进任何任务。
    if task_result is not None and task_payload:
        statements.append(
            _statement(
                statement_id="task-status",
                kind=KIND_TASK_STATE,
                source_type=SOURCE_BUSINESS_SERVICE,
                text=(
                    f"任务 {task_payload.get('task_id')} 当前状态为 "
                    f"{task_payload.get('status')}；{task_payload.get('next_step')}"
                ),
                blocking=False,
                supported=True,
                basis={"tool": TOOL_TASK_STATUS, "task": task_payload},
            )
        )
    elif task_result is not None and not task_result.ok:
        gaps.append(
            _gap(
                PRODUCT_FACT_MISSING_CODE,
                MISSING_TASK,
                "本次没有读到该任务的状态记录。",
            )
        )

    # 6) 证据：只给获准摘录与受控定位。
    evidence_entries = list(evidence_payload.get("evidence") or [])
    if evidence_result is not None and not evidence_result.ok:
        gaps.append(
            _gap(
                EVIDENCE_NOT_FOUND_CODE,
                MISSING_EVIDENCE,
                "本次没有可展示的获准摘录；缺的是商品证据，不能用知识片段代替。",
            )
        )

    gap_statement_ids = {str(item.get("statement_id") or "") for item in gaps}
    blocking_missing = bool(
        gap_statement_ids
        & {"product-price-records", "platform-price-default", "enterprise-price-required"}
    ) or any(item["blocking"] and not item["supported"] for item in statements)
    if blocking_missing:
        status = STATUS_REFUSED
    elif gaps:
        status = STATUS_PARTIAL
    else:
        status = STATUS_EXPLAINED

    supported_statements = [item for item in statements if item["supported"]]
    if status == STATUS_REFUSED:
        answer_text = REFUSAL_MESSAGE
        public_statements: list[dict[str, Any]] = []
    else:
        lines = [
            f"【{item['kind_label']}】{item['text']}（来源：{item['source_label']}）"
            for item in supported_statements
        ]
        answer_text = "".join(lines)
        if not blocking:
            answer_text = NO_BLOCKING_MESSAGE + answer_text
        if status == STATUS_PARTIAL:
            answer_text += PARTIAL_MESSAGE
        public_statements = statements

    seen_blocking: set[tuple[str, tuple[str, ...], str]] = set()
    unique_blocking: list[dict[str, Any]] = []
    for item in blocking:
        key = (
            str(item["rule"]),
            tuple(item.get("affected_sku_ids") or ()),
            str(item.get("reason") or ""),
        )
        if key in seen_blocking:
            continue
        seen_blocking.add(key)
        unique_blocking.append(item)
    blocking = unique_blocking

    return {
        "diagnosis_version": DIAGNOSIS_VERSION,
        "capability": CAPABILITY,
        "mode": MODE,
        "role": ASSISTANT_ROLE,
        "scope_id": scope_id,
        "question": question,
        "status": status,
        "answer_text": answer_text,
        "identity": identity,
        "statements": public_statements,
        "statement_kinds": list(VALID_STATEMENT_KINDS),
        "blocking": blocking,
        "blocking_count": len(blocking),
        "affected_sku_ids": sorted(
            {str(sku) for item in blocking for sku in item.get("affected_sku_ids") or []}
        ),
        "evidence": evidence_entries,
        "evidence_count": len(evidence_entries),
        "rule_snippets": list(rules_payload.get("snippets") or []),
        "rejected_citations": list(rules_payload.get("rejected_citations") or []),
        "ignored_document_instructions": list(
            rules_payload.get("ignored_document_instructions") or []
        ),
        "cards": cards,
        "tool_calls": tool_calls,
        "gaps": gaps,
        "manual_entries": manual_entries,
        "price_policy": PRICE_POLICY_NOTICE,
        "scope_notice": SCOPE_NOTICE,
        "writes": 0,
        "guarantees": _guarantees(),
    }


def tool_catalogue() -> list[dict[str, Any]]:
    """可查的只读工具面：名称、用途与允许的参数键。"""
    return [
        {
            "tool": name,
            "label": TOOL_LABELS.get(name, name),
            "read_only": True,
            "param_keys": sorted(PARAM_KEYS_BY_TOOL[name]),
        }
        for name in ALLOWED_TOOLS
    ]
