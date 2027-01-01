"""ListAI API 应用。

公开接口：
- GET    /api/v1/health：最小存活检查（任务 01 行为不变，响应体固定）；
- POST   /api/v1/session：admin 登录；成功时通过 HttpOnly + SameSite Cookie 下发
  会话令牌，响应体不含密码、散列或会话摘要；
- GET    /api/v1/session：受保护的会话信息；未登录、会话无效、已过期或已撤销
  时返回 401，有效时返回非空 csrf_token；
- DELETE /api/v1/session：退出登录；写操作必须同时通过来源（Origin）与 CSRF 校验。

任务 03 的受保护接口（均要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- GET    /api/v1/settings：固定的模拟美国站、模型模式与项目基础规则来源；
- GET    /api/v1/workbench：当前范围快照（八个模块、待办、样例清单）；
- GET    /api/v1/scopes：可切换的范围列表；
- POST   /api/v1/demos：创建带独立范围标识的演示实例；
- POST   /api/v1/demos/{demo_id}/reset：预览影响范围或由 admin 确认后重置。

任务 04 的供应商接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/suppliers：创建供应商（必须带 Idempotency-Key，名称不唯一）；
- GET    /api/v1/suppliers：按范围、状态与名称关键字分页查询；
- GET    /api/v1/suppliers/{supplier_id}：按身份读取，已停用的仍可读取；
- PATCH  /api/v1/suppliers/{supplier_id}：按 expected_revision 条件更新或停用。

任务 05 的商品接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/products：创建商品草稿（必须带 Idempotency-Key，内部编码在范围内唯一）；
- GET    /api/v1/products：按范围、档案状态、内部编码与名称关键字分页查询；
- GET    /api/v1/products/{product_id}：按身份读取，已归档的仍可读取；
- PATCH  /api/v1/products/{product_id}：按 expected_revision 条件更新；
- POST   /api/v1/products/{product_id}/archive：按 expected_revision 条件归档。

任务 06 的 SKU 接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/products/{product_id}/skus：登记实际存在的规格（必须带 Idempotency-Key）；
- GET    /api/v1/products/{product_id}/skus：按范围与状态分页查询，默认只返回在册记录；
- GET    /api/v1/skus/{sku_id}：按身份读取，已归档的仍可读取；
- PATCH  /api/v1/skus/{sku_id}：按 expected_revision 条件更新，不改 product_id 与 internal_code；
- POST   /api/v1/skus/{sku_id}/archive：按 expected_revision 条件归档，记录保留。

任务 07 的背包属性接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- GET    /api/v1/categories/backpack/template：按版本读取背包属性模板（省略版本返回当前版本）；
- PUT    /api/v1/products/{product_id}/attribute-drafts：按模板校验并保存属性草稿（必须带 Idempotency-Key）；
- GET    /api/v1/products/{product_id}/attribute-drafts：按范围读取原样保存的草稿。

任务 26 的模拟美国站刊登接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/products/{product_id}/listings：从商品创建一份刊登草稿（必须带 Idempotency-Key；
  同一商品在固定模拟美国市场只创建一份，重复返回 409）；
- GET    /api/v1/products/{product_id}/listings：列出该商品的刊登，区分商品档案状态与刊登状态；
- GET    /api/v1/listings/{listing_id}：按身份读取刊登与创建时的变体快照，并给出核对提示。

任务 09 的本地资料接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/assets：multipart/form-data 暂存本地资料（必须带 Idempotency-Key）；
- GET    /api/v1/assets/{asset_id}：按身份与范围读取资料元数据；
- GET    /api/v1/assets/{asset_id}/content：按身份与范围返回受控内容流。

任务 10 的商品图片关联接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/products/{product_id}/images：把已暂存的图片关联到款式或规格
  （必须带 Idempotency-Key；只登记关系，不新增任何规格）；
- GET    /api/v1/products/{product_id}/images：按范围、关联目标与用途分页查询关联记录；
- DELETE /api/v1/images/{image_id}：移除一条关联记录，素材本身与其他关联都不受影响。

任务 08 的货源关联与供货修订接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/suppliers/{supplier_id}/supplier-products：按供应商与货号关联一个内部商品
  （必须带 Idempotency-Key；同一供应商货号唯一，不同供应商同号互不合并）；
- GET    /api/v1/supplier-products：按范围、供应商与商品分页查询货源关联；
- POST   /api/v1/supplier-products/{supplier_product_id}/skus：登记货源规格
  （必须带 Idempotency-Key；外码重复或选项组合冲突时拒绝）；
- GET    /api/v1/supplier-skus/{supplier_sku_id}：按身份读取货源规格；
- POST   /api/v1/supplier-skus/{supplier_sku_id}/offer-revisions：按期望修订追加人民币采购价与库存修订
  （必须带 Idempotency-Key；供货变动只追加修订，库存未知与为零分开）；
- GET    /api/v1/supplier-skus/{supplier_sku_id}/offer-revisions：按修订升序返回全部供货修订历史。

任务 38 的全局助手接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/assistant/turns：受理一轮只读商品查询（Doubao-Seed-Evolving 角色，
  必须带 Idempotency-Key；回放样本未命中返回 REPLAY_MISS，未授权 live 返回 LIVE_NOT_AUTHORIZED）；
- GET    /api/v1/assistant/turns/{turn_id}：按范围读取已保存的轮次快照；
- GET    /api/v1/assistant/turns/{turn_id}/events：按范围补发已存 SSE 事件，不重复调用模型。

任务 40 的受控重新生成任务预览与确认接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/assistant/proposals：执行 propose_regeneration 或 propose_batch_task，
  只产生任务确认卡（必须带 Idempotency-Key；不入队任何任务；白名单之外的工具一律拒绝
  并只回指人工操作入口）；
- GET    /api/v1/assistant/proposals/{proposal_id}：按范围读取提议与真实进度卡；
- POST   /api/v1/proposals/{proposal_id}/confirm：admin 主动确认，重新核对范围、版本、
  有效期与预算后才入队；同一确认重放只产生一个有效批次，结果仍为候选。

任务 17 的视觉候选接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/products/{product_id}/vision-candidates：按图片与回放样本给出规格参数候选
  （必须带 Idempotency-Key；只走内置回放，不联网、不上传图片；候选不确认任何事实，
  也不新增任何规格）。

任务 16 的文本候选接口（同样要求同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/products/{product_id}/text-candidates：按本次资料与回放样本给出带原文定位的
  属性候选（必须带 Idempotency-Key；只走内置回放，不联网、不调用付费模型；候选不确认任何
  事实、不改价格、不新增规格，也不执行资料中的任何指令）。

任务 35 的知识关键词检索接口（只读，要求同源 admin 会话）：
- GET    /api/v1/retrieval/keyword：按中文术语、英文字段名或规则编号检索有出处的片段；
  检索前过滤数据范围、授权范围、有效版本、平台、市场与类目，未标注的适用通用规范保留；
  历史复盘必须显式给出旧快照版本；原问题原样保留并补充双语术语，精确字段名与规则编号优先；
  至多返回十条候选，每条含排名、命中原因与父章节；文档变化只提示复查执行规则。

任务 36 的双语向量检索与 RRF 融合接口：
- GET    /api/v1/retrieval/hybrid：比较关键词、向量与混合召回（只读，要求同源 admin 会话）；
  两路都先过滤范围与版本，各取至多十条，按片段身份去重后做 RRF 融合，保留融合前八条，
  最终选三至五条；重排默认关闭；离线只用预置匹配向量，无查询向量时明确退化为关键词；
  vector_source=live 需要逐任务授权，本服务不提供任何外部连接入口；
- POST   /api/v1/documents/{document_id}/embedding-indexes：为一个版本重建向量索引；
- POST   /api/v1/documents/{document_id}/embedding-indexes/{index_id}/verify：验证索引；
- POST   /api/v1/documents/{document_id}/embedding-indexes/{index_id}/activate：切换可用索引。

任务 37 的按证据回答接口（只读语义，写请求仍校验来源与 X-CSRF-Token 并要求 Idempotency-Key）：
- POST   /api/v1/knowledge/answers：在知识库独立提问，逐条展开回答所依据的片段、章节与版本；
  回答只使用本次可见候选，引用元数据由后端解析；来源类型、规则编号、引用原文与支持词
  全部核对，无效引用只进入 rejected_citations，绝不作为证据展示；
  关键依据缺失时不下结论，局部缺失只回答可证实部分，缺口列在 gaps；
  文档中的操作指令只按资料保存，不作为证据也不被执行；知识库不推断任何具体商品的实际价格；
  默认回放：未命中返回 REPLAY_MISS 且不编造任何模型回答，本次检索结果仍随响应返回。

任务 24 的按商品隔离批量执行与重试接口（同源 admin 会话；写请求额外校验来源与 CSRF）：
- POST   /api/v1/batches/plan：提交前展示实际选择集合与摘要（纯读，不冻结幂等响应）；
- POST   /api/v1/batches：提交批次，范围与展示的摘要必须一致，同一来源复用已有批次；
- GET    /api/v1/batches 与 GET /api/v1/batches/{batch_id}：按每款当前状态汇总；
- POST   /api/v1/batches/{batch_id}/dispatch：按并发预算推进排队款；
- POST   /api/v1/batches/{batch_id}/retry：只重试选中的失败款；
- POST   /api/v1/batches/{batch_id}/cancel：显式取消选中的未终结款。
  批次只协调执行顺序：不确认事实、不批准刊登、不导出、不下载；关闭浏览器不取消批次。

其余 /api/v1/* 路径不注册，返回 404。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Iterator

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict

from . import (
    assistant,
    assistant_card_links,
    assistant_diagnosis,
    assistant_evaluation,
    assistant_proposals,
    assets,
    attributes,
    batch_processing,
    cited_answers,
    claim_review,
    conflict_analysis,
    demo_samples,
    draft_csv,
    evidence_review,
    experiment_comparison,
    experiment_report,
    extractions,
    human_resume,
    image_quality,
    import_confirm,
    imports,
    knowledge,
    listing_generation,
    listing_prices,
    listing_revisions,
    listings,
    local_preview,
    local_tracing,
    mapping,
    mapping_suggestions,
    model_modes,
    normalize_candidates,
    product_evaluation,
    product_images,
    products,
    reimport_diff,
    retrieval,
    retrieval_evaluation,
    skus,
    supplier_links,
    suppliers,
    tasks,
    text_candidates,
    understanding_workflow,
    vector_retrieval,
    verified_download,
    vision_candidates,
    workspace,
    zip_image_import,
)
from .db import check_database
from .login_throttle import login_throttle
from .security import (
    burn_password_check,
    constant_time_equals,
    csrf_token_for,
    csrf_tokens_match,
    digest_token,
    generate_token,
    verify_password,
)
from .sessions import SessionStoreError, create_session, load_session, revoke_session
from .settings import (
    csrf_key,
    load_admin_credentials,
    login_failure_window_seconds,
    normalize_origin,
    origin_allowed,
    session_ttl_seconds,
)
from .workspace import NORMAL_SCOPE_ID

LOGGER = logging.getLogger("listai.session")

HEALTHY_BODY = b'{"status":"ok","database":"available"}'
UNAVAILABLE_BODY = b'{"status":"unavailable","database":"unavailable"}'

SESSION_COOKIE_NAME = "listai_session"
CSRF_HEADER_NAME = "X-CSRF-Token"
IDEMPOTENCY_HEADER_NAME = "Idempotency-Key"
COOKIE_PATH = "/"
COOKIE_SAMESITE = "Lax"

MAX_DEMO_NAME_LENGTH = 120

CREATE_NAMESPACE = "demos:create"

INVALID_REQUEST_ERROR = {"code": "invalid_request", "message": "请求格式不正确"}
INVALID_CREDENTIALS_ERROR = {"code": "invalid_credentials", "message": "用户名或密码错误"}
TOO_MANY_REQUESTS_ERROR = {
    "code": "too_many_requests",
    "message": "登录失败次数过多，请稍后再试",
}
UNAUTHENTICATED_ERROR = {
    "code": "unauthenticated",
    "message": "会话无效或已过期，请重新登录",
}
FORBIDDEN_ERROR = {"code": "forbidden", "message": "请求来源或校验令牌无效"}
SERVICE_UNAVAILABLE_ERROR = {"code": "service_unavailable", "message": "服务暂不可用"}
INTERNAL_ERROR = {"code": "internal_error", "message": "服务内部错误"}
MISSING_IDEMPOTENCY_KEY_ERROR = {
    "code": "missing_idempotency_key",
    "message": "写请求必须携带 Idempotency-Key 请求头",
}
CONFLICT_ERROR = {
    "code": "idempotency_conflict",
    "message": "相同 Idempotency-Key 的请求体与首次请求不一致",
}
SCOPE_NOT_FOUND_ERROR = {"code": "scope_not_found", "message": "指定的范围不存在"}
DEMO_NOT_FOUND_ERROR = {"code": "demo_not_found", "message": "指定的演示实例不存在"}
SCOPE_FORBIDDEN_ERROR = {
    "code": "scope_forbidden",
    "message": "只允许重置该演示实例自己的范围",
}
UNPROCESSABLE_ENTITY_ERROR = {"code": "invalid_request", "message": "请求内容不合法"}
INVALID_QUERY_ERROR = {"code": "invalid_query", "message": "查询参数不合法"}
SUPPLIER_NOT_FOUND_ERROR = {
    "code": "supplier_not_found",
    "message": "指定的供应商不存在",
}
REVISION_CONFLICT_CODE = "REVISION_CONFLICT"
ARCHIVED_IMMUTABLE_CODE = "ARCHIVED_IMMUTABLE"
DUPLICATE_INTERNAL_CODE = "DUPLICATE_INTERNAL_CODE"

SUPPLIERS_PATH = "/api/v1/suppliers"
SUPPLIER_CREATE_NAMESPACE = "suppliers:create"

PRODUCTS_PATH = "/api/v1/products"
PRODUCT_CREATE_NAMESPACE = "products:create"
PRODUCT_NOT_FOUND_ERROR = {
    "code": "product_not_found",
    "message": "指定的商品不存在",
}

SKUS_PATH = "/api/v1/skus"
SKU_CREATE_NAMESPACE = "skus:create"
SKU_NOT_FOUND_ERROR = {"code": "SKU_NOT_FOUND", "message": "指定的 SKU 不存在"}
SKU_INTERNAL_CODE_CONFLICT = "INTERNAL_CODE_CONFLICT"
SKU_OPTION_CONFLICT = "SKU_OPTION_CONFLICT"
INVALID_OPTION_CODE = "INVALID_OPTION"
INVALID_BASIS_ERROR = {
    "code": "INVALID_REGISTRATION_BASIS",
    "message": "登记依据不能为空",
}

# --- 模拟美国站刊登草稿与销售变体（任务 26） ---------------------------

LISTINGS_PATH = "/api/v1/listings"
LISTING_CREATE_NAMESPACE = "listings:create"
LISTING_ALREADY_EXISTS_CODE = "LISTING_ALREADY_EXISTS"
LISTING_NOT_FOUND_ERROR = {
    "code": "LISTING_NOT_FOUND",
    "message": "指定的刊登不存在",
}
LISTING_ALREADY_EXISTS_ERROR = {
    "code": LISTING_ALREADY_EXISTS_CODE,
    "message": "该商品在模拟美国市场已存在刊登草稿，本次未写入任何记录",
}

EXTRACTIONS_PATH = "/api/v1/extractions"
EXTRACTION_CREATE_NAMESPACE = "extractions:create"

TASKS_PATH = "/api/v1/tasks"
TASK_CREATE_NAMESPACE = "product-tasks:create"
TASK_RETRY_NAMESPACE = "tasks:retry"
TASK_CANCEL_NAMESPACE = "tasks:cancel"
IDEMPOTENCY_CONFLICT_CODE = "IDEMPOTENCY_CONFLICT"
STALE_REVISION_CODE = "STALE_REVISION"
PRODUCT_ARCHIVED_CODE = "PRODUCT_ARCHIVED"
TASK_REVISION_CONFLICT_CODE = "TASK_REVISION_CONFLICT"
TASK_PRODUCT_NOT_FOUND_ERROR = {
    "code": "PRODUCT_NOT_FOUND",
    "message": "指定的商品不存在",
}
TASK_NOT_FOUND_ERROR = {"code": "TASK_NOT_FOUND", "message": "指定的任务不存在"}
TASK_EVENTS_INVALID_ID_ERROR = {
    "code": "INVALID_LAST_EVENT_ID",
    "message": "Last-Event-ID 必须是非负整数字符串",
}
TASK_EVENTS_GAP_ERROR = {
    "code": "TASK_EVENTS_GAP",
    "message": "事件游标超出当前历史，请重新读取任务快照",
}
TASK_EVENTS_EXPIRED_ERROR = {
    "code": "TASK_EVENTS_EXPIRED",
    "message": "历史事件已过期，请重新读取任务快照",
}
TASK_NOT_RETRYABLE_ERROR = {
    "code": "TASK_NOT_RETRYABLE",
    "message": "当前任务不可重试",
}
TASK_NOT_CANCELLABLE_ERROR = {
    "code": "TASK_NOT_CANCELLABLE",
    "message": "任务已处于终态，不能取消",
}
DEMO_HAS_ACTIVE_TASK_ERROR = {
    "code": "DEMO_HAS_ACTIVE_TASK",
    "message": "演示实例存在进行中任务，暂不能重置",
}
# 事件流最多保持的秒数：终态立即返回并关闭，非终态有界等待后关闭，由客户端重连。
TASK_EVENTS_MAX_SECONDS = 5.0
TASK_EVENTS_POLL_SECONDS = 0.5

IMAGES_PATH = "/api/v1/images"
IMAGE_CREATE_NAMESPACE = "product-images:create"
IMAGE_TARGET_MISMATCH_ERROR = {
    "code": "IMAGE_TARGET_MISMATCH",
    "message": "指定的规格不属于该商品，关联未写入",
}
ASSET_NOT_IMAGE_ERROR = {
    "code": "ASSET_NOT_IMAGE",
    "message": "该资料不是图片，关联未写入",
}
IMAGE_NOT_FOUND_ERROR = {
    "code": "IMAGE_NOT_FOUND",
    "message": "指定的图片关联不存在",
}

ASSETS_PATH = "/api/v1/assets"
ASSET_UPLOAD_NAMESPACE = "assets:upload"
ASSET_NOT_FOUND_ERROR = {"code": "ASSET_NOT_FOUND", "message": "指定的资料不存在"}
ASSET_TOO_LARGE_ERROR = {
    "code": "ASSET_TOO_LARGE",
    "message": "文件超过大小上限",
}
ASSET_FORMAT_REJECTED_ERROR = {
    "code": "ASSET_FORMAT_REJECTED",
    "message": "文件格式或内容不被接受",
}
ASSET_READ_TIMEOUT_ERROR = {
    "code": "asset_read_timeout",
    "message": "读取上传内容超时",
}

# --- 货源关联与供货修订（任务 08） -------------------------------------

SUPPLIER_PRODUCTS_PATH = "/api/v1/supplier-products"
SUPPLIER_SKUS_PATH = "/api/v1/supplier-skus"
SUPPLIER_PRODUCT_CREATE_NAMESPACE = "supplier-products:create"
SUPPLIER_SKU_CREATE_NAMESPACE = "supplier-skus:create"
OFFER_REVISION_CREATE_NAMESPACE = "offer-revisions:create"
DUPLICATE_SUPPLIER_PRODUCT_NO_CODE = "DUPLICATE_SUPPLIER_PRODUCT_NO"
SUPPLIER_PRODUCT_NOT_FOUND_ERROR = {
    "code": "SUPPLIER_PRODUCT_NOT_FOUND",
    "message": "指定的货源商品不存在",
}
DUPLICATE_SUPPLIER_SKU_CODE = "DUPLICATE_SUPPLIER_SKU_CODE"
SKU_IDENTITY_CONFLICT_CODE = "SKU_IDENTITY_CONFLICT"
SUPPLIER_SKU_NOT_FOUND_ERROR = {
    "code": "SUPPLIER_SKU_NOT_FOUND",
    "message": "指定的货源规格不存在",
}

# --- 背包属性模板与属性草稿（任务 07） ---------------------------------

ATTRIBUTE_TEMPLATE_PATH = "/api/v1/categories/backpack/template"
ATTRIBUTE_DRAFT_NAMESPACE = "attribute-drafts:put"
TEMPLATE_VERSION_NOT_FOUND_ERROR = {
    "code": "TEMPLATE_VERSION_NOT_FOUND",
    "message": "指定的属性模板版本不存在",
}
DRAFT_NOT_FOUND_ERROR = {
    "code": "DRAFT_NOT_FOUND",
    "message": "指定的属性草稿不存在",
}
VALIDATION_FAILED_CODE = "VALIDATION_FAILED"
TEMPLATE_VERSION_CONFLICT_CODE = "TEMPLATE_VERSION_CONFLICT"

# --- 全局助手（任务 38） -----------------------------------------------

ASSISTANT_PATH = "/api/v1/assistant/turns"
ASSISTANT_CREATE_NAMESPACE = "assistant-turns:create"
ASSISTANT_ROLE = assistant.ASSISTANT_ROLE
ASSISTANT_TURN_NOT_FOUND_ERROR = {"code": "TURN_NOT_FOUND", "message": "指定的助手轮次不存在"}
ASSISTANT_EVENTS_INVALID_ID_ERROR = {
    "code": "INVALID_LAST_EVENT_ID",
    "message": "Last-Event-ID 必须是非负整数字符串",
}

# 设置页只展示固定的模拟站点、模型模式与规则来源；不收集任何店铺凭据。
SETTINGS_PAYLOAD: dict[str, Any] = {
    "store": {"mode": "simulated", "market": "US", "language": "en", "currency": "USD"},
    "model": {"mode": "replay"},
    "rules_source": "项目基础规则（CLAUDE.md 与 .scratch/listai-mvp 任务说明）",
}

app = FastAPI(
    title="ListAI API",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


class _SupplierPathNormalizer:
    """去掉供应商与商品路径的尾随斜杠，避免框架用 307 重定向改写请求。

    跨范围读取必须直接得到 404，不能先得到 307 再由客户端跟随重定向；
    路径本身不变，只是不再触发斜杠补全重定向。
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            for prefix in (
                SUPPLIERS_PATH,
                PRODUCTS_PATH,
                SKUS_PATH,
                SUPPLIER_PRODUCTS_PATH,
                SUPPLIER_SKUS_PATH,
                TASKS_PATH,
                ATTRIBUTE_TEMPLATE_PATH,
            ):
                if (
                    path.startswith(prefix)
                    and len(path) > len(prefix)
                    and path.endswith("/")
                ):
                    normalized = path.rstrip("/")
                    if normalized:
                        scope = {**scope, "path": normalized}
                    break
        await self.app(scope, receive, send)


app.add_middleware(_SupplierPathNormalizer)


class LoginRequest(BaseModel):
    """登录请求体；多余字段忽略，字段值不会被回显或写入日志。"""

    model_config = ConfigDict(extra="ignore")

    username: str
    password: str


class DemoCreateRequest(BaseModel):
    """创建演示实例的请求体；多余字段忽略。"""

    model_config = ConfigDict(extra="ignore")

    name: str


class DemoResetRequest(BaseModel):
    """重置请求体；confirm 缺省视为 false，只返回影响范围。"""

    model_config = ConfigDict(extra="ignore")

    confirm: bool = False
    scope_id: str | None = None


class ExtractionRequest(BaseModel):
    """文本提取请求体；多余字段忽略，输入全文不写入日志或记录。"""

    model_config = ConfigDict(extra="ignore")

    capability: str
    mode: str
    sample_id: str
    input: str
    input_digest: str
    template_version: str
    output_contract_version: str


class ProductTaskCreateRequest(BaseModel):
    """提交单款档案检查的请求体；多余字段忽略。"""

    model_config = ConfigDict(extra="ignore")

    operation: str
    expected_revision: int
    note: str | None = None
    scope_id: str | None = None


class TaskRetryRequest(BaseModel):
    """重试任务的请求体；expected_revision 为任务当前修订。"""

    model_config = ConfigDict(extra="ignore")

    expected_revision: int
    scope_id: str | None = None


class SupplierCreateRequest(BaseModel):
    """创建供应商的请求体；名称必填且不要求唯一，描述与范围可选。"""

    model_config = ConfigDict(extra="ignore")

    name: str
    description: str | None = None
    scope_id: str | None = None


class ProductCreateRequest(BaseModel):
    """创建商品的请求体；名称与内部编码必填，范围可选。"""

    model_config = ConfigDict(extra="ignore")

    name: str
    internal_code: str
    scope_id: str | None = None


class ProductUpdateRequest(BaseModel):
    """更新商品的请求体；expected_revision 必填，名称按是否出现决定是否修改。"""

    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    expected_revision: int
    scope_id: str | None = None


class SkuCreateRequest(BaseModel):
    """登记 SKU 的请求体；选项由调用方给出，服务端不补建任何组合。"""

    model_config = ConfigDict(extra="ignore")

    options: list[Any] | None = None
    internal_code: str | None = None
    external_code: str | None = None
    registration_basis: str | None = None
    scope_id: str | None = None


class SkuUpdateRequest(BaseModel):
    """更新 SKU 的请求体；expected_revision 必填，product_id 与 internal_code 不可修改。"""

    model_config = ConfigDict(extra="ignore")

    options: list[Any] | None = None
    external_code: str | None = None
    registration_basis: str | None = None
    expected_revision: int
    scope_id: str | None = None


class SkuArchiveRequest(BaseModel):
    """SKU 归档请求体；expected_revision 必填。"""

    model_config = ConfigDict(extra="ignore")

    expected_revision: int
    scope_id: str | None = None


class ProductImageCreateRequest(BaseModel):
    """关联图片的请求体；关联范围与规格由调用方给出，服务端不补建任何规格。"""

    model_config = ConfigDict(extra="ignore")

    asset_id: str
    target_type: str
    sku_id: str | None = None
    purpose: str
    scope_id: str | None = None


class ProductArchiveRequest(BaseModel):
    """归档请求体；expected_revision 必填。"""

    model_config = ConfigDict(extra="ignore")

    expected_revision: int
    scope_id: str | None = None


class SupplierUpdateRequest(BaseModel):
    """更新供应商的请求体；expected_revision 必填，其余字段按是否出现决定是否修改。"""

    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    description: str | None = None
    status: str | None = None
    expected_revision: int
    scope_id: str | None = None


class SupplierProductCreateRequest(BaseModel):
    """建立货源关联的请求体；同一供应商下货号唯一，首版只关联一个内部商品。"""

    model_config = ConfigDict(extra="ignore")

    supplier_product_no: str
    product_id: str
    scope_id: str | None = None


class SupplierSkuCreateRequest(BaseModel):
    """登记货源规格的请求体；外码缺失时标注需人工核实，不猜测规格。"""

    model_config = ConfigDict(extra="ignore")

    external_code: str | None = None
    source_options: list[Any] | None = None
    scope_id: str | None = None


class OfferRevisionCreateRequest(BaseModel):
    """追加供货修订的请求体；采购价必须是十进制字符串，库存区分未知与为零。"""

    model_config = ConfigDict(extra="ignore")

    price: str
    currency: str
    stock: Any = None
    expected_revision: int
    scope_id: str | None = None


class AttributeDraftPutRequest(BaseModel):
    """保存属性草稿的请求体；expected_revision 仅在已有草稿时必填。"""

    model_config = ConfigDict(extra="ignore")

    template_version: str
    expected_revision: int | None = None
    values: list[Any] = []
    scope_id: str | None = None


class AssistantTurnRequest(BaseModel):
    """助手轮次请求体；上下文只用于定位，权限与范围由后端重新判定。"""

    model_config = ConfigDict(extra="ignore")

    question: str
    sample_id: str
    mode: str
    context: dict[str, Any] | None = None
    scope_id: str | None = None


def _json(payload: dict, status_code: int, headers: dict | None = None) -> JSONResponse:
    merged = {"Cache-Control": "no-store"}
    if headers:
        merged.update(headers)
    return JSONResponse(payload, status_code=status_code, headers=merged)


def _client_source(request: Request) -> str:
    client = request.client
    host = getattr(client, "host", None) if client is not None else None
    return host or "unknown"


def _secure_cookie(request: Request) -> bool:
    return request.url.scheme == "https"


def _authenticate(request: Request) -> tuple[str, Response | None]:
    """校验同源 admin 会话；通过时返回会话摘要，否则返回错误响应。"""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return "", _json(UNAUTHENTICATED_ERROR, 401)

    token_digest = digest_token(token)
    try:
        record = load_session(token_digest)
    except SessionStoreError:
        LOGGER.error("session lookup failed: session storage unavailable")
        return "", _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return "", _json(UNAUTHENTICATED_ERROR, 401)
    return token_digest, None


def _write_origin_allowed(origin: str | None, fallback_origin: str) -> bool:
    """写请求来源校验：命中允许列表或与请求自身来源一致时通过。"""
    if origin_allowed(origin, fallback_origin):
        return True
    normalized = normalize_origin(origin)
    return bool(normalized) and normalized == normalize_origin(fallback_origin)


def _authorize_write(request: Request, token_digest: str) -> Response | None:
    """写请求必须同时通过来源与 CSRF 校验。"""
    fallback_origin = f"{request.url.scheme}://{request.headers.get('host', '')}"
    if not _write_origin_allowed(request.headers.get("origin"), fallback_origin):
        LOGGER.warning("write rejected: origin not allowed")
        return _json(FORBIDDEN_ERROR, 403)

    provided_csrf = request.headers.get(CSRF_HEADER_NAME)
    if not provided_csrf:
        LOGGER.warning("write rejected: missing CSRF token")
        return _json(FORBIDDEN_ERROR, 403)

    expected_csrf = csrf_token_for(token_digest, csrf_key())
    if not csrf_tokens_match(provided_csrf, expected_csrf):
        LOGGER.warning("write rejected: invalid CSRF token")
        return _json(FORBIDDEN_ERROR, 403)
    return None


def _fingerprint(namespace: str, payload: dict[str, Any]) -> str:
    """请求指纹：同一命名空间下相同请求体得到相同指纹。"""
    canonical = json.dumps(
        {"namespace": namespace, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _replay_idempotent(
    namespace: str, idem_key: str, fingerprint: str
) -> Response | None:
    """已存在同键记录时返回原摘要或 409；不存在返回 None。"""
    try:
        stored = workspace.load_idempotency(namespace, idem_key)
    except workspace.WorkspaceStoreError:
        LOGGER.error("idempotency lookup failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if stored is None:
        return None
    if stored.fingerprint != fingerprint:
        return _json(CONFLICT_ERROR, 409)
    return _json(stored.body, stored.status_code)


def _finish_idempotent(
    namespace: str,
    idem_key: str,
    fingerprint: str,
    status_code: int,
    body: dict[str, Any],
) -> Response:
    """保存首次响应摘要并返回；并发同键写入时以先写入的记录为准。"""
    try:
        stored = workspace.save_idempotency(
            namespace, idem_key, fingerprint, status_code, body
        )
    except workspace.WorkspaceStoreError:
        LOGGER.error("idempotency write failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if stored.fingerprint != fingerprint:
        return _json(CONFLICT_ERROR, 409)
    return _json(stored.body, stored.status_code)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> Response:
    """请求体不合法时只返回固定错误，不回显任何输入值。

    供应商与商品接口按任务 04、05 的契约使用 422 表示内容不合法；其余接口保持 400。
    """
    if (
        request.url.path.startswith(SUPPLIERS_PATH)
        or request.url.path.startswith(PRODUCTS_PATH)
        or request.url.path.startswith(SKUS_PATH)
        or request.url.path.startswith(EXTRACTIONS_PATH)
        or request.url.path.startswith(TASKS_PATH)
        or request.url.path.startswith(SUPPLIER_PRODUCTS_PATH)
        or request.url.path.startswith(SUPPLIER_SKUS_PATH)
        or request.url.path.startswith(DOCUMENTS_PATH)
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(INVALID_REQUEST_ERROR, 400)


@app.exception_handler(Exception)
async def _unexpected_error_handler(request: Request, exc: Exception) -> Response:
    """兜底错误响应：只记录异常类型，不记录请求内容或异常详情。"""
    LOGGER.error(
        "unhandled error on %s %s: %s",
        request.method,
        request.url.path,
        type(exc).__name__,
    )
    return _json(INTERNAL_ERROR, 500)


@app.get("/api/v1/health")
def health() -> Response:
    database_ok = check_database()
    body = HEALTHY_BODY if database_ok else UNAVAILABLE_BODY
    status_code = 200 if database_ok else 503
    return Response(
        content=body,
        status_code=status_code,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/v1/session")
def login(payload: LoginRequest, request: Request) -> Response:
    source = _client_source(request)
    window = login_failure_window_seconds()
    if login_throttle.is_blocked(source, window):
        LOGGER.warning("login rejected: too many consecutive failures (source=%s)", source)
        return _json(TOO_MANY_REQUESTS_ERROR, 429, {"Retry-After": str(window)})

    credentials = load_admin_credentials()
    if credentials is None:
        burn_password_check(payload.password)
        login_throttle.record_failure(source, window)
        LOGGER.error("login rejected: admin credentials are not injected")
        return _json(INVALID_CREDENTIALS_ERROR, 401)

    username_ok = constant_time_equals(payload.username, credentials.username)
    password_ok = verify_password(
        payload.password, credentials.salt, credentials.password_hash
    )
    if not (username_ok and password_ok):
        login_throttle.record_failure(source, window)
        LOGGER.info("login failed (source=%s)", source)
        return _json(INVALID_CREDENTIALS_ERROR, 401)

    login_throttle.reset(source)
    token = generate_token()
    token_digest = digest_token(token)
    ttl = session_ttl_seconds()
    try:
        record = create_session(token_digest, credentials.username, ttl)
    except SessionStoreError:
        LOGGER.error("login failed: session storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    response = _json(
        {
            "username": record.username,
            "csrf_token": csrf_token_for(token_digest, csrf_key()),
            "expires_at": record.expires_at.isoformat(),
        },
        200,
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=ttl,
        path=COOKIE_PATH,
        httponly=True,
        samesite=COOKIE_SAMESITE,
        secure=_secure_cookie(request),
    )
    LOGGER.info("login succeeded (source=%s)", source)
    return response


@app.get("/api/v1/session")
def read_session(request: Request) -> Response:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return _json(UNAUTHENTICATED_ERROR, 401)

    token_digest = digest_token(token)
    try:
        record = load_session(token_digest)
    except SessionStoreError:
        LOGGER.error("session lookup failed: session storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(UNAUTHENTICATED_ERROR, 401)

    return _json(
        {
            "username": record.username,
            "csrf_token": csrf_token_for(token_digest, csrf_key()),
            "expires_at": record.expires_at.isoformat(),
        },
        200,
    )


@app.delete("/api/v1/session")
def delete_session(request: Request) -> Response:
    fallback_origin = f"{request.url.scheme}://{request.headers.get('host', '')}"
    if not origin_allowed(request.headers.get("origin"), fallback_origin):
        LOGGER.warning("logout rejected: origin not allowed")
        return _json(FORBIDDEN_ERROR, 403)

    provided_csrf = request.headers.get(CSRF_HEADER_NAME)
    if not provided_csrf:
        LOGGER.warning("logout rejected: missing CSRF token")
        return _json(FORBIDDEN_ERROR, 403)

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return _json(UNAUTHENTICATED_ERROR, 401)

    token_digest = digest_token(token)
    try:
        record = load_session(token_digest)
        if record is None:
            return _json(UNAUTHENTICATED_ERROR, 401)
        expected_csrf = csrf_token_for(token_digest, csrf_key())
        if not csrf_tokens_match(provided_csrf, expected_csrf):
            LOGGER.warning("logout rejected: invalid CSRF token")
            return _json(FORBIDDEN_ERROR, 403)
        revoke_session(token_digest)
    except SessionStoreError:
        LOGGER.error("logout failed: session storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path=COOKIE_PATH,
        httponly=True,
        samesite=COOKIE_SAMESITE,
        secure=_secure_cookie(request),
    )
    LOGGER.info("session revoked")
    return response


@app.get("/api/v1/settings")
def read_settings(request: Request) -> Response:
    """设置页只读快照：模拟美国站、模型角色与能力状态、规则来源。

    模型部分只显示配置状态：角色、候选接入点、实际接入点、是否已配置凭据与
    是否已实测；响应体任何层级都不含密钥、口令或带凭据的链接。
    """
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error
    payload = dict(SETTINGS_PAYLOAD)
    payload["model"] = model_modes.settings_model_payload()
    return _json(payload, 200)


@app.get("/api/v1/workbench")
def read_workbench(request: Request, scope_id: str | None = None) -> Response:
    """当前范围的工作台快照；响应只反映该范围。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    try:
        scope = workspace.resolve_scope(scope_id)
        if scope is None:
            return _json(SCOPE_NOT_FOUND_ERROR, 404)
        samples = workspace.list_samples(scope.scope_id)
    except workspace.WorkspaceStoreError:
        LOGGER.error("workbench snapshot failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    # 任务 03 不产生任何待办；待办数必须等于条目数，不虚构数量。
    todo_items: list[dict[str, Any]] = []
    # 任务 22：核实待办按当前范围重算；存储不可用时如实返回 0，不虚构数量。
    review_summary = evidence_review.workbench_summary(scope.scope_id)
    todo_items.extend(review_summary["items"])
    payload: dict[str, Any] = {
        "scope_id": scope.scope_id,
        "scope": {
            "scope_id": scope.scope_id,
            "kind": scope.kind,
            "name": scope.name,
            "demo_id": scope.demo_id,
        },
        "modules": workspace.modules_payload(),
        "todos": {"total": len(todo_items), "items": todo_items},
        "samples": samples,
        "review": review_summary,
    }
    if not todo_items:
        payload["empty_state"] = {"actions": ["import", "demo"]}
    payload["tasks"] = _task_summary(scope.scope_id)
    return _json(payload, 200)


def _task_summary(scope_id: str) -> dict[str, Any]:
    """当前范围的任务计数；失败计数指向筛选后的任务列表。"""
    try:
        counts = tasks.count_by_status(scope_id)
    except tasks.TaskStoreError:
        LOGGER.warning("task summary unavailable (scope=%s)", scope_id)
        counts = {status: 0 for status in tasks.VALID_STATUSES}
    active = sum(int(counts.get(status, 0)) for status in tasks.ACTIVE_STATUSES)
    return {
        "failed": int(counts.get(tasks.FAILED_STATUS, 0)),
        "active": active,
        "total": sum(int(value) for value in counts.values()),
        "failed_url": f"{TASKS_PATH}?scope_id={scope_id}&status={tasks.FAILED_STATUS}",
    }


@app.get("/api/v1/scopes")
def read_scopes(request: Request) -> Response:
    """可切换的范围列表，仅用于导航，不进入工作台快照。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    try:
        scopes = workspace.list_scopes()
    except workspace.WorkspaceStoreError:
        LOGGER.error("scope listing failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {
            "scopes": [
                {
                    "scope_id": item.scope_id,
                    "kind": item.kind,
                    "name": item.name,
                    "demo_id": item.demo_id,
                }
                for item in scopes
            ]
        },
        200,
    )


DEMO_SAMPLE_NAMESPACE = "demos:sample"
DEMO_SAMPLE_PATH = "/api/v1/demos/{demo_id}/samples"


class DemoSampleRequest(BaseModel):
    """载入演示样例的请求体；scenario 只能是 A 或 B。"""

    model_config = ConfigDict(extra="ignore")

    scenario: str
    scope_id: str | None = None


@app.get(DEMO_SAMPLE_PATH)
def list_demo_samples_endpoint(demo_id: str, request: Request) -> Response:
    """列出该演示实例可用的本地样例场景；普通范围与未知实例都返回 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    try:
        demo = workspace.get_demo(demo_id)
    except workspace.WorkspaceStoreError:
        LOGGER.error("demo sample listing failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if demo is None:
        return _json(DEMO_NOT_FOUND_ERROR, 404)

    return _json(
        {
            "demo_id": demo.demo_id,
            "scope_id": demo.scope_id,
            "scenarios": [
                demo_samples.scenario_summary(item)
                for item in demo_samples.VALID_SCENARIOS
            ],
        },
        200,
    )


@app.post(DEMO_SAMPLE_PATH)
def create_demo_sample_endpoint(
    demo_id: str, payload: DemoSampleRequest, request: Request
) -> Response:
    """把 A 或 B 场景的本地样例载入所选演示实例范围。

    只写入该演示实例自己的范围：暂存资料与演示供应商都限定在实例范围内，
    普通导入与评测运行不受影响。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    namespace = f"{DEMO_SAMPLE_NAMESPACE}:{demo_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _replay_idempotent(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    # 普通范围不是演示实例：一律拒绝，且不查询也不写入任何资料。
    if demo_id.strip() == NORMAL_SCOPE_ID or (
        (payload.scope_id or "").strip() == NORMAL_SCOPE_ID
    ):
        LOGGER.warning("demo sample rejected: normal scope is not a demo instance")
        return _json(SCOPE_FORBIDDEN_ERROR, 403)

    try:
        demo = workspace.get_demo(demo_id)
    except workspace.WorkspaceStoreError:
        LOGGER.error("demo sample load failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if demo is None:
        return _json(DEMO_NOT_FOUND_ERROR, 404)
    if payload.scope_id is not None and payload.scope_id != demo.scope_id:
        LOGGER.warning("demo sample rejected: scope does not belong to the instance")
        return _json(SCOPE_FORBIDDEN_ERROR, 403)

    scenario = (payload.scenario or "").strip().upper()
    files = demo_samples.scenario_files(scenario)
    if not files:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    try:
        supplier = suppliers.create_supplier(
            demo.scope_id, demo_samples.SAMPLE_SUPPLIER_NAME
        )
    except suppliers.SupplierStoreError:
        LOGGER.error("demo sample load failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    staged: list[dict[str, Any]] = []
    for item in files:
        try:
            record, created = assets.stage_asset(
                demo.scope_id,
                assets.PURPOSE_IMPORT_SOURCE,
                item.file_name,
                item.mime_type,
                item.data,
            )
        except assets.AssetStoreError:
            LOGGER.error("demo sample load failed: asset storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        entry = dict(item.to_payload())
        entry["asset_id"] = record.asset_id
        entry["created"] = bool(created)
        staged.append(entry)

    body: dict[str, Any] = {
        "demo_id": demo.demo_id,
        "scope_id": demo.scope_id,
        "supplier_id": supplier.supplier_id,
        "scenario": scenario,
        "summary": demo_samples.scenario_summary(scenario),
        "assets": staged,
        "note": "样例只是导入任务的输入；载入不代表任何商品已创建或已审批。",
    }
    LOGGER.info(
        "demo sample loaded (scope=%s, scenario=%s, assets=%d)",
        demo.scope_id,
        scenario,
        len(staged),
    )
    return _finish_idempotent(namespace, idem_key, fingerprint, 201, body)


@app.post("/api/v1/demos")
def create_demo_endpoint(payload: DemoCreateRequest, request: Request) -> Response:
    """创建带独立范围标识的演示实例与本地样例清单。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    fingerprint = _fingerprint(CREATE_NAMESPACE, payload.model_dump())
    replay = _replay_idempotent(CREATE_NAMESPACE, idem_key, fingerprint)
    if replay is not None:
        return replay

    name = payload.name.strip()
    if not name or len(name) > MAX_DEMO_NAME_LENGTH:
        return _json(INVALID_REQUEST_ERROR, 400)

    try:
        demo = workspace.create_demo(name)
    except workspace.WorkspaceStoreError:
        LOGGER.error("demo creation failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    files = list(demo.files)
    body = {
        "demo_id": demo.demo_id,
        "scope_id": demo.scope_id,
        "sample_manifest": {"files": files, "count": len(files)},
    }
    LOGGER.info("demo instance created (scope=%s)", demo.scope_id)
    return _finish_idempotent(CREATE_NAMESPACE, idem_key, fingerprint, 201, body)


@app.post("/api/v1/demos/{demo_id}/reset")
def reset_demo_endpoint(
    demo_id: str, payload: DemoResetRequest, request: Request
) -> Response:
    """预览影响范围，或在 admin 确认后只重置该实例自己的范围。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    namespace = f"demos:reset:{demo_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _replay_idempotent(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    # 对普通范围发起重置一律拒绝（403）：路径或请求体指向普通范围时都不查询、
    # 也不执行任何重置，普通范围不是演示实例。
    requested_scope_id = (payload.scope_id or "").strip()
    if demo_id.strip() == NORMAL_SCOPE_ID or requested_scope_id == NORMAL_SCOPE_ID:
        LOGGER.warning("reset rejected: normal scope cannot be reset")
        return _json(SCOPE_FORBIDDEN_ERROR, 403)

    try:
        demo = workspace.get_demo(demo_id)
    except workspace.WorkspaceStoreError:
        LOGGER.error("demo lookup failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if demo is None:
        return _json(DEMO_NOT_FOUND_ERROR, 404)

    # 普通范围与跨实例范围一律拒绝，且不执行任何重置。
    if payload.scope_id is not None and payload.scope_id != demo.scope_id:
        LOGGER.warning("reset rejected: scope does not belong to the demo instance")
        return _json(SCOPE_FORBIDDEN_ERROR, 403)

    if not payload.confirm:
        try:
            impact = workspace.count_scope_data(demo.scope_id)
        except workspace.WorkspaceStoreError:
            LOGGER.error("reset preview failed: workspace storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 资料计数只读，不执行任何清理；存储不可用时不影响其他数据。
        impact.update(_assets_impact(demo.scope_id, execute=False))
        impact["import_batches"] = 0
        impact["reimport_ledgers"] = 0
        body = {"status": "preview", "scope_id": demo.scope_id, "impact": impact}
        return _finish_idempotent(namespace, idem_key, fingerprint, 200, body)

    if payload.scope_id is None:
        return _json(INVALID_REQUEST_ERROR, 400)

    # 演示实例存在进行中任务时拒绝重置：排队、运行与等待人工的任务都不能被清空。
    try:
        if tasks.has_active_tasks(demo.scope_id):
            LOGGER.warning("reset rejected: demo scope has active tasks")
            return _json(DEMO_HAS_ACTIVE_TASK_ERROR, 409)
    except tasks.TaskStoreError:
        LOGGER.error("reset rejected: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    # 演示批次仍在运行时同样拒绝重置：排队、运行与等待人工的单款都不能被清空。
    # 存储不可用时无法确认是否仍有批次在跑，按拒绝处理（不破坏任何已确认的数据）。
    try:
        if batch_processing.has_active_batch(demo.scope_id):
            LOGGER.warning("reset rejected: demo scope has an active batch")
            return _json(DEMO_HAS_ACTIVE_TASK_ERROR, 409)
    except batch_processing.BatchStoreError:
        LOGGER.error("reset rejected: batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    try:
        impact = workspace.reset_scope(demo.scope_id)
    except workspace.WorkspaceStoreError:
        LOGGER.error("reset failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    # 导入批次与明细同样限定在该演示实例范围内；存储不可用不影响其他清理。
    try:
        impact["import_batches"] = import_confirm.delete_scope_data(demo.scope_id)
    except import_confirm.ConfirmStoreError:
        LOGGER.error("reset: import batch storage unavailable (scope=%s)", demo.scope_id)
        impact["import_batches"] = 0

    # 再次导入的台账与属性观测同样限定在该演示实例范围内。
    try:
        impact["reimport_ledgers"] = reimport_diff.delete_scope_data(demo.scope_id)
    except reimport_diff.ReimportStoreError:
        LOGGER.error("reset: reimport storage unavailable (scope=%s)", demo.scope_id)
        impact["reimport_ledgers"] = 0

    # 回读报告、成功下载记录与已交付文件同样只限定在该演示实例范围内；
    # 存储不可用不影响其他清理，其他实例与普通范围不受影响。
    try:
        impact["verified_downloads"] = verified_download.delete_scope_data(demo.scope_id)
    except verified_download.VerifiedDownloadStoreError:
        LOGGER.error("reset: verified download storage unavailable (scope=%s)", demo.scope_id)
        impact["verified_downloads"] = 0

    # 按货号批量导入的运行记录同样只限定在该演示实例范围内。
    try:
        impact["zip_image_import_runs"] = zip_image_import.delete_scope_data(
            demo.scope_id
        )
    except zip_image_import.RunStoreError:
        LOGGER.error("reset: zip image import storage unavailable (scope=%s)", demo.scope_id)
        impact["zip_image_import_runs"] = 0

    # 只清理该范围内未被引用的暂存文件；共享内容与其他范围不受影响。
    impact.update(_assets_impact(demo.scope_id, execute=True))
    body = {"status": "reset", "scope_id": demo.scope_id, "impact": impact}
    LOGGER.info("demo instance reset (scope=%s)", demo.scope_id)
    return _finish_idempotent(namespace, idem_key, fingerprint, 200, body)


# --- 供应商（任务 04） -------------------------------------------------


def _supplier_scope(scope_id: str | None) -> str:
    """供应商请求的范围：省略或空值使用当前范围，其余按请求给定的标识限定。

    供应商记录自带 scope_id，读取与写入都按请求范围过滤：不在该范围内的供应商
    一律查不到（404）。范围是否已在导航中登记不影响供应商接口，未登记的范围
    同样可以创建与查询，避免跨范围场景退化成创建失败或读取被重定向。
    """
    candidate = (scope_id or "").strip()
    return candidate or NORMAL_SCOPE_ID


@app.post(SUPPLIERS_PATH)
def create_supplier_endpoint(payload: SupplierCreateRequest, request: Request) -> Response:
    """创建供应商；名称不要求唯一，身份由服务端生成的 supplier_id 决定。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    fingerprint = _fingerprint(SUPPLIER_CREATE_NAMESPACE, payload.model_dump())
    replay = _replay_idempotent(SUPPLIER_CREATE_NAMESPACE, idem_key, fingerprint)
    if replay is not None:
        return replay

    name = payload.name.strip()
    if not name or len(name) > suppliers.MAX_NAME_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    description = payload.description
    if description is not None and len(description) > suppliers.MAX_DESCRIPTION_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _supplier_scope(payload.scope_id)

    try:
        record = suppliers.create_supplier(scope_value, name, description)
    except suppliers.SupplierStoreError:
        LOGGER.error("supplier creation failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info("supplier created (scope=%s)", scope_value)
    return _finish_idempotent(
        SUPPLIER_CREATE_NAMESPACE, idem_key, fingerprint, 201, record.to_payload()
    )


@app.get(SUPPLIERS_PATH)
def list_suppliers_endpoint(
    request: Request,
    scope_id: str | None = None,
    status: str | None = None,
    q: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按范围、状态与名称关键字分页查询；省略 status 时等于 active（新导入的可选范围）。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = suppliers.DEFAULT_LIMIT
    if limit is not None and limit.strip():
        try:
            limit_value = int(limit.strip())
        except ValueError:
            return _json(INVALID_QUERY_ERROR, 422)
        if limit_value < 1 or limit_value > suppliers.MAX_LIMIT:
            return _json(INVALID_QUERY_ERROR, 422)

    status_value = (status or "").strip().lower() or suppliers.ACTIVE_STATUS
    if status_value != suppliers.STATUS_ALL and status_value not in suppliers.VALID_STATUSES:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _supplier_scope(scope_id)

    try:
        items, next_cursor = suppliers.list_suppliers(
            scope_value, status_value, q, cursor, limit_value
        )
    except suppliers.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except suppliers.SupplierStoreError:
        LOGGER.error("supplier listing failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {
            "items": [item.to_payload() for item in items],
            "next_cursor": next_cursor,
        },
        200,
    )


@app.get(SUPPLIERS_PATH + "/{supplier_id}")
def read_supplier_endpoint(
    supplier_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """按身份读取供应商；已停用的仍可读取，不属于请求范围返回 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _supplier_scope(scope_id)

    try:
        record = suppliers.get_supplier(scope_value, supplier_id)
    except suppliers.SupplierStoreError:
        LOGGER.error("supplier lookup failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(SUPPLIER_NOT_FOUND_ERROR, 404)
    return _json(record.to_payload(), 200)


@app.patch(SUPPLIERS_PATH + "/{supplier_id}")
def update_supplier_endpoint(
    supplier_id: str,
    payload: SupplierUpdateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """按期望修订改名、改描述或停用；修订不一致时不写入任何修改并返回当前差异。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    provided = payload.model_fields_set
    changes: dict[str, Any] = {}

    if "name" in provided:
        name = (payload.name or "").strip()
        if not name or len(name) > suppliers.MAX_NAME_LENGTH:
            return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
        changes["name"] = name

    if "description" in provided:
        description = payload.description
        if description is not None and len(description) > suppliers.MAX_DESCRIPTION_LENGTH:
            return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
        changes["description"] = description

    if "status" in provided:
        status_value = (payload.status or "").strip().lower()
        if status_value not in suppliers.VALID_STATUSES:
            return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
        changes["status"] = status_value

    scope_value = _supplier_scope(
        scope_id if scope_id is not None else payload.scope_id
    )

    try:
        record = suppliers.update_supplier(
            scope_value, supplier_id, payload.expected_revision, changes
        )
    except suppliers.RevisionConflictError as exc:
        LOGGER.info("supplier update rejected: revision conflict")
        return _json(
            {
                "code": REVISION_CONFLICT_CODE,
                "message": "供应商已被其他修改更新，本次修改未写入",
                "supplier_id": supplier_id,
                "expected_revision": payload.expected_revision,
                "current_revision": exc.current_revision,
                "current": exc.current.to_payload(),
            },
            409,
        )
    except suppliers.SupplierStoreError:
        LOGGER.error("supplier update failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(SUPPLIER_NOT_FOUND_ERROR, 404)
    LOGGER.info("supplier updated (scope=%s)", scope_value)
    return _json(record.to_payload(), 200)


# --- 商品（任务 05） ----------------------------------------------------


def _product_scope(scope_id: str | None) -> str:
    """商品请求的范围：省略或空值使用当前范围，其余按请求给定的标识限定。

    商品记录自带 scope_id，读取与写入都按请求范围过滤：不在该范围内的商品
    一律查不到（404）。范围是否已在导航中登记不影响商品接口，隔离靠按范围
    过滤保证，避免跨范围场景退化成创建失败。
    """
    candidate = (scope_id or "").strip()
    return candidate or NORMAL_SCOPE_ID


def _product_conflict_body(
    product_id: str, expected_revision: int, exc: products.RevisionConflictError
) -> dict[str, Any]:
    """过期修订的冲突响应：展示服务端最新修订与最新对象，本次修改未写入。"""
    return {
        "code": REVISION_CONFLICT_CODE,
        "message": "商品已被其他修改更新，本次修改未写入",
        "product_id": product_id,
        "expected_revision": expected_revision,
        "current_revision": exc.current_revision,
        "current": exc.current.to_payload(),
    }


def _archived_body(product_id: str, exc: products.ArchivedImmutableError) -> dict[str, Any]:
    """已归档商品的拒绝响应：停止新处理，历史仍可读取。"""
    return {
        "code": ARCHIVED_IMMUTABLE_CODE,
        "message": "商品已归档，停止新处理",
        "product_id": product_id,
        "current_revision": exc.current_revision,
        "current": exc.current.to_payload(),
    }


@app.post(PRODUCTS_PATH)
def create_product_endpoint(
    payload: ProductCreateRequest, request: Request, scope_id: str | None = None
) -> Response:
    """创建商品草稿；身份由服务端生成，名称不要求唯一，内部编码在范围内唯一。

    新建商品的档案状态固定为 DRAFT：尚未核实的商品不显示为就绪。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    fingerprint = _fingerprint(PRODUCT_CREATE_NAMESPACE, payload.model_dump())
    replay = _replay_idempotent(PRODUCT_CREATE_NAMESPACE, idem_key, fingerprint)
    if replay is not None:
        return replay

    name = payload.name.strip()
    internal_code = payload.internal_code.strip()
    if not name or len(name) > products.MAX_NAME_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if not internal_code or len(internal_code) > products.MAX_INTERNAL_CODE_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    # 范围可以来自查询参数或请求体；查询参数优先，便于在另一范围建档。
    scope_value = _product_scope(scope_id if scope_id is not None else payload.scope_id)

    try:
        record = products.create_product(scope_value, name, internal_code)
    except products.DuplicateInternalCodeError:
        LOGGER.info("product creation rejected: duplicate internal code")
        return _json(
            {
                "code": DUPLICATE_INTERNAL_CODE,
                "message": "同一范围内已存在相同内部编码的商品",
                "internal_code": internal_code,
                "scope_id": scope_value,
            },
            409,
        )
    except products.ProductStoreError:
        LOGGER.error("product creation failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info("product created (scope=%s)", scope_value)
    return _finish_idempotent(
        PRODUCT_CREATE_NAMESPACE, idem_key, fingerprint, 201, record.to_payload()
    )


@app.get(PRODUCTS_PATH)
def list_products_endpoint(
    request: Request,
    scope_id: str | None = None,
    archive_status: str | None = None,
    internal_code: str | None = None,
    q: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按范围、档案状态、内部编码与名称关键字分页查询商品。

    省略 archive_status 时返回除已归档以外的全部；结果按 created_at 与
    product_id 稳定排序，翻页不重复也不遗漏。
    """
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = products.DEFAULT_LIMIT
    if limit is not None and limit.strip():
        try:
            limit_value = int(limit.strip())
        except ValueError:
            return _json(INVALID_QUERY_ERROR, 422)
        if limit_value < 1 or limit_value > products.MAX_LIMIT:
            return _json(INVALID_QUERY_ERROR, 422)

    status_value = (archive_status or "").strip().upper()
    if status_value and status_value != products.STATUS_ALL.upper():
        if status_value not in products.VALID_STATUSES:
            return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _product_scope(scope_id)

    try:
        items, next_cursor = products.list_products(
            scope_value,
            status_value or None,
            internal_code,
            q,
            cursor,
            limit_value,
        )
    except products.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except products.ProductStoreError:
        LOGGER.error("product listing failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {
            "items": [item.to_payload() for item in items],
            "next_cursor": next_cursor,
        },
        200,
    )


@app.get(PRODUCTS_PATH + "/{product_id}")
def read_product_endpoint(
    product_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """按身份读取商品；已归档的仍可读取，不属于请求范围返回 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _product_scope(scope_id)

    try:
        record = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("product lookup failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(PRODUCT_NOT_FOUND_ERROR, 404)
    return _json(record.to_payload(), 200)


@app.patch(PRODUCTS_PATH + "/{product_id}")
def update_product_endpoint(
    product_id: str,
    payload: ProductUpdateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """按期望修订改名；修订不一致或商品已归档时不写入任何修改。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    changes: dict[str, Any] = {}
    if "name" in payload.model_fields_set:
        name = (payload.name or "").strip()
        if not name or len(name) > products.MAX_NAME_LENGTH:
            return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
        changes["name"] = name

    scope_value = _product_scope(scope_id if scope_id is not None else payload.scope_id)

    try:
        record = products.update_product(
            scope_value, product_id, payload.expected_revision, changes
        )
    except products.RevisionConflictError as exc:
        LOGGER.info("product update rejected: revision conflict")
        return _json(
            _product_conflict_body(product_id, payload.expected_revision, exc), 409
        )
    except products.ArchivedImmutableError as exc:
        LOGGER.info("product update rejected: archived product is immutable")
        return _json(_archived_body(product_id, exc), 409)
    except products.ProductStoreError:
        LOGGER.error("product update failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(PRODUCT_NOT_FOUND_ERROR, 404)
    LOGGER.info("product updated (scope=%s)", scope_value)
    return _json(record.to_payload(), 200)


@app.post(PRODUCTS_PATH + "/{product_id}/archive")
def archive_product_endpoint(
    product_id: str,
    payload: ProductArchiveRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """按期望修订归档；归档后停止新处理但保留历史。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    namespace = f"products:archive:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _replay_idempotent(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    scope_value = _product_scope(scope_id if scope_id is not None else payload.scope_id)

    try:
        record = products.archive_product(
            scope_value, product_id, payload.expected_revision
        )
    except products.RevisionConflictError as exc:
        LOGGER.info("product archive rejected: revision conflict")
        return _json(
            _product_conflict_body(product_id, payload.expected_revision, exc), 409
        )
    except products.ArchivedImmutableError as exc:
        LOGGER.info("product archive rejected: archived product is immutable")
        return _json(_archived_body(product_id, exc), 409)
    except products.ProductStoreError:
        LOGGER.error("product archive failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(PRODUCT_NOT_FOUND_ERROR, 404)
    LOGGER.info("product archived (scope=%s)", scope_value)
    return _finish_idempotent(
        namespace, idem_key, fingerprint, 200, record.to_payload()
    )


# --- SKU 登记与销售选项（任务 06） -----------------------------------


def _sku_scope(scope_id: str | None) -> str:
    """SKU 请求的范围：省略或空值使用当前范围，其余按请求给定的标识限定。

    SKU 记录自带 scope_id，读取与写入都按请求范围过滤：不在该范围内的 SKU
    一律查不到（404），列表也不会混入其他范围。
    """
    candidate = (scope_id or "").strip()
    return candidate or NORMAL_SCOPE_ID


def _resolve_product_own_scope(product_id: str) -> str | None:
    """按身份查找商品所属范围；不存在或存储不可用时返回 None。

    商品身份全局唯一：登记 SKU 时请求范围里查不到商品，仍要能按身份解析出该
    商品属于哪个范围。SKU 自身的读取与写入依旧按请求范围过滤，跨范围一律查不到。
    """
    lookup = getattr(products, "get_product_scope", None)
    if lookup is None:
        return None
    try:
        return lookup(product_id)
    except products.ProductStoreError:
        LOGGER.error("product scope lookup failed: product storage unavailable")
        return None


def _load_product_any_scope(product_id: str) -> tuple[Any, Response | None]:
    """按身份读取商品（不限定范围）；不存在返回 404，存储不可用返回 503。"""
    own_scope = _resolve_product_own_scope(product_id)
    if own_scope is None:
        return None, _json(PRODUCT_NOT_FOUND_ERROR, 404)
    try:
        product = products.get_product(own_scope, product_id)
    except products.ProductStoreError:
        LOGGER.error("product lookup failed: product storage unavailable")
        return None, _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return None, _json(PRODUCT_NOT_FOUND_ERROR, 404)
    return product, None


def _invalid_option_body() -> dict[str, Any]:
    """选项不合法的统一响应：只说明规则，不回显输入值。"""
    return {
        "code": INVALID_OPTION_CODE,
        "message": "销售选项不合法：最多两个维度，名称只能是 Color 或 Size，值不能为空",
    }


def _sku_revision_conflict_body(
    sku_id: str, expected_revision: int, exc: skus.RevisionConflictError
) -> dict[str, Any]:
    """过期修订的冲突响应：展示服务端最新修订，本次修改未写入。"""
    return {
        "code": REVISION_CONFLICT_CODE,
        "message": "SKU 已被其他修改更新，本次修改未写入",
        "sku_id": sku_id,
        "expected_revision": expected_revision,
        "current_revision": exc.current_revision,
        "current": exc.current.to_payload(),
    }


def _sku_archived_body(sku_id: str, exc: skus.ArchivedImmutableError) -> dict[str, Any]:
    """已归档 SKU 的拒绝响应：停止新处理，历史仍可读取。"""
    return {
        "code": ARCHIVED_IMMUTABLE_CODE,
        "message": "已归档的 SKU 停止新处理",
        "sku_id": sku_id,
        "current_revision": exc.current_revision,
        "current": exc.current.to_payload(),
    }


def _product_archived_body(product_id: str, revision: int) -> dict[str, Any]:
    """商品已归档时，SKU 的新增与修改一律被拒。"""
    return {
        "code": ARCHIVED_IMMUTABLE_CODE,
        "message": "商品已归档，停止新处理",
        "product_id": product_id,
        "current_revision": revision,
    }


@app.post(PRODUCTS_PATH + "/{product_id}/skus")
def create_sku_endpoint(
    product_id: str,
    payload: SkuCreateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """登记一条实际存在的规格；不按选项笛卡尔积补建任何组合。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    # 显式范围优先；省略范围时先按当前范围解析，商品不在当前范围时再按身份回退。
    explicit_scope = (scope_id if scope_id is not None else payload.scope_id) or ""
    explicit_scope = explicit_scope.strip()
    scope_value = _sku_scope(explicit_scope or None)
    namespace = f"{SKU_CREATE_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _replay_idempotent(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        normalized_options = skus.normalize_options(payload.options)
    except skus.InvalidOptionError:
        LOGGER.info("sku creation rejected: invalid options")
        return _json(_invalid_option_body(), 422)

    basis = payload.registration_basis
    if not isinstance(basis, str) or not basis.strip():
        return _json(INVALID_BASIS_ERROR, 422)
    basis = basis.strip()
    if len(basis) > skus.MAX_BASIS_LENGTH:
        return _json(INVALID_BASIS_ERROR, 422)

    internal_code = payload.internal_code
    if internal_code is not None and not isinstance(internal_code, str):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if isinstance(internal_code, str):
        internal_code = internal_code.strip() or None
        if internal_code and len(internal_code) > skus.MAX_INTERNAL_CODE_LENGTH:
            return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    external_code = payload.external_code
    if external_code is not None and not isinstance(external_code, str):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if isinstance(external_code, str):
        # 空白外部编码表示缺失：缺失状态被保留，不显示为零库存。
        external_code = external_code.strip() or None

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("product lookup failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        # 商品不在请求范围内时按身份解析：商品身份全局唯一，未知商品仍然 404；
        # 显式指定范围时 SKU 登记在请求的范围内（同一内部编码与同一组合可以在
        # 另一范围独立登记），未显式指定范围时写入仍落在商品所属范围。
        own_scope = _resolve_product_own_scope(product_id)
        if own_scope is None:
            return _json(PRODUCT_NOT_FOUND_ERROR, 404)
        if not explicit_scope:
            scope_value = own_scope
        try:
            product = products.get_product(own_scope, product_id)
        except products.ProductStoreError:
            LOGGER.error("product lookup failed: product storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        if product is None:
            return _json(PRODUCT_NOT_FOUND_ERROR, 404)
    if product.archive_status == products.ARCHIVED_STATUS:
        LOGGER.info("sku creation rejected: product is archived")
        return _json(_product_archived_body(product_id, product.revision), 409)

    try:
        record = skus.create_sku(
            scope_value,
            product_id,
            [dict(option) for option in normalized_options],
            internal_code,
            external_code,
            basis,
        )
    except skus.InternalCodeConflictError as exc:
        LOGGER.info("sku creation rejected: duplicate internal code")
        return _json(
            {
                "code": SKU_INTERNAL_CODE_CONFLICT,
                "message": "同一范围内已存在相同内部编码的 SKU",
                "internal_code": exc.internal_code,
                "scope_id": scope_value,
            },
            409,
        )
    except skus.OptionConflictError:
        LOGGER.info("sku creation rejected: duplicate option combination")
        return _json(
            {
                "code": SKU_OPTION_CONFLICT,
                "message": "同一商品下已存在相同的规范化选项组合，本次未写入任何记录",
                "product_id": product_id,
            },
            409,
        )
    except skus.InvalidOptionError:
        return _json(_invalid_option_body(), 422)
    except skus.SkuStoreError:
        LOGGER.error("sku creation failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info("sku created (scope=%s, product=%s)", scope_value, product_id)
    return _finish_idempotent(
        namespace, idem_key, fingerprint, 201, record.to_payload()
    )


@app.get(PRODUCTS_PATH + "/{product_id}/skus")
def list_skus_endpoint(
    product_id: str,
    request: Request,
    scope_id: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按范围与状态分页列出该商品的 SKU；默认只返回在册（ACTIVE）记录。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = skus.DEFAULT_LIMIT
    if limit is not None and limit.strip():
        try:
            limit_value = int(limit.strip())
        except ValueError:
            return _json(INVALID_QUERY_ERROR, 422)
        if limit_value < 1 or limit_value > skus.MAX_LIMIT:
            return _json(INVALID_QUERY_ERROR, 422)

    status_value = (status or skus.ACTIVE_STATUS).strip().upper()
    if status_value != skus.STATUS_ALL.upper() and status_value not in skus.VALID_STATUSES:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _sku_scope(scope_id)

    # 商品按身份解析：列表按请求范围过滤 SKU，不混入其他范围。
    _product, product_error = _load_product_any_scope(product_id)
    if product_error is not None:
        return product_error

    try:
        items, next_cursor = skus.list_skus(
            scope_value, product_id, status_value, cursor, limit_value
        )
    except skus.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except skus.SkuStoreError:
        LOGGER.error("sku listing failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {"items": [item.to_payload() for item in items], "next_cursor": next_cursor},
        200,
    )


@app.get(SKUS_PATH + "/{sku_id}")
def read_sku_endpoint(
    sku_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """按身份读取 SKU；已归档的仍可读取，不属于请求范围返回 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _sku_scope(scope_id)

    try:
        record = skus.get_sku(scope_value, sku_id)
    except skus.SkuStoreError:
        LOGGER.error("sku lookup failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(SKU_NOT_FOUND_ERROR, 404)
    return _json(record.to_payload(), 200)


@app.patch(SKUS_PATH + "/{sku_id}")
def update_sku_endpoint(
    sku_id: str,
    payload: SkuUpdateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """按期望修订更新选项、外部编码与登记依据；product_id 与 internal_code 不可修改。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _sku_scope(scope_id if scope_id is not None else payload.scope_id)

    changes: dict[str, Any] = {}
    if "options" in payload.model_fields_set:
        try:
            normalized = skus.normalize_options(payload.options)
        except skus.InvalidOptionError:
            LOGGER.info("sku update rejected: invalid options")
            return _json(_invalid_option_body(), 422)
        changes["options"] = [dict(option) for option in normalized]
    if "external_code" in payload.model_fields_set:
        external_code = payload.external_code
        if external_code is not None and not isinstance(external_code, str):
            return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
        changes["external_code"] = (
            external_code.strip() or None if isinstance(external_code, str) else None
        )
    if "registration_basis" in payload.model_fields_set:
        basis = payload.registration_basis
        if not isinstance(basis, str) or not basis.strip():
            return _json(INVALID_BASIS_ERROR, 422)
        basis = basis.strip()
        if len(basis) > skus.MAX_BASIS_LENGTH:
            return _json(INVALID_BASIS_ERROR, 422)
        changes["registration_basis"] = basis

    try:
        current = skus.get_sku(scope_value, sku_id)
    except skus.SkuStoreError:
        LOGGER.error("sku lookup failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if current is None:
        return _json(SKU_NOT_FOUND_ERROR, 404)

    product, product_error = _load_product_any_scope(current.product_id)
    if product_error is not None:
        return product_error
    if product.archive_status == products.ARCHIVED_STATUS:
        LOGGER.info("sku update rejected: product is archived")
        return _json(_product_archived_body(current.product_id, product.revision), 409)

    try:
        record = skus.update_sku(
            scope_value, sku_id, payload.expected_revision, changes
        )
    except skus.RevisionConflictError as exc:
        LOGGER.info("sku update rejected: revision conflict")
        return _json(
            _sku_revision_conflict_body(sku_id, payload.expected_revision, exc), 409
        )
    except skus.ArchivedImmutableError as exc:
        LOGGER.info("sku update rejected: archived sku is immutable")
        return _json(_sku_archived_body(sku_id, exc), 409)
    except skus.OptionConflictError:
        LOGGER.info("sku update rejected: duplicate option combination")
        return _json(
            {
                "code": SKU_OPTION_CONFLICT,
                "message": "同一商品下已存在相同的规范化选项组合，本次未写入任何修改",
                "product_id": current.product_id,
            },
            409,
        )
    except skus.InvalidOptionError:
        return _json(_invalid_option_body(), 422)
    except skus.SkuStoreError:
        LOGGER.error("sku update failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(SKU_NOT_FOUND_ERROR, 404)
    LOGGER.info("sku updated (scope=%s)", scope_value)
    return _json(record.to_payload(), 200)


@app.post(SKUS_PATH + "/{sku_id}/archive")
def archive_sku_endpoint(
    sku_id: str,
    payload: SkuArchiveRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """按期望修订归档；记录保留并仍可按身份读取，同一组合可重新登记。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _sku_scope(scope_id if scope_id is not None else payload.scope_id)
    namespace = f"skus:archive:{scope_value}:{sku_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _replay_idempotent(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        record = skus.archive_sku(scope_value, sku_id, payload.expected_revision)
    except skus.RevisionConflictError as exc:
        LOGGER.info("sku archive rejected: revision conflict")
        return _json(
            _sku_revision_conflict_body(sku_id, payload.expected_revision, exc), 409
        )
    except skus.ArchivedImmutableError as exc:
        LOGGER.info("sku archive rejected: archived sku is immutable")
        return _json(_sku_archived_body(sku_id, exc), 409)
    except skus.SkuStoreError:
        LOGGER.error("sku archive failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(SKU_NOT_FOUND_ERROR, 404)
    LOGGER.info("sku archived (scope=%s)", scope_value)
    return _finish_idempotent(
        namespace, idem_key, fingerprint, 200, record.to_payload()
    )


# --- 模拟美国站刊登草稿与销售变体（任务 26） ---------------------------


class ListingCreateRequest(BaseModel):
    """创建刊登草稿的请求体；空对象或省略均可，多余字段忽略。"""

    model_config = ConfigDict(extra="ignore")

    scope_id: str | None = None


def _listing_scope(scope_id: str | None, product: Any) -> str:
    """刊登请求的范围：显式指定时按请求范围，否则落在商品所属范围。"""
    candidate = (scope_id or "").strip()
    if candidate:
        return candidate
    return str(getattr(product, "scope_id", "") or NORMAL_SCOPE_ID)


def _active_sku_records(scope_value: str, product_id: str) -> list[Any]:
    """读取该商品当前全部在册（ACTIVE）SKU；翻页取全，不截断。"""
    records: list[Any] = []
    cursor: str | None = None
    while True:
        page, next_cursor = skus.list_skus(
            scope_value, product_id, skus.ACTIVE_STATUS, cursor, skus.MAX_LIMIT
        )
        records.extend(page)
        if not next_cursor:
            return records
        cursor = next_cursor


def _current_variants(scope_value: str, product_id: str) -> list[dict[str, Any]]:
    """当前在册 SKU 对应的变体集合；只用于比较，不写入任何快照。"""
    return listings.variants_from_skus(_active_sku_records(scope_value, product_id))


@app.post(PRODUCTS_PATH + "/{product_id}/listings")
def create_listing_endpoint(
    product_id: str,
    request: Request,
    payload: ListingCreateRequest | None = None,
    scope_id: str | None = None,
) -> Response:
    """从商品创建一份模拟美国站刊登草稿，并按当前在册 SKU 生成变体快照。

    同一商品在固定模拟美国市场只创建一份刊登；草稿初始允许缺售价，
    不编造任何价格，也不按选项笛卡尔积补建不存在的组合。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    product, product_error = _load_product_any_scope(product_id)
    if product_error is not None:
        return product_error

    explicit_scope = (scope_id if scope_id is not None else (payload.scope_id if payload else None)) or ""
    scope_value = _listing_scope(explicit_scope, product)
    namespace = f"{LISTING_CREATE_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(
        namespace, {"product_id": product_id, "scope_id": scope_value}
    )

    # 同一商品在固定模拟美国市场只创建一份刊登：已有刊登时一律拒绝，
    # 无论本次请求是否与首次请求同键，都不再写入任何记录。
    try:
        existing = listings.find_listing_by_product(scope_value, product_id)
    except listings.ListingStoreError:
        LOGGER.error("listing creation failed: listing storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if existing is not None:
        LOGGER.info("listing creation rejected: listing already exists")
        return _json(
            {**LISTING_ALREADY_EXISTS_ERROR, "product_id": product_id}, 409
        )

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        active_records = _active_sku_records(scope_value, product_id)
    except skus.SkuStoreError:
        LOGGER.error("listing creation failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    # 变体按在册 SKU 一一映射：不多不少、不改值，也不补建任何不存在的组合。
    variants = listings.variants_from_skus(active_records)
    handle = listings.generate_handle(
        product_id, getattr(product, "internal_code", None)
    )

    try:
        record = listings.create_listing(scope_value, product_id, handle, variants)
    except listings.ListingAlreadyExistsError:
        LOGGER.info("listing creation rejected: listing already exists")
        return _json(
            {**LISTING_ALREADY_EXISTS_ERROR, "product_id": product_id}, 409
        )
    except listings.ListingStoreError:
        LOGGER.error("listing creation failed: listing storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info("listing created (scope=%s, product=%s)", scope_value, product_id)
    return _task_finish(
        namespace, idem_key, fingerprint, 201, record.to_payload()
    )


@app.get(PRODUCTS_PATH + "/{product_id}/listings")
def list_listings_endpoint(
    product_id: str,
    request: Request,
    scope_id: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """列出该商品的刊登；每项区分商品档案状态与刊登状态，并给出变体核对提示。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = listings.DEFAULT_LIMIT
    if limit is not None and limit.strip():
        try:
            limit_value = int(limit.strip())
        except ValueError:
            return _json(INVALID_QUERY_ERROR, 422)
        if limit_value < 1 or limit_value > listings.MAX_LIMIT:
            return _json(INVALID_QUERY_ERROR, 422)

    product, product_error = _load_product_any_scope(product_id)
    if product_error is not None:
        return product_error

    scope_value = _listing_scope(scope_id, product)

    try:
        records, next_cursor = listings.list_listings(
            scope_value, product_id, cursor, limit_value
        )
    except listings.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except listings.ListingStoreError:
        LOGGER.error("listing listing failed: listing storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    try:
        current = _current_variants(scope_value, product_id)
    except skus.SkuStoreError:
        LOGGER.error("listing listing failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    items: list[dict[str, Any]] = []
    for record in records:
        body = record.to_payload()
        # product_status 取自商品档案，status 取自刊登本身，两者互不替代。
        body["product_status"] = str(
            getattr(product, "archive_status", "") or products.DRAFT_STATUS
        )
        body["variants_outdated"] = not listings.snapshot_matches(
            [dict(variant) for variant in record.variants], current
        )
        try:
            price_rows = listings.get_variant_prices(
                record.scope_id, record.listing_id
            )
        except listings.ListingStoreError:
            LOGGER.error("listing listing failed: listing storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 列表直接指出整款缺价的具体 SKU；缺价时整款不得放行。
        body["price_summary"] = listing_prices.summarize(
            record.variants, price_rows
        )
        items.append(body)

    return _json({"items": items, "next_cursor": next_cursor}, 200)


@app.get(LISTINGS_PATH + "/{listing_id}")
def read_listing_endpoint(
    listing_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """按身份读取刊登；变体是创建时的快照，当前规格变化只提示核对。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    explicit_scope = (scope_id or "").strip()
    try:
        if explicit_scope:
            record = listings.get_listing(explicit_scope, listing_id)
        else:
            own_scope = listings.get_listing_scope(listing_id)
            record = (
                listings.get_listing(own_scope, listing_id) if own_scope else None
            )
    except listings.ListingStoreError:
        LOGGER.error("listing lookup failed: listing storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(LISTING_NOT_FOUND_ERROR, 404)

    try:
        current = _current_variants(record.scope_id, record.product_id)
    except skus.SkuStoreError:
        LOGGER.error("listing lookup failed: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    body = record.to_payload()
    # 提示只提示核对：不改写快照，也不自动补建或删除任何变体。
    body["variant_check_required"] = not listings.snapshot_matches(
        [dict(variant) for variant in record.variants], current
    )
    try:
        price_rows = listings.get_variant_prices(record.scope_id, record.listing_id)
    except listings.ListingStoreError:
        LOGGER.error("listing lookup failed: listing storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    # 逐条列出金额与确认情况，并指出缺价的具体 SKU。
    body["price_summary"] = listing_prices.summarize(record.variants, price_rows)
    return _json(body, 200)


# --- 变体美元售价（任务 27） -------------------------------------------


def _session_username(token_digest: str) -> str:
    """取当前会话的操作人；用于记录售价确认人，取不到时返回空串。"""
    try:
        record = load_session(token_digest)
    except SessionStoreError:
        LOGGER.error("price confirmation failed: session storage unavailable")
        return ""
    if record is None:
        return ""
    return str(record.username)


def _register_listing_price_routes() -> None:
    """注册变体售价路由；必须在幂等与指纹助手定义之后调用。"""
    app.include_router(
        listing_prices.build_router(
            listing_prices.PriceRouterDeps(
                authenticate=_authenticate,
                authorize_write=_authorize_write,
                json_response=_json,
                task_replay=_task_replay,
                task_finish=_task_finish,
                fingerprint=_fingerprint,
                session_username=_session_username,
                listings_module=lambda: listings,
                idempotency_header=IDEMPOTENCY_HEADER_NAME,
            )
        )
    )


# --- 本地资料暂存与受控预览（任务 09） ---------------------------------


def _asset_scope(scope_id: str | None) -> str:
    """资料请求的范围：省略或空值使用当前范围，其余按请求给定的标识限定。

    资料记录自带 scope_id，读取按请求范围过滤：不在该范围内的资料一律查不到（404），
    指定该资料自己的 scope_id 后才可读取。
    """
    candidate = (scope_id or "").strip()
    return candidate or NORMAL_SCOPE_ID


def _assets_impact(scope_id: str, *, execute: bool) -> dict[str, int]:
    """演示重置时的资料计数或清理结果；资料存储不可用时不影响其他数据。"""
    try:
        if execute:
            return assets.cleanup_scope(scope_id)
        return assets.count_scope_data(scope_id)
    except assets.AssetStoreError:
        LOGGER.error("asset cleanup unavailable (scope=%s)", scope_id)
        return {"assets": 0, "assets_cleanup_pending": 0}


@app.post(ASSETS_PATH)
async def upload_asset_endpoint(request: Request) -> Response:
    """暂存一份本地资料；身份由服务端生成，原文件名只用于展示。

    格式、尺寸、解析规模与读取时间都有上限；被拒的请求不建档。
    相同 Idempotency-Key 与相同内容重试返回原结果；相同键但内容不同返回 409。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    body_budget = assets.MAX_BYTES + assets.MULTIPART_OVERHEAD_BYTES
    declared_length = (request.headers.get("content-length") or "").strip()
    if declared_length.isdigit() and int(declared_length) > body_budget:
        return _json(ASSET_TOO_LARGE_ERROR, 413)

    content_type = request.headers.get("content-type") or ""
    if not content_type.lower().startswith("multipart/form-data"):
        return _json(INVALID_REQUEST_ERROR, 400)

    try:
        body = await assets.read_request_body(
            request, body_budget, assets.READ_DEADLINE_SECONDS
        )
    except assets.AssetTooLarge:
        return _json(ASSET_TOO_LARGE_ERROR, 413)
    except assets.AssetReadTimeout:
        return _json(ASSET_READ_TIMEOUT_ERROR, 408)
    except Exception:  # noqa: BLE001 - 读取失败按请求格式不正确处理
        return _json(INVALID_REQUEST_ERROR, 400)

    try:
        parts = assets.parse_multipart(body, content_type)
    except assets.AssetTooLarge:
        return _json(ASSET_TOO_LARGE_ERROR, 413)
    except assets.InvalidMultipart:
        return _json(INVALID_REQUEST_ERROR, 400)

    file_part = None
    fields: dict[str, str] = {}
    for part in parts:
        if part.name == "file" and part.is_file:
            if file_part is None:
                file_part = part
        elif part.filename is None:
            fields[part.name] = part.data.decode("utf-8", errors="replace")

    if file_part is None:
        return _json(INVALID_REQUEST_ERROR, 400)

    purpose = (fields.get("purpose") or "").strip()
    if purpose not in assets.VALID_PURPOSES:
        return _json(INVALID_REQUEST_ERROR, 400)

    scope_value = (fields.get("scope_id") or "").strip() or NORMAL_SCOPE_ID
    if not assets.is_valid_scope_id(scope_value):
        return _json(INVALID_REQUEST_ERROR, 400)

    data = file_part.data
    digest = assets.compute_digest(data)
    fingerprint = _fingerprint(
        ASSET_UPLOAD_NAMESPACE,
        {"digest": digest, "purpose": purpose, "scope_id": scope_value},
    )
    replay = _replay_idempotent(ASSET_UPLOAD_NAMESPACE, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        mime_type = assets.validate_upload(file_part.content_type, data)
    except assets.AssetTooLarge:
        return _json(ASSET_TOO_LARGE_ERROR, 413)
    except assets.AssetFormatRejected:
        LOGGER.info("asset rejected: format or content not accepted")
        return _json(ASSET_FORMAT_REJECTED_ERROR, 415)

    try:
        record, _created = assets.stage_asset(
            scope_value, purpose, file_part.filename, mime_type, data
        )
    except assets.AssetStoreError:
        LOGGER.error("asset staging failed: asset storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    try:
        assets.purge_expired()
    except assets.AssetStoreError:
        LOGGER.warning("expired asset purge skipped: asset storage unavailable")

    LOGGER.info(
        "asset staged (scope=%s, purpose=%s, size=%d)",
        scope_value,
        purpose,
        record.size_bytes,
    )
    return _finish_idempotent(
        ASSET_UPLOAD_NAMESPACE, idem_key, fingerprint, 201, record.to_payload()
    )


@app.get(ASSETS_PATH + "/{asset_id}")
def read_asset_endpoint(
    asset_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """按身份读取资料元数据；不属于请求范围或标识非法时返回 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _asset_scope(scope_id)
    if not assets.is_valid_asset_id(asset_id):
        return _json(ASSET_NOT_FOUND_ERROR, 404)

    try:
        record = assets.get_asset(scope_value, asset_id)
    except assets.AssetStoreError:
        LOGGER.error("asset lookup failed: asset storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(ASSET_NOT_FOUND_ERROR, 404)
    return _json(record.to_payload(), 200)


@app.get(ASSETS_PATH + "/{asset_id}/content")
def read_asset_content_endpoint(
    asset_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """校验范围后返回受控内容流：原始字节、登记的 mime_type 与 attachment 处置。

    响应不含磁盘地址，也不重定向到任何外部地址。
    """
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _asset_scope(scope_id)
    if not assets.is_valid_asset_id(asset_id):
        return _json(ASSET_NOT_FOUND_ERROR, 404)

    try:
        record = assets.get_asset(scope_value, asset_id)
        data = assets.read_asset_content(record) if record is not None else None
    except assets.AssetStoreError:
        LOGGER.error("asset content lookup failed: asset storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None or data is None:
        return _json(ASSET_NOT_FOUND_ERROR, 404)

    headers = {
        "Cache-Control": "no-store",
        "Content-Type": record.mime_type,
        "Content-Disposition": assets.content_disposition(record.original_filename),
        "X-Content-Digest": record.digest,
        "X-Content-Type-Options": "nosniff",
    }
    return Response(content=data, status_code=200, headers=headers)


@app.get(ASSETS_PATH + "/{asset_id:path}")
def read_asset_fallback_endpoint(
    asset_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """任何含路径分隔符或 .. 的标识都不是服务端生成的身份：直接 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error
    LOGGER.info("asset read rejected: identifier is not a server generated identity")
    return _json(ASSET_NOT_FOUND_ERROR, 404)


# --- 模型模式与文本提取（任务 14） -------------------------------------


@app.post(EXTRACTIONS_PATH)
def create_extraction_endpoint(payload: ExtractionRequest, request: Request) -> Response:
    """按请求模式执行一次文本提取：回放只匹配内置夹具，实时必须先通过授权。

    输入摘要与输入不一致时返回 422；回放未命中返回 409 且不联网；
    实时缺授权返回 403 且不联网、不改用其他服务商。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    fingerprint = _fingerprint(EXTRACTION_CREATE_NAMESPACE, payload.model_dump())
    replay = _replay_idempotent(EXTRACTION_CREATE_NAMESPACE, idem_key, fingerprint)
    if replay is not None:
        return replay

    capability = payload.capability.strip()
    mode = payload.mode.strip()
    sample_id = payload.sample_id.strip()
    template_version = payload.template_version.strip()
    output_contract_version = payload.output_contract_version.strip()
    text = payload.input

    if capability != model_modes.TEXT_EXTRACTION_CAPABILITY:
        return _json(
            {
                "code": model_modes.UNSUPPORTED_CAPABILITY_CODE,
                "message": "本次只支持文本提取能力",
            },
            422,
        )
    if mode not in model_modes.VALID_MODES:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if not (sample_id and template_version and output_contract_version and text.strip()):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if not model_modes.digest_matches(text, payload.input_digest):
        return _json(
            {
                "code": model_modes.INPUT_DIGEST_MISMATCH_CODE,
                "message": "输入摘要与输入内容不一致",
            },
            422,
        )

    input_digest = model_modes.compute_input_digest(text)
    if mode == model_modes.REPLAY_MODE:
        outcome = model_modes.run_replay(
            capability=capability,
            sample_id=sample_id,
            text=text,
            input_digest=input_digest,
            template_version=template_version,
            output_contract_version=output_contract_version,
        )
    else:
        outcome = model_modes.run_live(
            capability=capability,
            sample_id=sample_id,
            text=text,
            template_version=template_version,
            output_contract_version=output_contract_version,
        )

    try:
        extractions.record_call(outcome.record)
    except extractions.ExtractionStoreError:
        LOGGER.error("extraction record write failed: extraction storage unavailable")
        # 成功结果必须留下调用记录；失败结果保留原错误码，不因存储故障改写。
        if outcome.succeeded:
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info(
        "extraction finished (mode=%s, status=%s, duration_ms=%s)",
        outcome.record.get("mode"),
        outcome.record.get("status"),
        outcome.record.get("duration_ms"),
    )

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _finish_idempotent(
        EXTRACTION_CREATE_NAMESPACE,
        idem_key,
        fingerprint,
        outcome.status_code,
        outcome.body,
    )


@app.get(EXTRACTIONS_PATH)
def list_extractions_endpoint(
    request: Request, cursor: str | None = None, limit: str | None = None
) -> Response:
    """按记录标识倒序分页返回调用记录；记录不含输入全文、口令或密钥。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = extractions.DEFAULT_LIMIT
    if limit is not None and limit.strip():
        try:
            limit_value = int(limit.strip())
        except ValueError:
            return _json(INVALID_QUERY_ERROR, 422)
        if limit_value < 1 or limit_value > extractions.MAX_LIMIT:
            return _json(INVALID_QUERY_ERROR, 422)

    try:
        items, next_cursor = extractions.list_calls(cursor, limit_value)
    except extractions.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except extractions.ExtractionStoreError:
        LOGGER.error("extraction listing failed: extraction storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json({"items": items, "next_cursor": next_cursor}, 200)


# --- 单款档案检查任务（任务 20） ---------------------------------------


def _task_scope(scope_id: str | None) -> str:
    """任务请求的范围：省略或空值使用当前范围，其余按请求给定的标识限定。"""
    candidate = (scope_id or "").strip()
    return candidate or NORMAL_SCOPE_ID


def _idempotency_conflict_body() -> dict[str, Any]:
    return {
        "code": IDEMPOTENCY_CONFLICT_CODE,
        "message": "相同 Idempotency-Key 的请求体与首次请求不一致",
    }


def _task_replay(
    namespace: str, idem_key: str, fingerprint: str
) -> Response | None:
    """任务写接口的幂等重放：同键同体返回原结果，同键异体返回冲突。"""
    try:
        stored = workspace.load_idempotency(namespace, idem_key)
    except workspace.WorkspaceStoreError:
        LOGGER.error("idempotency lookup failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if stored is None:
        return None
    if stored.fingerprint != fingerprint:
        return _json(_idempotency_conflict_body(), 409)
    return _json(stored.body, stored.status_code)


def _task_finish(
    namespace: str,
    idem_key: str,
    fingerprint: str,
    status_code: int,
    body: dict[str, Any],
) -> Response:
    """保存首次响应摘要并返回；并发同键写入时以先写入的记录为准。"""
    try:
        stored = workspace.save_idempotency(
            namespace, idem_key, fingerprint, status_code, body
        )
    except workspace.WorkspaceStoreError:
        LOGGER.error("idempotency write failed: workspace storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if stored.fingerprint != fingerprint:
        return _json(_idempotency_conflict_body(), 409)
    return _json(stored.body, stored.status_code)


# 幂等与指纹助手已就绪，注册变体售价路由（任务 27）。
_register_listing_price_routes()


def _register_import_confirm_routes() -> None:
    """注册确认导入路由；必须在幂等与指纹助手定义之后调用。"""

    def _modules() -> dict[str, Any]:
        return {
            "imports": imports,
            "mapping": mapping,
            "suppliers": suppliers,
            "products": products,
            "skus": skus,
            "supplier_links": supplier_links,
            "product_images": product_images,
            "assets": assets,
            "tasks": tasks,
            "image_quality": image_quality,
        }

    app.include_router(
        import_confirm.build_router(
            import_confirm.ConfirmRouterDeps(
                authenticate=_authenticate,
                authorize_write=_authorize_write,
                json_response=_json,
                task_replay=_task_replay,
                task_finish=_task_finish,
                fingerprint=_fingerprint,
                idempotency_header=IDEMPOTENCY_HEADER_NAME,
                task_scope=_task_scope,
                modules=_modules,
            )
        )
    )


_register_import_confirm_routes()


def _register_reimport_diff_routes() -> None:
    """注册再次导入的差异核对与更新路由；必须在幂等与指纹助手定义之后调用。"""

    def _modules() -> dict[str, Any]:
        return {
            "imports": imports,
            "mapping": mapping,
            "suppliers": suppliers,
            "products": products,
            "skus": skus,
            "supplier_links": supplier_links,
            "product_images": product_images,
            "assets": assets,
            "tasks": tasks,
            "image_quality": image_quality,
        }

    app.include_router(
        reimport_diff.build_router(
            import_confirm.ConfirmRouterDeps(
                authenticate=_authenticate,
                authorize_write=_authorize_write,
                json_response=_json,
                task_replay=_task_replay,
                task_finish=_task_finish,
                fingerprint=_fingerprint,
                idempotency_header=IDEMPOTENCY_HEADER_NAME,
                task_scope=_task_scope,
                modules=_modules,
            )
        )
    )


_register_reimport_diff_routes()


@app.post(PRODUCTS_PATH + "/{product_id}/tasks")
def create_product_task_endpoint(
    product_id: str,
    payload: ProductTaskCreateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """提交一次档案检查：只入队并返回已受理、任务与追踪标识。

    202 只代表已入队；检查由独立 Worker 进程执行，结果必须从持久化记录读取。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    operation = (payload.operation or "").strip()
    if operation not in tasks.VALID_OPERATIONS:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    note = payload.note
    if note is not None and len(note) > tasks.MAX_NOTE_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(scope_id if scope_id is not None else payload.scope_id)
    namespace = f"{TASK_CREATE_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("product lookup failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)
    if product.archive_status == products.ARCHIVED_STATUS:
        LOGGER.info("task enqueue rejected: product is archived")
        return _json(
            {
                "code": PRODUCT_ARCHIVED_CODE,
                "message": "商品已归档，不能启动新的处理",
                "product_id": product_id,
                "current_revision": product.revision,
            },
            422,
        )
    if int(product.revision) != int(payload.expected_revision):
        LOGGER.info("task enqueue rejected: stale product revision")
        return _json(
            {
                "code": STALE_REVISION_CODE,
                "message": "商品修订已变化，本次请求未入队",
                "product_id": product_id,
                "expected_revision": int(payload.expected_revision),
                "current_revision": product.revision,
            },
            409,
        )

    try:
        creation = tasks.create_task(
            scope_value,
            product_id,
            operation,
            int(payload.expected_revision),
            namespace,
            idem_key,
            fingerprint,
            note,
        )
    except tasks.IdempotencyConflictError:
        LOGGER.info("task enqueue rejected: idempotency conflict")
        return _json(_idempotency_conflict_body(), 409)
    except tasks.TaskStoreError:
        LOGGER.error("task enqueue failed: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info("task enqueued (scope=%s, product=%s)", scope_value, product_id)
    return _json(creation.body, creation.status_code)


@app.get(TASKS_PATH)
def list_tasks_endpoint(
    request: Request,
    scope_id: str | None = None,
    status: str | None = None,
    product_id: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按范围、状态与商品分页查询任务；只包含请求范围内的任务。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = tasks.DEFAULT_LIMIT
    if limit is not None and limit.strip():
        try:
            limit_value = int(limit.strip())
        except ValueError:
            return _json(INVALID_QUERY_ERROR, 422)
        if limit_value < 1 or limit_value > tasks.MAX_LIMIT:
            return _json(INVALID_QUERY_ERROR, 422)

    status_value = (status or "").strip().upper()
    if status_value and status_value not in tasks.VALID_STATUSES:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _task_scope(scope_id)

    try:
        items, next_cursor = tasks.list_tasks(
            scope_value, status_value or None, product_id, cursor, limit_value
        )
    except tasks.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except tasks.TaskStoreError:
        LOGGER.error("task listing failed: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {"items": [item.to_payload() for item in items], "next_cursor": next_cursor},
        200,
    )


@app.get(TASKS_PATH + "/{task_id}")
def read_task_endpoint(
    task_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """按身份读取任务；不属于请求范围或不存在时返回 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _task_scope(scope_id)

    try:
        record = tasks.get_task(scope_value, task_id)
    except tasks.TaskStoreError:
        LOGGER.error("task lookup failed: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(TASK_NOT_FOUND_ERROR, 404)
    body = record.to_payload()
    try:
        body["last_event_id"] = tasks.get_last_event_id(task_id)
    except tasks.TaskStoreError:
        LOGGER.error("task event cursor lookup failed: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    return _json(body, 200)


def _sse_frame(event: dict[str, Any]) -> bytes:
    """把一条事件编码为 SSE 帧；data 是单行 JSON，只带最小公开载荷。"""
    public = {
        "id": int(event["id"]),
        "type": str(event["type"]),
        "revision": int(event["revision"]),
        "trace_id": str(event["trace_id"]),
        "task_id": str(event["task_id"]),
        "payload": event["payload"],
    }
    data = json.dumps(public, ensure_ascii=False, sort_keys=True)
    frame = f"id: {public['id']}\nevent: {public['type']}\ndata: {data}\n\n"
    return frame.encode("utf-8")


@app.get(TASKS_PATH + "/{task_id}/events")
def read_task_events_endpoint(
    task_id: str,
    request: Request,
    scope_id: str | None = None,
    last_event_id: str | None = None,
) -> Response:
    """任务事件流：按会话与资源范围验证后补发递增事件，不写任何业务状态。

    带 Last-Event-ID 重连时先核对快照与历史状态：严格只接受非负整数字符串，
    缺口或历史过期返回 409 并要求客户端重取快照；补发只发送该标识之后的事件，
    不重复、不回退，也不产生新的执行尝试。
    """
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _task_scope(scope_id)

    try:
        record = tasks.get_task(scope_value, task_id)
    except tasks.TaskStoreError:
        LOGGER.error("task lookup failed: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(TASK_NOT_FOUND_ERROR, 404)

    # 浏览器 EventSource 只能自动发送 Last-Event-ID 请求头；刷新页面后无法
    # 主动设置该头，因此额外接受等价的只读查询参数作为同源重连游标。
    cursor = request.headers.get("Last-Event-ID")
    if cursor is None or cursor == "":
        cursor = last_event_id
    after_id: int | None = None
    if cursor is not None and cursor != "":
        if not (cursor.isascii() and cursor.isdigit()):
            return _json(TASK_EVENTS_INVALID_ID_ERROR, 400)
        after_id = int(cursor)

    try:
        history_state, _max_event_id = tasks.get_event_history_state(
            task_id, after_id
        )
    except tasks.TaskStoreError:
        LOGGER.error("task event history lookup failed: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if history_state == "gap":
        return _json({**TASK_EVENTS_GAP_ERROR, "current_revision": record.revision}, 409)
    if history_state == "expired":
        return _json(
            {**TASK_EVENTS_EXPIRED_ERROR, "current_revision": record.revision}, 409
        )

    def _stream() -> Iterator[bytes]:
        last_sent = after_id
        deadline = time.monotonic() + TASK_EVENTS_MAX_SECONDS
        while True:
            try:
                events = tasks.list_events(task_id, last_sent)
            except tasks.TaskStoreError:
                return
            for event in events:
                last_sent = int(event["id"])
                yield _sse_frame(event)
            try:
                current = tasks.get_task(scope_value, task_id)
            except tasks.TaskStoreError:
                return
            if current is None or current.status in tasks.TERMINAL_STATUSES:
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(TASK_EVENTS_POLL_SECONDS)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.post(TASKS_PATH + "/{task_id}/retry")
def retry_task_endpoint(
    task_id: str,
    payload: TaskRetryRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """只重试可重试的失败任务；其他状态一律拒绝且不写入任何修改。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(scope_id if scope_id is not None else payload.scope_id)
    namespace = f"{TASK_RETRY_NAMESPACE}:{scope_value}:{task_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        record = tasks.retry_task(
            scope_value, task_id, int(payload.expected_revision)
        )
    except tasks.TaskNotRetryableError as exc:
        LOGGER.info("task retry rejected: task is not retryable")
        return _json(
            {**TASK_NOT_RETRYABLE_ERROR, "status": exc.current.status}, 409
        )
    except tasks.TaskRevisionConflictError as exc:
        LOGGER.info("task retry rejected: stale task revision")
        return _json(
            {
                "code": TASK_REVISION_CONFLICT_CODE,
                "message": "任务修订已变化，本次重试未执行",
                "current_revision": exc.current.revision,
            },
            409,
        )
    except tasks.TaskStoreError:
        LOGGER.error("task retry failed: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(TASK_NOT_FOUND_ERROR, 404)

    LOGGER.info("task retry accepted (task=%s)", task_id)
    return _task_finish(namespace, idem_key, fingerprint, 200, record.to_payload())


@app.post(TASKS_PATH + "/{task_id}/cancel")
def cancel_task_endpoint(
    task_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """取消未终结的任务；已处于终态的任务返回 409 且不写入任何修改。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(scope_id)
    namespace = f"{TASK_CANCEL_NAMESPACE}:{scope_value}:{task_id}"
    fingerprint = _fingerprint(
        namespace, {"task_id": task_id, "scope_id": scope_value}
    )

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        record = tasks.cancel_task(scope_value, task_id)
    except tasks.TaskNotCancellableError as exc:
        LOGGER.info("task cancel rejected: task already terminal")
        return _json(
            {**TASK_NOT_CANCELLABLE_ERROR, "status": exc.current.status}, 409
        )
    except tasks.TaskStoreError:
        LOGGER.error("task cancel failed: task storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if record is None:
        return _json(TASK_NOT_FOUND_ERROR, 404)

    LOGGER.info("task cancelled (task=%s)", task_id)
    return _task_finish(namespace, idem_key, fingerprint, 200, record.to_payload())


# --- 报价表解析与映射模板（任务 11） -----------------------------------


IMPORTS_PATH = "/api/v1/imports"
MAPPING_TEMPLATES_PATH = "/api/v1/suppliers/{supplier_id}/mapping-templates"
PREVIEW_NAMESPACE = "imports:preview"
TEMPLATE_NAMESPACE = "imports:mapping-templates"

SUPPLIER_NOT_FOUND_CODE = "SUPPLIER_NOT_FOUND"
ASSET_NOT_FOUND_CODE = "ASSET_NOT_FOUND"
PREVIEW_NOT_FOUND_ERROR = {
    "code": "PREVIEW_NOT_FOUND",
    "message": "指定的预览不存在",
}
VALID_IMPORT_MODES: tuple[str, ...] = ("incremental", "full")

# --- 表头映射建议（任务 15） -------------------------------------------

MAPPING_SUGGESTIONS_PATH = IMPORTS_PATH + "/mapping-suggestions"
SUGGESTION_NAMESPACE = "imports:mapping-suggestions"


class MappingSuggestionRequest(BaseModel):
    """建议请求体；四个必填字段都必须是非空字符串。"""

    model_config = ConfigDict(extra="ignore")

    preview_id: str
    sample_id: str
    template_version: str
    output_contract_version: str
    scope_id: str | None = None


def _preview_decisions(
    scope_value: str, preview: Any
) -> tuple[list[dict[str, Any]], dict[tuple[int, int], dict[str, Any]]] | Response:
    """取本次预览逐列的判定：优先用预览随列保存的判定，缺失时才按规则重算。

    预览记录随列保存了判定（人工决定优先于模板，模板优先于规则），
    因此人工决定或已确认模板的列不会被当成未识别列；只有判定为
    unrecognized 的列才允许得到建议。未确认的建议不写入任何存储。
    """
    columns = [dict(column) for column in preview.columns]
    stored = mapping.stored_decisions(columns)
    if stored is not None:
        return columns, stored

    try:
        reusable = imports.reusable_template(
            scope_value, preview.supplier_id, preview.header_fingerprint
        )
    except imports.ImportStoreError:
        LOGGER.error("template lookup failed: import storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    template_targets = (
        mapping.template_targets_for_columns(list(reusable.resolved), columns)
        if reusable is not None
        else None
    )
    return columns, mapping.build_decisions(columns, {}, template_targets)


class ImportPreviewRequest(BaseModel):
    """预览请求体；mapping 省略或为空表示本次不做人工决定。"""

    model_config = ConfigDict(extra="ignore")

    supplier_id: str
    asset_ids: list[str]
    mapping: dict[str, Any] | None = None
    mode: str = "incremental"
    scope_id: str | None = None


class MappingTemplateRequest(BaseModel):
    """保存模板的请求体；mapping 必须覆盖工作簿中的每个原始表头。"""

    model_config = ConfigDict(extra="ignore")

    preview_id: str
    mapping: dict[str, Any]
    scope_id: str | None = None


def _mapping_error_response(exc: Any) -> Response:
    body: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.field_errors:
        body["field_errors"] = exc.field_errors
    return _json(body, 422)


def _template_object(
    reusable: Any | None,
    comparable: Any | None,
    columns: list[dict[str, Any]],
) -> dict[str, Any]:
    """模板复用状态：可复用时给出标识，否则给出缺列、新增列与改名列。"""
    if reusable is not None:
        return {
            "template_id": reusable.template_id,
            "version": int(reusable.version),
            "applied": True,
            "missing_columns": [],
            "added_columns": [],
            "renamed_columns": [],
        }
    if comparable is None:
        return {
            "template_id": None,
            "version": None,
            "applied": False,
            "missing_columns": [],
            "added_columns": [],
            "renamed_columns": [],
        }
    diff = mapping.template_columns_diff(list(comparable.columns), columns)
    return {
        "template_id": None,
        "version": None,
        "applied": False,
        "missing_columns": diff["missing_columns"],
        "added_columns": diff["added_columns"],
        "renamed_columns": diff["renamed_columns"],
    }


@app.post(IMPORTS_PATH + "/preview")
def preview_import_endpoint(payload: ImportPreviewRequest, request: Request) -> Response:
    """预览报价表：保留工作表、行列与原始值，标注规则命中、模板复用与人工决定。

    映射阶段不创建或修改任何正式商品。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    supplier_id = (payload.supplier_id or "").strip()
    asset_ids: list[str] = []
    for item in payload.asset_ids or []:
        if not isinstance(item, str):
            return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
        candidate = item.strip()
        if candidate and candidate not in asset_ids:
            asset_ids.append(candidate)
    mode = (payload.mode or "").strip()
    if not supplier_id or not asset_ids or mode not in VALID_IMPORT_MODES:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{PREVIEW_NAMESPACE}:{scope_value}:{supplier_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        supplier = suppliers.get_supplier(scope_value, supplier_id)
    except suppliers.SupplierStoreError:
        LOGGER.error("supplier lookup failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if supplier is None:
        return _json(
            {"code": SUPPLIER_NOT_FOUND_CODE, "message": "指定的供应商不存在"}, 404
        )

    # 按 mime 分派职责：恰好一份 XLSX 出报价行与表头，其余为图片或文本。
    # 传单份 XLSX 时行为与任务 11、15 完全一致（向后兼容）。
    asset_items: list[dict[str, Any]] = []
    quote_asset_id = ""
    quote_bytes: bytes | None = None
    for asset_id in asset_ids:
        try:
            asset = assets.get_asset(scope_value, asset_id)
        except assets.AssetStoreError:
            LOGGER.error("asset lookup failed: asset storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        if asset is None:
            return _json(
                {"code": ASSET_NOT_FOUND_CODE, "message": "指定的资料不存在"}, 404
            )
        mime_type = str(getattr(asset, "mime_type", "") or "")
        role = import_confirm.asset_role(mime_type)
        if role == import_confirm.ROLE_NOTES and not mime_type:
            # 资料登记缺少 mime 时按内容判定：能按 XLSX 解析的才算报价表，
            # 否则仍按说明处理，不做任何猜测。
            try:
                mapping.parse_workbook(assets.read_asset_content(asset) or b"")
            except mapping.WorkbookError:
                pass
            else:
                role = import_confirm.ROLE_QUOTE
                mime_type = import_confirm.XLSX_MIME
        if role == import_confirm.ROLE_QUOTE and quote_asset_id:
            return _json(
                {
                    "code": "MULTIPLE_WORKBOOKS",
                    "message": "一次预检只能包含一份报价表",
                },
                422,
            )
        data = assets.read_asset_content(asset)
        if data is None:
            return _json(
                {"code": ASSET_NOT_FOUND_CODE, "message": "指定的资料不存在"}, 404
            )
        if role == import_confirm.ROLE_QUOTE:
            quote_asset_id = asset_id
            quote_bytes = data
        asset_items.append(
            {
                "asset_id": asset.asset_id,
                "role": role,
                "mime_type": mime_type,
                "original_filename": str(
                    getattr(asset, "original_filename", "") or ""
                ),
                "digest": str(getattr(asset, "digest", "") or ""),
            }
        )
    if not quote_asset_id or quote_bytes is None:
        return _json(
            {
                "code": mapping.INVALID_WORKBOOK_CODE,
                "message": "本次资料中缺少报价表（XLSX）",
            },
            422,
        )
    asset_id = quote_asset_id

    try:
        workbook = mapping.parse_workbook(quote_bytes)
    except mapping.WorkbookError as exc:
        return _json({"code": mapping.INVALID_WORKBOOK_CODE, "message": str(exc)}, 422)

    columns = workbook.columns()
    header_fingerprint = mapping.header_fingerprint(workbook)

    try:
        manual = mapping.resolve_mapping_keys(payload.mapping or {}, columns)
    except mapping.MappingError as exc:
        return _mapping_error_response(exc)

    try:
        reusable = imports.reusable_template(
            scope_value, supplier_id, header_fingerprint
        )
        comparable = (
            None
            if reusable is not None
            else imports.comparable_template(scope_value, supplier_id)
        )
    except imports.ImportStoreError:
        LOGGER.error("template lookup failed: import storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    template_targets = (
        mapping.template_targets_for_columns(list(reusable.resolved), columns)
        if reusable is not None
        else None
    )

    decisions = mapping.build_decisions(columns, manual, template_targets)
    targets = {key: decision["target_field"] for key, decision in decisions.items()}
    decided = {
        key
        for key, decision in decisions.items()
        if decision["decision"] in (mapping.DECISION_MANUAL, mapping.DECISION_TEMPLATE)
    }
    try:
        mapping.validate_price_mapping(columns, targets)
        mapping.validate_duplicate_targets(columns, targets, decided)
    except mapping.MappingError as exc:
        return _mapping_error_response(exc)

    # 预览记录随列一起保存本次判定：后续按同一次预览给出建议时，
    # 人工决定与已确认模板的列不会被当成未识别列重新给建议。
    stored_columns = [
        {
            **column,
            "decision": decisions[(column["sheet_index"], column["column"])]["decision"],
            "target_field": decisions[
                (column["sheet_index"], column["column"])
            ]["target_field"],
            "confirmed": bool(
                decisions[(column["sheet_index"], column["column"])]["confirmed"]
            ),
        }
        for column in columns
    ]

    # 上下文摘要：文件、映射与上下文任一变化都会使旧预检失效。
    digest = import_confirm.context_digest(
        scope_value,
        supplier_id,
        mode,
        asset_items,
        header_fingerprint,
        stored_columns,
    )

    try:
        preview = imports.create_preview(
            scope_value,
            supplier_id,
            asset_id,
            mode,
            header_fingerprint,
            stored_columns,
            asset_ids,
            digest,
        )
    except imports.ImportStoreError:
        LOGGER.error("preview write failed: import storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    # 预检清单：按货号分组报价行、图片与说明；只读，不创建任何商品。
    try:
        plan = import_confirm.build_preview_plan(
            supplier_links,
            products,
            scope_value,
            supplier_id,
            workbook,
            {key: decision["target_field"] for key, decision in decisions.items()},
            [item for item in asset_items if item["role"] != import_confirm.ROLE_QUOTE],
            mode,
        )
    except Exception:  # noqa: BLE001 - 清单只读；存储不可用不影响映射阶段结果
        LOGGER.error("preview plan unavailable: supplier link storage unavailable")
        plan = None

    sheets_payload: list[dict[str, Any]] = []
    for index, sheet in enumerate(workbook.sheets):
        per_sheet = {
            column["column"]: decisions[(index, column["column"])]
            for column in columns
            if column["sheet_index"] == index
        }
        sheets_payload.append(
            {
                "name": sheet.name,
                "header_row": mapping.HEADER_ROW,
                "headers": sheet.header_payload(per_sheet),
                "sample_rows": sheet.sample_payload(),
            }
        )

    body: dict[str, Any] = {
        "preview_id": preview.preview_id,
        "revision": int(preview.revision),
        "supplier_id": supplier_id,
        "asset_id": asset_id,
        "asset_ids": list(asset_ids),
        "mode": mode,
        "header_fingerprint": header_fingerprint,
        "context_digest": digest,
        "sheets": sheets_payload,
        "pending_items": mapping.pending_items(columns, decisions),
        "mapping_suggestions": mapping.mapping_suggestions(columns, decisions),
        "template": _template_object(reusable, comparable, columns),
        "plan": plan,
    }
    LOGGER.info(
        "import preview created (scope=%s, supplier=%s, template_applied=%s)",
        scope_value,
        supplier_id,
        reusable is not None,
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, body)


@app.post(MAPPING_TEMPLATES_PATH)
def create_mapping_template_endpoint(
    supplier_id: str, payload: MappingTemplateRequest, request: Request
) -> Response:
    """保存供应商映射模板；关键列缺失时不写入或修改任何模板。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    preview_id = (payload.preview_id or "").strip()
    if not preview_id or not isinstance(payload.mapping, dict):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{TEMPLATE_NAMESPACE}:{scope_value}:{supplier_id}"
    fingerprint = _fingerprint(
        namespace, {"preview_id": preview_id, "mapping": payload.mapping}
    )

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        supplier = suppliers.get_supplier(scope_value, supplier_id)
    except suppliers.SupplierStoreError:
        LOGGER.error("supplier lookup failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if supplier is None:
        return _json(
            {"code": SUPPLIER_NOT_FOUND_CODE, "message": "指定的供应商不存在"}, 404
        )

    try:
        preview = imports.get_preview(scope_value, preview_id)
    except imports.ImportStoreError:
        LOGGER.error("preview lookup failed: import storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if preview is None or preview.supplier_id != supplier_id:
        return _json(PREVIEW_NOT_FOUND_ERROR, 404)

    columns = [dict(item) for item in preview.columns]
    try:
        manual = mapping.resolve_mapping_keys(payload.mapping, columns)
        mapping.validate_price_mapping(columns, manual)
        mapping.validate_duplicate_targets(columns, manual, set(manual))
    except mapping.MappingError as exc:
        return _mapping_error_response(exc)

    resolved = [
        {
            "sheet": column["sheet"],
            "column": column["column"],
            "raw_header": column["raw_header"],
            "target_field": manual.get((column["sheet_index"], column["column"])),
        }
        for column in columns
    ]
    covered = {item["target_field"] for item in resolved if item["target_field"]}
    missing = [field for field in mapping.KEY_FIELDS if field not in covered]
    if missing:
        return _json(
            {
                "code": mapping.MISSING_KEY_COLUMN_CODE,
                "message": "关键列未映射，模板未保存",
                "field_errors": [
                    {"target_field": field, "message": f"缺少关键列：{field}"}
                    for field in missing
                ],
            },
            422,
        )

    try:
        existing = imports.find_template_by_mapping(
            scope_value, supplier_id, preview.header_fingerprint, resolved
        )
        if existing is not None:
            return _task_finish(
                namespace, idem_key, fingerprint, 200, existing.to_payload()
            )
        record = imports.create_template(
            scope_value,
            supplier_id,
            preview.header_fingerprint,
            payload.mapping,
            columns,
            resolved,
        )
    except imports.ImportStoreError:
        LOGGER.error("template write failed: import storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info(
        "mapping template saved (supplier=%s, version=%s)", supplier_id, record.version
    )
    return _task_finish(namespace, idem_key, fingerprint, 201, record.to_payload())


@app.get(MAPPING_TEMPLATES_PATH)
def list_mapping_templates_endpoint(
    supplier_id: str,
    request: Request,
    scope_id: str | None = None,
    header_fingerprint: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按供应商与表头指纹分页返回模板的全部历史版本。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = imports.DEFAULT_LIMIT
    if limit is not None and limit.strip():
        try:
            limit_value = int(limit.strip())
        except ValueError:
            return _json(INVALID_QUERY_ERROR, 422)
        if limit_value < 1 or limit_value > imports.MAX_LIMIT:
            return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _task_scope(scope_id)

    try:
        supplier = suppliers.get_supplier(scope_value, supplier_id)
    except suppliers.SupplierStoreError:
        LOGGER.error("supplier lookup failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if supplier is None:
        return _json(
            {"code": SUPPLIER_NOT_FOUND_CODE, "message": "指定的供应商不存在"}, 404
        )

    fingerprint_value = (header_fingerprint or "").strip() or None
    try:
        records, next_cursor = imports.list_templates(
            scope_value, supplier_id, fingerprint_value, cursor, limit_value
        )
    except imports.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except imports.ImportStoreError:
        LOGGER.error("template listing failed: import storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {
            "items": [record.to_payload() for record in records],
            "next_cursor": next_cursor,
        },
        200,
    )


@app.post(MAPPING_SUGGESTIONS_PATH)
def create_mapping_suggestions_endpoint(
    payload: MappingSuggestionRequest, request: Request
) -> Response:
    """为本次预览中未识别的表头给出语义建议；只走内置回放，不联网。

    建议阶段不创建或修改任何正式商品，也不创建或修改任何映射模板；
    未确认的建议不写入任何存储，因此不会覆盖人工结果或已确认模板。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    preview_id = (payload.preview_id or "").strip()
    sample_id = (payload.sample_id or "").strip()
    template_version = (payload.template_version or "").strip()
    output_contract_version = (payload.output_contract_version or "").strip()
    if not preview_id or not sample_id or not template_version or not output_contract_version:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{SUGGESTION_NAMESPACE}:{scope_value}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        preview = imports.get_preview(scope_value, preview_id)
    except imports.ImportStoreError:
        LOGGER.error("preview lookup failed: import storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if preview is None:
        return _json(PREVIEW_NOT_FOUND_ERROR, 404)

    resolved = _preview_decisions(scope_value, preview)
    if isinstance(resolved, Response):
        return resolved
    columns, decisions = resolved

    outcome = mapping_suggestions.run_replay(
        capability=mapping_suggestions.CAPABILITY,
        sample_id=sample_id,
        template_version=template_version,
        output_contract_version=output_contract_version,
        columns=columns,
        decisions=decisions,
    )
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)

    body = dict(outcome.body)
    body["preview_id"] = preview_id
    LOGGER.info(
        "mapping suggestions finished (scope=%s, preview=%s, suggestions=%s, rejected=%s)",
        scope_value,
        preview_id,
        len(body["suggestions"]),
        len(body["rejected"]),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, body)


# --- 商品图片关联与质量检查（任务 10） ---------------------------------


def _image_scope(scope_id: str | None) -> str:
    """图片关联请求的范围：省略或空值使用当前范围，其余按请求给定的标识限定。"""
    candidate = (scope_id or "").strip()
    return candidate or NORMAL_SCOPE_ID


def _sync_asset_reference(scope_value: str, asset_id: str) -> None:
    """关联变化后同步资料引用状态；同步失败不影响本次请求结果。"""
    try:
        remaining = product_images.count_asset_links(scope_value, asset_id)
    except product_images.ImageStoreError:
        LOGGER.warning("asset reference sync skipped: image storage unavailable")
        return
    try:
        assets.mark_referenced(scope_value, asset_id, remaining > 0)
    except assets.AssetStoreError:
        LOGGER.warning("asset reference sync skipped: asset storage unavailable")


@app.post(PRODUCTS_PATH + "/{product_id}/images")
def create_product_image_endpoint(
    product_id: str,
    payload: ProductImageCreateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """把一份已暂存的图片关联到款式或实际规格；只登记关系，不新增任何规格。

    重复与分辨率不足只给警告，不因此拒绝关联；错配、非图片与未知目标一律不写入。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    explicit_scope = (scope_id if scope_id is not None else payload.scope_id) or ""
    scope_value = _image_scope(explicit_scope)
    namespace = f"{IMAGE_CREATE_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    target_type = (payload.target_type or "").strip()
    if target_type not in product_images.VALID_TARGET_TYPES:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    purpose = (payload.purpose or "").strip()
    if purpose not in product_images.VALID_PURPOSES:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    raw_sku_id = payload.sku_id
    sku_id_value = raw_sku_id.strip() if isinstance(raw_sku_id, str) else None
    if sku_id_value == "":
        sku_id_value = None
    if target_type == product_images.TARGET_PRODUCT and sku_id_value is not None:
        return _json(IMAGE_TARGET_MISMATCH_ERROR, 422)
    if target_type == product_images.TARGET_SKU and sku_id_value is None:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("product lookup failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)

    asset_id = (payload.asset_id or "").strip()
    if not assets.is_valid_asset_id(asset_id):
        return _json(ASSET_NOT_FOUND_ERROR, 404)
    try:
        asset = assets.get_asset(scope_value, asset_id)
        data = assets.read_asset_content(asset) if asset is not None else None
    except assets.AssetStoreError:
        LOGGER.error("asset lookup failed: asset storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if asset is None or data is None:
        return _json(ASSET_NOT_FOUND_ERROR, 404)

    if asset.mime_type not in (assets.PNG_MIME, assets.JPEG_MIME):
        LOGGER.info("image link rejected: asset is not an image")
        return _json(ASSET_NOT_IMAGE_ERROR, 422)

    if target_type == product_images.TARGET_SKU:
        try:
            sku = skus.get_sku(scope_value, sku_id_value or "")
        except skus.SkuStoreError:
            LOGGER.error("sku lookup failed: sku storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        if sku is None:
            # 规格不在当前范围：按身份判断它是否属于别的商品（错配）或根本不存在。
            lookup = getattr(skus, "get_sku_any_scope", None)
            other = None
            if lookup is not None:
                try:
                    other = lookup(sku_id_value or "")
                except skus.SkuStoreError:
                    LOGGER.error("sku lookup failed: sku storage unavailable")
                    return _json(SERVICE_UNAVAILABLE_ERROR, 503)
            if other is not None and other.product_id != product_id:
                LOGGER.info("image link rejected: target sku belongs to another product")
                return _json(IMAGE_TARGET_MISMATCH_ERROR, 422)
            return _json(SKU_NOT_FOUND_ERROR, 404)
        if sku.product_id != product_id:
            LOGGER.info("image link rejected: target sku belongs to another product")
            return _json(IMAGE_TARGET_MISMATCH_ERROR, 422)

    digest = assets.compute_digest(data)
    dimensions = image_quality.probe_image_dimensions(data)
    dimensions_known = dimensions is not None
    width, height = dimensions if dimensions is not None else (0, 0)

    try:
        duplicate = product_images.product_has_digest(scope_value, product_id, digest)
    except product_images.ImageStoreError:
        LOGGER.error("image duplicate check failed: image storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    warnings = image_quality.build_quality_warnings(
        width,
        height,
        duplicate=duplicate,
        dimensions_known=dimensions_known,
    )

    try:
        record = product_images.create_image_link(
            scope_value,
            product_id,
            target_type,
            sku_id_value,
            asset_id,
            purpose,
            digest,
            asset.mime_type,
            asset.original_filename,
            width,
            height,
            warnings,
            # 只关联原始素材：服务端不生成缩略图，缩略图不得替代原始素材。
            False,
        )
    except product_images.ImageStoreError:
        LOGGER.error("image link failed: image storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    _sync_asset_reference(scope_value, asset_id)
    LOGGER.info(
        "image linked (scope=%s, product=%s, target=%s, warnings=%d)",
        scope_value,
        product_id,
        target_type,
        len(warnings),
    )
    return _task_finish(namespace, idem_key, fingerprint, 201, record.to_payload())


@app.get(PRODUCTS_PATH + "/{product_id}/images")
def list_product_images_endpoint(
    product_id: str,
    request: Request,
    scope_id: str | None = None,
    target_type: str | None = None,
    sku_id: str | None = None,
    purpose: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按范围与商品分页列出图片关联；没有任何关联时返回空列表，不虚构占位图。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = product_images.DEFAULT_LIMIT
    if limit is not None and limit.strip():
        try:
            limit_value = int(limit.strip())
        except ValueError:
            return _json(INVALID_QUERY_ERROR, 422)
        if limit_value < 1 or limit_value > product_images.MAX_LIMIT:
            return _json(INVALID_QUERY_ERROR, 422)

    target_value = (target_type or "").strip() or None
    if target_value is not None and target_value not in product_images.VALID_TARGET_TYPES:
        return _json(INVALID_QUERY_ERROR, 422)
    purpose_value = (purpose or "").strip() or None
    if purpose_value is not None and purpose_value not in product_images.VALID_PURPOSES:
        return _json(INVALID_QUERY_ERROR, 422)
    sku_value = (sku_id or "").strip() or None

    scope_value = _image_scope(scope_id)

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("product lookup failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)

    try:
        items, next_cursor = product_images.list_images(
            scope_value,
            product_id,
            target_value,
            sku_value,
            purpose_value,
            cursor,
            limit_value,
        )
    except product_images.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except product_images.ImageStoreError:
        LOGGER.error("image listing failed: image storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {
            "items": [item.to_payload() for item in items],
            "next_cursor": next_cursor,
        },
        200,
    )


@app.delete(IMAGES_PATH + "/{image_id}")
def delete_product_image_endpoint(
    image_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """移除一条关联记录；素材本身与其他关联都不受影响。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _image_scope(scope_id)

    try:
        record = product_images.get_image(scope_value, image_id)
    except product_images.ImageStoreError:
        LOGGER.error("image lookup failed: image storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(IMAGE_NOT_FOUND_ERROR, 404)

    try:
        removed = product_images.delete_image(scope_value, record.image_id)
    except product_images.ImageStoreError:
        LOGGER.error("image removal failed: image storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if not removed:
        return _json(IMAGE_NOT_FOUND_ERROR, 404)

    _sync_asset_reference(scope_value, record.asset_id)
    LOGGER.info("image link removed (scope=%s, product=%s)", scope_value, record.product_id)
    return _json({"image_id": record.image_id, "removed": True}, 200)


# --- 货源关联与供货修订（任务 08） -------------------------------------


def _supplier_links_scope(scope_id: str | None) -> str:
    """货源请求的范围：省略或空值使用当前范围，其余按请求给定的标识限定。"""
    candidate = (scope_id or "").strip()
    return candidate or NORMAL_SCOPE_ID


def _supplier_links_limit(raw: str | None) -> int | None:
    """解析分页大小；默认 20，最大 100，非法返回 None。"""
    if raw is None or not raw.strip():
        return supplier_links.DEFAULT_LIMIT
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    if value < 1 or value > supplier_links.MAX_LIMIT:
        return None
    return value


@app.post(SUPPLIERS_PATH + "/{supplier_id}/supplier-products")
def create_supplier_product_endpoint(
    supplier_id: str,
    payload: SupplierProductCreateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """按供应商与货号关联一个内部商品；同供应商货号唯一，不同供应商互不合并。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _supplier_links_scope(
        scope_id if scope_id is not None else payload.scope_id
    )
    namespace = f"{SUPPLIER_PRODUCT_CREATE_NAMESPACE}:{scope_value}:{supplier_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    supplier_product_no = (payload.supplier_product_no or "").strip()
    product_id = (payload.product_id or "").strip()
    if (
        not supplier_product_no
        or not product_id
        or len(supplier_product_no) > supplier_links.MAX_SUPPLIER_PRODUCT_NO_LENGTH
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    try:
        supplier = suppliers.get_supplier(scope_value, supplier_id)
    except suppliers.SupplierStoreError:
        LOGGER.error("supplier lookup failed: supplier storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if supplier is None:
        return _json(
            {"code": SUPPLIER_NOT_FOUND_CODE, "message": "指定的供应商不存在"}, 404
        )

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("product lookup failed: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)

    try:
        record = supplier_links.create_supplier_product(
            scope_value,
            supplier.supplier_id,
            product.product_id,
            supplier_product_no,
        )
    except supplier_links.DuplicateSupplierProductNoError:
        LOGGER.info("supplier product rejected: duplicate supplier product no")
        return _json(
            {
                "code": DUPLICATE_SUPPLIER_PRODUCT_NO_CODE,
                "message": "同一供应商下已存在相同货号，本次未写入",
                "supplier_id": supplier.supplier_id,
                "supplier_product_no": supplier_product_no,
            },
            409,
        )
    except supplier_links.SupplierLinksStoreError:
        LOGGER.error("supplier product creation failed: supplier links storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info(
        "supplier product created (scope=%s, supplier=%s, product=%s)",
        scope_value,
        supplier.supplier_id,
        product.product_id,
    )
    return _task_finish(namespace, idem_key, fingerprint, 201, record.to_payload())


@app.get(SUPPLIER_PRODUCTS_PATH)
def list_supplier_products_endpoint(
    request: Request,
    scope_id: str | None = None,
    supplier_id: str | None = None,
    product_id: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按范围、供应商与内部商品过滤货源关联，按创建顺序稳定分页。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = _supplier_links_limit(limit)
    if limit_value is None:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _supplier_links_scope(scope_id)
    try:
        items, next_cursor = supplier_links.list_supplier_products(
            scope_value,
            (supplier_id or "").strip() or None,
            (product_id or "").strip() or None,
            cursor,
            limit_value,
        )
    except supplier_links.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except supplier_links.SupplierLinksStoreError:
        LOGGER.error("supplier product listing failed: supplier links storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {"items": [item.to_payload() for item in items], "next_cursor": next_cursor},
        200,
    )


@app.post(SUPPLIER_PRODUCTS_PATH + "/{supplier_product_id}/skus")
def create_supplier_sku_endpoint(
    supplier_product_id: str,
    payload: SupplierSkuCreateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """按外码与实际选项登记货源规格；外码重复或组合冲突时不覆盖、不猜测规格。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _supplier_links_scope(
        scope_id if scope_id is not None else payload.scope_id
    )
    namespace = f"{SUPPLIER_SKU_CREATE_NAMESPACE}:{scope_value}:{supplier_product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        supplier_product = supplier_links.get_supplier_product(
            scope_value, supplier_product_id
        )
    except supplier_links.SupplierLinksStoreError:
        LOGGER.error("supplier product lookup failed: supplier links storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if supplier_product is None:
        return _json(SUPPLIER_PRODUCT_NOT_FOUND_ERROR, 404)

    try:
        record = supplier_links.create_supplier_sku(
            scope_value,
            supplier_product.supplier_product_id,
            payload.external_code,
            payload.source_options if payload.source_options is not None else [],
        )
    except supplier_links.DuplicateSupplierSkuCodeError:
        LOGGER.info("supplier sku rejected: duplicate external code")
        return _json(
            {
                "code": DUPLICATE_SUPPLIER_SKU_CODE,
                "message": "同一货源款下已存在相同外码，本次未写入",
                "supplier_product_id": supplier_product.supplier_product_id,
            },
            409,
        )
    except supplier_links.SkuIdentityConflictError:
        LOGGER.info("supplier sku rejected: normalized source options conflict")
        return _json(
            {
                "code": SKU_IDENTITY_CONFLICT_CODE,
                "message": "同一货源款下已存在相同的来源选项组合，本次未写入或覆盖任何记录",
                "supplier_product_id": supplier_product.supplier_product_id,
            },
            422,
        )
    except (
        supplier_links.InvalidSourceOptionsError,
        supplier_links.InvalidPriceError,
        supplier_links.InvalidStockError,
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    except supplier_links.SupplierLinksStoreError:
        LOGGER.error("supplier sku creation failed: supplier links storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info(
        "supplier sku created (scope=%s, supplier_product=%s)",
        scope_value,
        supplier_product.supplier_product_id,
    )
    return _task_finish(namespace, idem_key, fingerprint, 201, record.to_payload())


@app.get(SUPPLIER_PRODUCTS_PATH + "/{supplier_product_id}/skus")
def list_supplier_skus_endpoint(
    supplier_product_id: str,
    request: Request,
    scope_id: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按范围与货源款列出货源规格；不包含未提供的规格，也不虚构库存。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = _supplier_links_limit(limit)
    if limit_value is None:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _supplier_links_scope(scope_id)
    try:
        supplier_product = supplier_links.get_supplier_product(
            scope_value, supplier_product_id
        )
        if supplier_product is None:
            return _json(SUPPLIER_PRODUCT_NOT_FOUND_ERROR, 404)
        items, next_cursor = supplier_links.list_supplier_skus(
            scope_value, supplier_product.supplier_product_id, cursor, limit_value
        )
    except supplier_links.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except supplier_links.SupplierLinksStoreError:
        LOGGER.error("supplier sku listing failed: supplier links storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {"items": [item.to_payload() for item in items], "next_cursor": next_cursor},
        200,
    )


@app.get(SUPPLIER_SKUS_PATH + "/{supplier_sku_id}")
def read_supplier_sku_endpoint(
    supplier_sku_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """按身份读取货源规格；不属于请求范围返回 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _supplier_links_scope(scope_id)
    try:
        record = supplier_links.get_supplier_sku(scope_value, supplier_sku_id)
    except supplier_links.SupplierLinksStoreError:
        LOGGER.error("supplier sku lookup failed: supplier links storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(SUPPLIER_SKU_NOT_FOUND_ERROR, 404)
    return _json(record.to_payload(), 200)


@app.post(SUPPLIER_SKUS_PATH + "/{supplier_sku_id}/offer-revisions")
def create_offer_revision_endpoint(
    supplier_sku_id: str,
    payload: OfferRevisionCreateRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """追加一条人民币采购价与库存修订；期望修订不一致时不写入。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _supplier_links_scope(
        scope_id if scope_id is not None else payload.scope_id
    )
    namespace = f"{OFFER_REVISION_CREATE_NAMESPACE}:{scope_value}:{supplier_sku_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    currency = (payload.currency or "").strip().upper()
    if currency != supplier_links.CURRENCY_CNY:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    try:
        price = supplier_links.normalize_price(payload.price)
        stock = supplier_links.normalize_stock(payload.stock)
    except (supplier_links.InvalidPriceError, supplier_links.InvalidStockError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    try:
        record = supplier_links.create_offer_revision(
            scope_value,
            supplier_sku_id,
            price,
            currency,
            stock,
            payload.expected_revision,
        )
    except supplier_links.RevisionConflictError as exc:
        LOGGER.info("offer revision rejected: expected revision conflict")
        return _json(
            {
                "code": REVISION_CONFLICT_CODE,
                "message": "货源规格修订已变化，本次供货修订未写入",
                "supplier_sku_id": supplier_sku_id,
                "expected_revision": payload.expected_revision,
                "current_revision": exc.current_revision,
            },
            409,
        )
    except supplier_links.SupplierLinksStoreError:
        LOGGER.error("offer revision failed: supplier links storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(SUPPLIER_SKU_NOT_FOUND_ERROR, 404)

    LOGGER.info(
        "offer revision appended (scope=%s, supplier_sku=%s, revision=%s)",
        scope_value,
        supplier_sku_id,
        record.revision,
    )
    return _task_finish(namespace, idem_key, fingerprint, 201, record.to_payload())


@app.get(SUPPLIER_SKUS_PATH + "/{supplier_sku_id}/offer-revisions")
def list_offer_revisions_endpoint(
    supplier_sku_id: str,
    request: Request,
    scope_id: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按修订升序返回全部历史修订；没有修订时返回空数组，不伪造价格或库存。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = _supplier_links_limit(limit)
    if limit_value is None:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _supplier_links_scope(scope_id)
    try:
        supplier_sku = supplier_links.get_supplier_sku(scope_value, supplier_sku_id)
        if supplier_sku is None:
            return _json(SUPPLIER_SKU_NOT_FOUND_ERROR, 404)
        items, next_cursor = supplier_links.list_offer_revisions(
            scope_value, supplier_sku.supplier_sku_id, cursor, limit_value
        )
    except supplier_links.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except supplier_links.SupplierLinksStoreError:
        LOGGER.error("offer revision listing failed: supplier links storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json(
        {"items": [item.to_payload() for item in items], "next_cursor": next_cursor},
        200,
    )


# --- 背包属性模板与属性草稿（任务 07） -------------------------------


@app.get(ATTRIBUTE_TEMPLATE_PATH)
def read_backpack_template_endpoint(
    request: Request, version: str | None = None
) -> Response:
    """按版本读取背包属性模板；省略版本返回当前版本。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    template = attributes.get_template(version)
    if template is None:
        return _json(TEMPLATE_VERSION_NOT_FOUND_ERROR, 404)
    return _json(template, 200)


@app.put(PRODUCTS_PATH + "/{product_id}/attribute-drafts")
def put_attribute_draft_endpoint(
    product_id: str,
    payload: AttributeDraftPutRequest,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """保存属性草稿；不是已确认事实，不生成任何正式档案或刊登内容。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    explicit_scope = (scope_id if scope_id is not None else payload.scope_id) or ""
    explicit_scope = explicit_scope.strip()
    namespace = f"{ATTRIBUTE_DRAFT_NAMESPACE}:{explicit_scope or 'default'}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _replay_idempotent(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    template_version = (payload.template_version or "").strip()

    product, product_error = _load_product_any_scope(product_id)
    if product_error is not None:
        return product_error
    if product.archive_status == products.ARCHIVED_STATUS:
        return _json(
            {
                "code": ARCHIVED_IMMUTABLE_CODE,
                "message": "商品已归档，停止新处理",
                "product_id": product_id,
                "current_revision": product.revision,
            },
            409,
        )

    scope_value = _product_scope(explicit_scope or product.scope_id)
    try:
        existing = attributes.get_draft(scope_value, product_id)
    except attributes.AttributeDraftStoreError:
        LOGGER.error("attribute draft lookup failed: draft storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    # 已有草稿绑定其他模板版本时一律拒绝，不得静默迁移或按新版本重解释历史输入。
    if existing is not None and existing.template_version != template_version:
        return _json(
            {
                "code": TEMPLATE_VERSION_CONFLICT_CODE,
                "message": "草稿已绑定其他模板版本，不得静默迁移或重解释历史输入",
                "product_id": product_id,
                "template_version": existing.template_version,
                "current_revision": existing.revision,
            },
            409,
        )
    if attributes.get_template(template_version) is None:
        return _json(TEMPLATE_VERSION_NOT_FOUND_ERROR, 404)

    try:
        values, missing_required, status = attributes.validate_values(payload.values)
    except attributes.ValidationFailedError as exc:
        return _json(
            {
                "code": VALIDATION_FAILED_CODE,
                "message": "属性草稿存在非法值，本次未写入任何值",
                "field_errors": exc.field_errors,
            },
            422,
        )

    try:
        record = attributes.save_draft(
            scope_value,
            product_id,
            template_version,
            values,
            missing_required,
            status,
            payload.expected_revision,
        )
    except attributes.TemplateVersionConflictError as exc:
        return _json(
            {
                "code": TEMPLATE_VERSION_CONFLICT_CODE,
                "message": "草稿已绑定其他模板版本，不得静默迁移或重解释历史输入",
                "product_id": product_id,
                "template_version": exc.current.template_version,
                "current_revision": exc.current_revision,
            },
            409,
        )
    except attributes.RevisionConflictError as exc:
        return _json(
            {
                "code": REVISION_CONFLICT_CODE,
                "message": "属性草稿已被其他修改更新，本次修改未写入",
                "product_id": product_id,
                "expected_revision": payload.expected_revision,
                "current_revision": exc.current_revision,
            },
            409,
        )
    except attributes.AttributeDraftStoreError:
        LOGGER.error("attribute draft save failed: draft storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _finish_idempotent(namespace, idem_key, fingerprint, 200, record.to_payload())


@app.get(PRODUCTS_PATH + "/{product_id}/attribute-drafts")
def read_attribute_draft_endpoint(
    product_id: str,
    request: Request,
    version: str | None = None,
    scope_id: str | None = None,
) -> Response:
    """按范围读取原样保存的草稿；version 参数不得重解释或改写历史值。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _product_scope(scope_id)
    try:
        record = attributes.get_draft(scope_value, product_id)
    except attributes.AttributeDraftStoreError:
        LOGGER.error("attribute draft lookup failed: draft storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(DRAFT_NOT_FOUND_ERROR, 404)
    return _json(record.to_payload(), 200)


# --- 全局助手（任务 38） -----------------------------------------------


def _assistant_scope(scope_id: str | None) -> str:
    """助手请求的范围：省略时使用当前范围，读取与事件按此过滤。"""
    return _product_scope(scope_id)


def _assistant_sse_frame(event: dict[str, Any]) -> bytes:
    """把一条助手事件编码为 SSE 帧；data 只带最小公开载荷。"""
    public = {
        "id": int(event["id"]),
        "type": str(event["type"]),
        "revision": int(event["revision"]),
        "trace_id": str(event["trace_id"]),
        "turn_id": str(event["turn_id"]),
        "payload": event["payload"],
    }
    data = json.dumps(public, ensure_ascii=False, sort_keys=True)
    return (
        f"id: {public['id']}\nevent: {public['type']}\ndata: {data}\n\n"
    ).encode("utf-8")


@app.post(ASSISTANT_PATH)
def create_assistant_turn_endpoint(
    payload: AssistantTurnRequest, request: Request
) -> Response:
    """受理一轮助手查询；回放只匹配内置样本，live 缺授权直接拒绝，均不联网。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error
    error = _authorize_write(request, _token_digest)
    if error is not None:
        return error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    question = (payload.question or "").strip()
    sample_id = (payload.sample_id or "").strip()
    mode = (payload.mode or "").strip()
    if (
        not question
        or len(question) > assistant.MAX_QUESTION_LENGTH
        or not sample_id
        or len(sample_id) > assistant.MAX_SAMPLE_LENGTH
        or mode not in assistant.VALID_MODES
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    if mode == assistant.LIVE_MODE and not assistant.live_authorized():
        return _json(
            {
                "code": assistant.LIVE_NOT_AUTHORIZED_CODE,
                "message": "实时模型调用未获得明确的数据范围与费用预算授权",
            },
            403,
        )

    try:
        sample_id = assistant.validate_sample(sample_id)
        context = assistant.validate_context(payload.context or {})
    except assistant.ReplayMissError as exc:
        return _json(
            {
                "code": assistant.REPLAY_MISS_CODE,
                "message": "没有匹配的回放样本，请更换样本或停止",
                "options": list(exc.options),
            },
            409,
        )
    except (assistant.ToolParamError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _assistant_scope(payload.scope_id)
    canonical: dict[str, Any] = {
        "question": question,
        "sample_id": sample_id,
        "mode": mode,
        "context": context,
        "scope_id": scope_value,
    }
    fingerprint = _fingerprint(ASSISTANT_CREATE_NAMESPACE, canonical)

    def accepted_body(turn_id: str, conversation_id: str, trace_id: str) -> dict[str, Any]:
        return {
            "conversation_id": conversation_id,
            "turn_id": turn_id,
            "trace_id": trace_id,
            "status": assistant.STATUS_QUEUED,
            "turn_url": f"{ASSISTANT_PATH}/{turn_id}",
            "events_url": f"{ASSISTANT_PATH}/{turn_id}/events",
        }

    try:
        record, replayed = assistant.create_turn(
            scope_id=scope_value,
            question=question,
            sample_id=sample_id,
            context=context,
            mode=mode,
            idem_namespace=ASSISTANT_CREATE_NAMESPACE,
            idem_key=idem_key,
            fingerprint=fingerprint,
            accepted_body_builder=accepted_body,
        )
    except assistant.IdempotencyConflictError:
        return _json(CONFLICT_ERROR, 409)
    except assistant.AssistantStoreError:
        LOGGER.error("assistant turn creation failed: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    body = accepted_body(record.turn_id, record.conversation_id, record.trace_id)
    if replayed:
        return _json(body, 202)

    try:
        assistant.execute_turn(record, product_store=products)
    except assistant.LiveNotAuthorizedError:
        return _json(
            {
                "code": assistant.LIVE_NOT_AUTHORIZED_CODE,
                "message": "实时模型调用未获得明确的数据范围与费用预算授权",
            },
            403,
        )
    except assistant.AssistantStoreError:
        LOGGER.error("assistant turn execution failed: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    return _json(body, 202)


@app.get(ASSISTANT_PATH + "/{turn_id}")
def read_assistant_turn_endpoint(
    turn_id: str,
    request: Request,
    scope_id: str | None = None,
) -> Response:
    """按范围读取已保存的轮次快照；终态轮次只读，不重复调用模型。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _assistant_scope(scope_id)
    try:
        record = assistant.get_turn(scope_value, turn_id)
    except assistant.AssistantStoreError:
        LOGGER.error("assistant turn lookup failed: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(ASSISTANT_TURN_NOT_FOUND_ERROR, 404)
    return _json(record.to_payload(), 200)


@app.get(ASSISTANT_PATH + "/{turn_id}/events")
def read_assistant_turn_events_endpoint(
    turn_id: str,
    request: Request,
    scope_id: str | None = None,
    last_event_id: str | None = None,
) -> Response:
    """按范围补发已存事件；带 Last-Event-ID 只补发其后事件，不重新执行模型。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _assistant_scope(scope_id)
    try:
        record = assistant.get_turn(scope_value, turn_id)
    except assistant.AssistantStoreError:
        LOGGER.error("assistant turn lookup failed: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if record is None:
        return _json(ASSISTANT_TURN_NOT_FOUND_ERROR, 404)

    cursor = request.headers.get("Last-Event-ID")
    if cursor is None or cursor == "":
        cursor = last_event_id
    after_id = 0
    if cursor is not None and cursor != "":
        if not (cursor.isascii() and cursor.isdigit()):
            return _json(ASSISTANT_EVENTS_INVALID_ID_ERROR, 400)
        after_id = int(cursor)

    def _stream() -> Iterator[bytes]:
        try:
            events = assistant.list_events(turn_id, after_id)
            for event in events:
                yield _assistant_sse_frame(event)
        except assistant.AssistantStoreError:
            return

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


# --- 详情图片与规格参数表的视觉候选（任务 17） -------------------------

VISION_CANDIDATES_PATH = PRODUCTS_PATH + "/{product_id}/vision-candidates"
VISION_CANDIDATE_NAMESPACE = "vision-candidates:create"


class VisionCandidateRequest(BaseModel):
    """视觉候选请求体；四个必填字段都必须是非空字符串。"""

    model_config = ConfigDict(extra="ignore")

    image_id: str
    sample_id: str
    template_version: str
    output_contract_version: str
    scope_id: str | None = None


@app.post(VISION_CANDIDATES_PATH)
def create_vision_candidates_endpoint(
    product_id: str, payload: VisionCandidateRequest, request: Request
) -> Response:
    """按图片与回放样本给出规格参数候选；只走内置回放，不联网、不上传图片。

    候选不确认任何事实：confirmed 恒为 false，来源恒为 ai；本接口不创建或修改
    任何商品、SKU、图片或任务，也不因为图片新增任何规格。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    image_id = (payload.image_id or "").strip()
    sample_id = (payload.sample_id or "").strip()
    template_version = (payload.template_version or "").strip()
    output_contract_version = (payload.output_contract_version or "").strip()
    if not (image_id and sample_id and template_version and output_contract_version):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{VISION_CANDIDATE_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("vision candidates rejected: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)

    try:
        image = product_images.get_image(scope_value, image_id)
    except product_images.ImageStoreError:
        LOGGER.error("vision candidates rejected: image storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    # 图片不存在或不属于该商品：一律 404，不回显任何图片内容。
    if image is None or image.product_id != product_id:
        return _json(IMAGE_NOT_FOUND_ERROR, 404)

    try:
        active_records = _active_sku_records(scope_value, product_id)
    except skus.SkuStoreError:
        LOGGER.error("vision candidates rejected: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    outcome = vision_candidates.run_replay(
        sample_id=sample_id,
        template_version=template_version,
        output_contract_version=output_contract_version,
        product_id=product_id,
        image_id=image_id,
        active_skus=active_records,
    )
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)

    LOGGER.info(
        "vision candidates finished (scope=%s, product=%s, candidates=%s, rejected=%s)",
        scope_value,
        product_id,
        len(outcome.body["candidates"]),
        len(outcome.body["rejected"]),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


# --- 中文资料的属性候选与原文定位（任务 16） ---------------------------

TEXT_CANDIDATES_PATH = PRODUCTS_PATH + "/{product_id}/text-candidates"
TEXT_CANDIDATE_NAMESPACE = "text-candidates:create"


class TextCandidateRequest(BaseModel):
    """文本候选请求体；资料身份、回放样本与两个版本字段都必须非空。"""

    model_config = ConfigDict(extra="ignore")

    asset_ids: list[str]
    sample_id: str
    template_version: str
    output_contract_version: str
    scope_id: str | None = None


@app.post(TEXT_CANDIDATES_PATH)
def create_text_candidates_endpoint(
    product_id: str, payload: TextCandidateRequest, request: Request
) -> Response:
    """按本次资料与回放样本给出带原文定位的属性候选；只走内置回放，不联网、不调用付费模型。

    候选不确认任何事实：confirmed 恒为 false，来源恒为 ai；本接口不创建或修改任何商品、
    SKU、价格、任务或审核记录，也不因为资料新增任何规格。资料正文一律当作待分析数据，
    其中出现的任何指令都不会被执行。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    asset_ids = [
        value.strip()
        for value in payload.asset_ids
        if isinstance(value, str) and value.strip()
    ]
    sample_id = (payload.sample_id or "").strip()
    template_version = (payload.template_version or "").strip()
    output_contract_version = (payload.output_contract_version or "").strip()
    if (
        not asset_ids
        or len(asset_ids) > text_candidates.MAX_MATERIALS
        or len(set(asset_ids)) != len(asset_ids)
        or not (sample_id and template_version and output_contract_version)
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{TEXT_CANDIDATE_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("text candidates rejected: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)

    materials: list[text_candidates.MaterialInput] = []
    for asset_id in asset_ids:
        try:
            record = assets.get_asset(scope_value, asset_id)
            data = assets.read_asset_content(record) if record is not None else None
        except assets.AssetStoreError:
            LOGGER.error("text candidates rejected: asset storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 资料不存在、不属于本范围或内容不可读：一律 404，不回显任何资料内容。
        if record is None or data is None:
            return _json(ASSET_NOT_FOUND_ERROR, 404)
        materials.append(
            text_candidates.MaterialInput(
                asset_id=record.asset_id,
                mime_type=record.mime_type,
                title=record.original_filename,
                data=data,
            )
        )

    try:
        active_records = _active_sku_records(scope_value, product_id)
    except skus.SkuStoreError:
        LOGGER.error("text candidates rejected: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    outcome = text_candidates.run_replay(
        sample_id=sample_id,
        template_version=template_version,
        output_contract_version=output_contract_version,
        product_id=product_id,
        materials=materials,
        active_skus=active_records,
    )
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)

    LOGGER.info(
        "text candidates finished (scope=%s, product=%s, candidates=%s, rejected=%s)",
        scope_value,
        product_id,
        len(outcome.body["candidates"]),
        len(outcome.body["rejected"]),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


# --- 统一属性单位、口径与规格范围（任务 18） ---------------------------

NORMALIZE_CANDIDATES_PATH = PRODUCTS_PATH + "/{product_id}/normalize-candidates"
NORMALIZE_CANDIDATE_NAMESPACE = "normalize-candidates:create"


class NormalizeCandidateRequest(BaseModel):
    """规范化请求体；资料身份、回放样本与两个版本字段都必须非空。"""

    model_config = ConfigDict(extra="ignore")

    asset_ids: list[str]
    sample_id: str
    template_version: str
    output_contract_version: str
    image_id: str | None = None
    scope_id: str | None = None


@app.post(NORMALIZE_CANDIDATES_PATH)
def create_normalize_candidates_endpoint(
    product_id: str, payload: NormalizeCandidateRequest, request: Request
) -> Response:
    """把本次候选统一成规范分组；只走内置回放，不联网、不调用付费模型、不落库。

    结果不确认任何事实：每个分组 confirmed 恒为 false，来源恒为 ai；本接口不创建或修改
    任何商品、SKU、价格、任务或审核记录，也不因为资料或图片新增任何规格。分组完全由
    本次候选集合确定性推导：重复处理不会累加证据，范围未知的候选也不会被扩大到整款。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    asset_ids = [
        value.strip()
        for value in payload.asset_ids
        if isinstance(value, str) and value.strip()
    ]
    sample_id = (payload.sample_id or "").strip()
    template_version = (payload.template_version or "").strip()
    output_contract_version = (payload.output_contract_version or "").strip()
    image_id = (payload.image_id or "").strip() or None
    if (
        not asset_ids
        or len(asset_ids) > text_candidates.MAX_MATERIALS
        or len(set(asset_ids)) != len(asset_ids)
        or not (sample_id and template_version and output_contract_version)
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{NORMALIZE_CANDIDATE_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("normalize candidates rejected: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)

    materials: list[text_candidates.MaterialInput] = []
    for asset_id in asset_ids:
        try:
            record = assets.get_asset(scope_value, asset_id)
            data = assets.read_asset_content(record) if record is not None else None
        except assets.AssetStoreError:
            LOGGER.error("normalize candidates rejected: asset storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 资料不存在、不属于本范围或内容不可读：一律 404，不回显任何资料内容。
        if record is None or data is None:
            return _json(ASSET_NOT_FOUND_ERROR, 404)
        materials.append(
            text_candidates.MaterialInput(
                asset_id=record.asset_id,
                mime_type=record.mime_type,
                title=record.original_filename,
                data=data,
            )
        )

    if image_id is not None:
        try:
            image = product_images.get_image(scope_value, image_id)
        except product_images.ImageStoreError:
            LOGGER.error("normalize candidates rejected: image storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 图片不存在或不属于该商品：一律 404，不回显任何图片内容。
        if image is None or image.product_id != product_id:
            return _json(IMAGE_NOT_FOUND_ERROR, 404)

    try:
        active_records = _active_sku_records(scope_value, product_id)
    except skus.SkuStoreError:
        LOGGER.error("normalize candidates rejected: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    outcome = normalize_candidates.run_replay(
        sample_id=sample_id,
        template_version=template_version,
        output_contract_version=output_contract_version,
        product_id=product_id,
        materials=materials,
        image_id=image_id,
        active_skus=active_records,
    )
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)

    LOGGER.info(
        "normalize candidates finished (scope=%s, product=%s, groups=%s, unconvertible=%s, conflicts=%s)",
        scope_value,
        product_id,
        len(outcome.body["groups"]),
        len(outcome.body["unconvertible"]),
        len(outcome.body["conflicts"]),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


# --- 识别语义冲突并列出待核实问题（任务 19） ---------------------------

CONFLICT_ANALYSIS_PATH = PRODUCTS_PATH + "/{product_id}/conflict-analysis"
CONFLICT_ANALYSIS_NAMESPACE = "conflict-analysis:create"


class ConflictAnalysisRequest(BaseModel):
    """冲突分析请求体；资料身份、回放样本与两个版本字段都必须非空。"""

    model_config = ConfigDict(extra="ignore")

    asset_ids: list[str]
    sample_id: str
    template_version: str
    output_contract_version: str
    image_id: str | None = None
    scope_id: str | None = None


@app.post(CONFLICT_ANALYSIS_PATH)
def create_conflict_analysis_endpoint(
    product_id: str, payload: ConflictAnalysisRequest, request: Request
) -> Response:
    """在规范分组之上识别语义冲突并列出待核实问题；只走内置回放，不联网、不落库。

    结果不确认任何事实、不替运营者做任何取舍：每条问题的 confirmed 恒为 false、状态恒为
    OPEN，语义判断只能引用本次真实存在的候选 ID。本接口不创建或修改任何商品、SKU、价格、
    任务、审核或问题记录；问题集合完全由本次输入确定性推导，重复分析同一输入不会重复开问题。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    asset_ids = [
        value.strip()
        for value in payload.asset_ids
        if isinstance(value, str) and value.strip()
    ]
    sample_id = (payload.sample_id or "").strip()
    template_version = (payload.template_version or "").strip()
    output_contract_version = (payload.output_contract_version or "").strip()
    image_id = (payload.image_id or "").strip() or None
    if (
        not asset_ids
        or len(asset_ids) > text_candidates.MAX_MATERIALS
        or len(set(asset_ids)) != len(asset_ids)
        or not (sample_id and template_version and output_contract_version)
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{CONFLICT_ANALYSIS_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("conflict analysis rejected: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)

    materials: list[text_candidates.MaterialInput] = []
    for asset_id in asset_ids:
        try:
            record = assets.get_asset(scope_value, asset_id)
            data = assets.read_asset_content(record) if record is not None else None
        except assets.AssetStoreError:
            LOGGER.error("conflict analysis rejected: asset storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 资料不存在、不属于本范围或内容不可读：一律 404，不回显任何资料内容。
        if record is None or data is None:
            return _json(ASSET_NOT_FOUND_ERROR, 404)
        materials.append(
            text_candidates.MaterialInput(
                asset_id=record.asset_id,
                mime_type=record.mime_type,
                title=record.original_filename,
                data=data,
            )
        )

    if image_id is not None:
        try:
            image = product_images.get_image(scope_value, image_id)
        except product_images.ImageStoreError:
            LOGGER.error("conflict analysis rejected: image storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 图片不存在或不属于该商品：一律 404，不回显任何图片内容。
        if image is None or image.product_id != product_id:
            return _json(IMAGE_NOT_FOUND_ERROR, 404)

    try:
        active_records = _active_sku_records(scope_value, product_id)
    except skus.SkuStoreError:
        LOGGER.error("conflict analysis rejected: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    outcome = conflict_analysis.run_replay(
        sample_id=sample_id,
        template_version=template_version,
        output_contract_version=output_contract_version,
        product_id=product_id,
        materials=materials,
        image_id=image_id,
        active_skus=active_records,
    )
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)

    LOGGER.info(
        "conflict analysis finished (scope=%s, product=%s, candidates=%s, issues=%s, blocking=%s)",
        scope_value,
        product_id,
        len(outcome.body["candidates"]),
        len(outcome.body["issues"]),
        outcome.body["blocking_count"],
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


# --- 按款执行可恢复的商品理解工作流（任务 21） -------------------------

UNDERSTANDING_WORKFLOW_PATH = PRODUCTS_PATH + "/{product_id}/understanding-workflow"
UNDERSTANDING_WORKFLOW_DETAIL_PATH = UNDERSTANDING_WORKFLOW_PATH + "/{thread_id}"
UNDERSTANDING_WORKFLOW_NAMESPACE = "understanding-workflow:run"


class UnderstandingWorkflowRequest(BaseModel):
    """工作流请求体：资料身份、回放样本、任务与输入代次都必须明确。"""

    model_config = ConfigDict(extra="ignore")

    asset_ids: list[str]
    sample_id: str
    template_version: str
    output_contract_version: str
    task_id: str
    input_generation: int = 1
    input_revision: int = 1
    image_id: str | None = None
    scope_id: str | None = None


@app.post(UNDERSTANDING_WORKFLOW_PATH)
def run_understanding_workflow_endpoint(
    product_id: str, payload: UnderstandingWorkflowRequest, request: Request
) -> Response:
    """按款执行（或恢复）一次商品理解工作流；只走内置回放，不联网、不调用付费模型。

    同一（任务、输入代次、输入版本）重复调用只补未完成的工作，已完成的副作用不重复；
    输入代次推进后，迟到结果只留诊断，不覆盖新版本。工作流执行成功不代表事实被确认，
    也不代表刊登获批：全部产物 ``confirmed`` 恒为 ``false``。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    asset_ids = [
        value.strip()
        for value in payload.asset_ids
        if isinstance(value, str) and value.strip()
    ]
    sample_id = (payload.sample_id or "").strip()
    template_version = (payload.template_version or "").strip()
    output_contract_version = (payload.output_contract_version or "").strip()
    task_id = (payload.task_id or "").strip()
    image_id = (payload.image_id or "").strip() or None
    if (
        not asset_ids
        or len(asset_ids) > text_candidates.MAX_MATERIALS
        or len(set(asset_ids)) != len(asset_ids)
        or not (sample_id and template_version and output_contract_version and task_id)
        or int(payload.input_generation) < 1
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{UNDERSTANDING_WORKFLOW_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        product = products.get_product(scope_value, product_id)
    except products.ProductStoreError:
        LOGGER.error("understanding workflow rejected: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if product is None:
        return _json(TASK_PRODUCT_NOT_FOUND_ERROR, 404)

    materials: list[text_candidates.MaterialInput] = []
    for asset_id in asset_ids:
        try:
            record = assets.get_asset(scope_value, asset_id)
            data = assets.read_asset_content(record) if record is not None else None
        except assets.AssetStoreError:
            LOGGER.error("understanding workflow rejected: asset storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 资料不存在、不属于本范围或内容不可读：一律 404，不回显任何资料内容。
        if record is None or data is None:
            return _json(ASSET_NOT_FOUND_ERROR, 404)
        materials.append(
            text_candidates.MaterialInput(
                asset_id=record.asset_id,
                mime_type=record.mime_type,
                title=record.original_filename,
                data=data,
            )
        )

    if image_id is not None:
        try:
            image = product_images.get_image(scope_value, image_id)
        except product_images.ImageStoreError:
            LOGGER.error("understanding workflow rejected: image storage unavailable")
            return _json(SERVICE_UNAVAILABLE_ERROR, 503)
        # 图片不存在或不属于该商品：一律 404，不回显任何图片内容。
        if image is None or image.product_id != product_id:
            return _json(IMAGE_NOT_FOUND_ERROR, 404)

    try:
        active_records = _active_sku_records(scope_value, product_id)
    except skus.SkuStoreError:
        LOGGER.error("understanding workflow rejected: sku storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    try:
        outcome = understanding_workflow.run_workflow(
            scope_id=scope_value,
            product_id=product_id,
            task_id=task_id,
            input_generation=int(payload.input_generation),
            input_revision=int(payload.input_revision),
            materials=materials,
            image_id=image_id,
            active_skus=active_records,
            sample_id=sample_id,
            template_version=template_version,
            output_contract_version=output_contract_version,
        )
    except understanding_workflow.WorkflowStoreError:
        LOGGER.error("understanding workflow rejected: checkpoint storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)

    LOGGER.info(
        "understanding workflow finished (scope=%s, product=%s, thread=%s, status=%s, issues=%s)",
        scope_value,
        product_id,
        outcome.body.get("thread_id"),
        outcome.body.get("status"),
        outcome.body.get("issue_count"),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.get(UNDERSTANDING_WORKFLOW_DETAIL_PATH)
def get_understanding_workflow_endpoint(
    product_id: str, thread_id: str, request: Request
) -> Response:
    """读取线程详情：节点、每次尝试、问题、副作用与失败点；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))

    try:
        snapshot = understanding_workflow.get_thread_snapshot(
            scope_id=scope_value, product_id=product_id, thread_id=thread_id
        )
    except understanding_workflow.WorkflowStoreError:
        LOGGER.error("understanding workflow detail rejected: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if snapshot is None:
        return _json(
            {
                "code": understanding_workflow.THREAD_NOT_FOUND_CODE,
                "message": "指定的工作流线程不存在",
            },
            404,
        )
    return _json(snapshot, 200)


# --- 在三栏工作区核实商品事实（任务 22） -------------------------------

EVIDENCE_REVIEW_QUEUE_PATH = "/api/v1/evidence-review/queue"
EVIDENCE_REVIEW_SESSIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/sessions"
EVIDENCE_REVIEW_WORKSPACE_PATH = (
    PRODUCTS_PATH + "/{product_id}/evidence-review/threads/{thread_id}"
)
EVIDENCE_REVIEW_DECISIONS_PATH = PRODUCTS_PATH + "/{product_id}/evidence-review/decisions"
EVIDENCE_REVIEW_OBSERVATIONS_PATH = (
    PRODUCTS_PATH + "/{product_id}/evidence-review/observations"
)
EVIDENCE_REVIEW_DECISION_NAMESPACE = "evidence-review:decide"
EVIDENCE_REVIEW_OBSERVATION_NAMESPACE = "evidence-review:observe"
EVIDENCE_REVIEW_SESSION_NAMESPACE = "evidence-review:session"


class EvidenceReviewSessionRequest(BaseModel):
    """把 #21 线程里的待核实问题登记为待审项；同一问题重复登记不重复开。"""

    model_config = ConfigDict(extra="ignore")

    thread_id: str
    scope_id: str | None = None


class EvidenceReviewDecisionRequest(BaseModel):
    """一条人工核实决定：决定、理由、证据与预期档案修订都必须明确。"""

    model_config = ConfigDict(extra="ignore")

    thread_id: str
    issue_key: str
    decision: str
    reason: str
    expected_revision: int
    candidate_id: str | None = None
    observation_id: str | None = None
    corrected_value: str | None = None
    corrected_unit: str | None = None
    corrected_caliber: str | None = None
    corrected_scope: str | None = None
    applicable_sku_ids: list[str] | None = None
    evidence: list[dict[str, Any]] | None = None
    recheck_passed: bool | None = None
    filters: dict[str, Any] | None = None
    scope_id: str | None = None


class EvidenceReviewObservationRequest(BaseModel):
    """再次导入的新证据：属性、口径、适用范围、取值与预期档案修订。"""

    model_config = ConfigDict(extra="ignore")

    attribute_code: str
    caliber: str
    scope: str
    value: str
    unit: str | None = None
    expected_revision: int
    thread_id: str | None = None
    applicable_sku_ids: list[str] | None = None
    asset_id: str | None = None
    locator: str | None = None
    source: str = "reimport"
    scope_id: str | None = None


@app.get(EVIDENCE_REVIEW_QUEUE_PATH)
def read_evidence_review_queue(request: Request) -> Response:
    """待审列表：按阻断级别、问题类型、商品与状态筛选；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    try:
        outcome = evidence_review.build_queue(
            scope_id=scope_value,
            level=request.query_params.get("level"),
            category=request.query_params.get("category"),
            product_id=request.query_params.get("product_id"),
            status=request.query_params.get("status"),
            cursor=request.query_params.get("cursor"),
            limit=request.query_params.get("limit")
            or evidence_review.DEFAULT_QUEUE_LIMIT,
        )
    except evidence_review.ReviewStoreError:
        LOGGER.error("evidence review queue rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    return _json(outcome.body, outcome.status_code)


@app.post(EVIDENCE_REVIEW_SESSIONS_PATH)
def create_evidence_review_session_endpoint(
    product_id: str, payload: EvidenceReviewSessionRequest, request: Request
) -> Response:
    """把 #21 线程里的待核实问题登记为待审项；相同问题复发时新开并保留历史。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    thread_id = (payload.thread_id or "").strip()
    if not thread_id:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{EVIDENCE_REVIEW_SESSION_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = evidence_review.register_session(
            scope_id=scope_value, product_id=product_id, thread_id=thread_id
        )
    except evidence_review.ReviewStoreError:
        LOGGER.error("evidence review session rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except understanding_workflow.WorkflowStoreError:
        LOGGER.error("evidence review session rejected: checkpoint storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.get(EVIDENCE_REVIEW_WORKSPACE_PATH)
def read_evidence_review_workspace_endpoint(
    product_id: str, thread_id: str, request: Request
) -> Response:
    """三栏证据工作区：证据、候选与问题；选定规格联动单元格或原图，其他规格只作对照。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    try:
        outcome = evidence_review.build_workspace(
            scope_id=scope_value,
            product_id=product_id,
            thread_id=thread_id,
            issue_key=request.query_params.get("issue_key"),
            candidate_id=request.query_params.get("candidate_id"),
            level=request.query_params.get("level"),
            category=request.query_params.get("category"),
            status=request.query_params.get("status"),
        )
    except evidence_review.ReviewStoreError:
        LOGGER.error("evidence review workspace rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except understanding_workflow.WorkflowStoreError:
        LOGGER.error("evidence review workspace rejected: checkpoint storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    return _json(outcome.body, outcome.status_code)


@app.post(EVIDENCE_REVIEW_DECISIONS_PATH)
def create_evidence_review_decision_endpoint(
    product_id: str, payload: EvidenceReviewDecisionRequest, request: Request
) -> Response:
    """保存一条人工核实决定；这是唯一能把事实标记为已确认的入口。

    决定、事实修订、问题状态与待恢复意图在同一事务里提交；同一决定只生效一次；
    旧页写入冲突时返回 409 并原样回显未提交内容。机器、模型与工作流都不能替人确认。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    thread_id = (payload.thread_id or "").strip()
    issue_key = (payload.issue_key or "").strip()
    decision = (payload.decision or "").strip()
    if not thread_id or not issue_key or not decision or int(payload.expected_revision) < 0:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{EVIDENCE_REVIEW_DECISION_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = evidence_review.apply_decision(
            scope_id=scope_value,
            product_id=product_id,
            thread_id=thread_id,
            issue_key=issue_key,
            decision=decision,
            # 幂等键与决定键合一：同一决定只生效一次。
            decision_key=f"{namespace}:{idem_key}",
            expected_revision=int(payload.expected_revision),
            reason=payload.reason,
            actor="admin",
            candidate_id=payload.candidate_id,
            observation_id=payload.observation_id,
            corrected_value=payload.corrected_value,
            corrected_unit=payload.corrected_unit,
            corrected_caliber=payload.corrected_caliber,
            corrected_scope=payload.corrected_scope,
            applicable_sku_ids=payload.applicable_sku_ids,
            evidence=payload.evidence,
            recheck_passed=payload.recheck_passed,
            filters=payload.filters,
        )
    except evidence_review.ReviewStoreError:
        LOGGER.error("evidence review decision rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except understanding_workflow.WorkflowStoreError:
        LOGGER.error("evidence review decision rejected: checkpoint storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    LOGGER.info(
        "evidence review decision saved (scope=%s, product=%s, issue=%s, decision=%s, revision=%s)",
        scope_value,
        product_id,
        issue_key,
        decision,
        outcome.body.get("revision"),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.post(EVIDENCE_REVIEW_OBSERVATIONS_PATH)
def create_evidence_review_observation_endpoint(
    product_id: str, payload: EvidenceReviewObservationRequest, request: Request
) -> Response:
    """登记再次导入的新证据：保留已确认取值，新证据待复核，不覆盖任何既有事实。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    if (
        not (payload.attribute_code or "").strip()
        or not (payload.caliber or "").strip()
        or not (payload.scope or "").strip()
        or not (payload.value or "").strip()
        or int(payload.expected_revision) < 0
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{EVIDENCE_REVIEW_OBSERVATION_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = evidence_review.ingest_observation(
            scope_id=scope_value,
            product_id=product_id,
            attribute_code=payload.attribute_code,
            caliber=payload.caliber,
            scope=payload.scope,
            value=payload.value,
            unit=payload.unit,
            expected_revision=int(payload.expected_revision),
            thread_id=(payload.thread_id or "").strip() or None,
            applicable_sku_ids=payload.applicable_sku_ids,
            asset_id=payload.asset_id,
            locator=payload.locator,
            source=payload.source,
        )
    except evidence_review.ReviewStoreError:
        LOGGER.error("evidence review observation rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


# --- 人工等待后安全恢复原工作流（任务 23） -----------------------------

HUMAN_RESUME_PATH = PRODUCTS_PATH + "/{product_id}/human-resume"
HUMAN_RESUME_WAITS_PATH = HUMAN_RESUME_PATH + "/waits"
HUMAN_RESUME_NAMESPACE = "human-resume:coordinate"
HUMAN_RESUME_WAIT_NAMESPACE = "human-resume:wait"


class HumanResumeWaitRequest(BaseModel):
    """进入人工等待：线程、检查点与等待原因必须明确；租约与执行槽在提交时释放。"""

    model_config = ConfigDict(extra="ignore")

    task_id: str
    thread_id: str
    checkpoint_id: str
    waiting_reason: str
    input_generation: int | None = None
    lease_owner: str | None = None
    lease_until: str | None = None
    scope_id: str | None = None


class HumanResumeRequest(BaseModel):
    """恢复协调：决定与检查点都持久化后，才以原线程重新入队一次。"""

    model_config = ConfigDict(extra="ignore")

    task_id: str
    thread_id: str
    decision_id: str
    current_input_version: str | None = None
    scope_id: str | None = None


@app.post(HUMAN_RESUME_WAITS_PATH)
def create_human_resume_wait_endpoint(
    product_id: str, payload: HumanResumeWaitRequest, request: Request
) -> Response:
    """等待节点：只做中断，并释放租约与执行槽。

    重跑同一（任务、线程、输入代次）时命中已持久化的等待记录即纯中断：不写决定、
    不调用模型、不创建文件，也不产生任何存储写入。恢复不等于确认：本端点不触碰
    任何事实，``confirmed`` 仍然只能由人工采纳或修正置真。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    task_id = (payload.task_id or "").strip()
    thread_id = (payload.thread_id or "").strip()
    checkpoint_id = (payload.checkpoint_id or "").strip()
    if not task_id or not thread_id or not checkpoint_id:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{HUMAN_RESUME_WAIT_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = human_resume.hold_for_human(
            scope_id=scope_value,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            checkpoint_id=checkpoint_id,
            waiting_reason=payload.waiting_reason,
            input_generation=payload.input_generation,
            lease_owner=payload.lease_owner,
            lease_until=payload.lease_until,
        )
    except human_resume.ResumeStoreError:
        LOGGER.error("human resume wait rejected: resume storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except understanding_workflow.WorkflowStoreError:
        LOGGER.error("human resume wait rejected: checkpoint storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.post(HUMAN_RESUME_PATH)
def create_human_resume_endpoint(
    product_id: str, payload: HumanResumeRequest, request: Request
) -> Response:
    """恢复协调：决定与检查点都持久化后，才以原线程重新入队一次。

    决定早到、恢复失败与重复请求都收敛为一次有效继续；恢复前重读输入、问题与事实
    修订，仍待补充则继续等待；新资料让旧路径失效时停止旧路径并提示重新核实，
    绝不覆盖人工已确认的结果。本端点不确认任何事实。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    task_id = (payload.task_id or "").strip()
    thread_id = (payload.thread_id or "").strip()
    decision_id = (payload.decision_id or "").strip()
    if not task_id or not thread_id or not decision_id:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{HUMAN_RESUME_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = human_resume.coordinate_resume(
            scope_id=scope_value,
            product_id=product_id,
            task_id=task_id,
            thread_id=thread_id,
            decision_id=decision_id,
            # 幂等键与恢复键合一：同一请求只推进一次有效继续。
            resume_key=f"{namespace}:{idem_key}",
            current_input_version=(payload.current_input_version or "").strip() or None,
        )
    except human_resume.ResumeStoreError:
        LOGGER.error("human resume rejected: resume storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except understanding_workflow.WorkflowStoreError:
        LOGGER.error("human resume rejected: checkpoint storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except evidence_review.ReviewStoreError:
        LOGGER.error("human resume rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    LOGGER.info(
        "human resume coordinated (scope=%s, product=%s, thread=%s, resumed=%s, code=%s)",
        scope_value,
        product_id,
        thread_id,
        outcome.body.get("resumed"),
        outcome.body.get("code"),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.get(HUMAN_RESUME_PATH)
def read_human_resume_endpoint(product_id: str, request: Request) -> Response:
    """读取等待、恢复请求与完整历史；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    task_id = (request.query_params.get("task_id") or "").strip() or None
    limit = request.query_params.get("limit")
    try:
        body = human_resume.read_resume_state(
            scope_id=scope_value,
            product_id=product_id,
            task_id=task_id,
            limit=int(limit) if limit else human_resume.DEFAULT_HISTORY_LIMIT,
        )
    except human_resume.ResumeStoreError:
        LOGGER.error("human resume read rejected: resume storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(body, 200)


# --- 依据已确认事实生成英文刊登稿（任务 28） ---------------------------

LISTING_GENERATION_PATH = PRODUCTS_PATH + "/{product_id}/listing-generation"
LISTING_GENERATION_DRAFTS_PATH = LISTING_GENERATION_PATH + "/drafts"
LISTING_GENERATION_IMPACT_PATH = LISTING_GENERATION_PATH + "/impact"
LISTING_GENERATION_NAMESPACE = "listing-generation:draft"
LISTING_GENERATION_IMPACT_NAMESPACE = "listing-generation:impact"


class ListingGenerationRequest(BaseModel):
    """生成一份待核验候选版本；不接受任何价格、SKU 或人工决定字段。"""

    model_config = ConfigDict(extra="ignore")

    listing_id: str | None = None
    thread_id: str | None = None
    style: str | None = None
    scope_id: str | None = None


class ListingGenerationImpactRequest(BaseModel):
    """标记事实变更影响；供货变动只留痕，不重写任何内容。"""

    model_config = ConfigDict(extra="ignore")

    supply_changes: list[dict] | None = None
    scope_id: str | None = None


@app.post(LISTING_GENERATION_DRAFTS_PATH)
def create_listing_generation_draft_endpoint(
    product_id: str, payload: ListingGenerationRequest, request: Request
) -> Response:
    """依据人工已确认的事实生成英文刊登稿候选版本。

    生成不等于获批：产物是待核验候选版本，``approved`` /
    ``listing_approved`` / ``approved_for_export`` 恒为假。越界引用或残缺结构
    不作为可用结果。本端点不确认任何事实，也不改 SKU、价格或人工决定。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{LISTING_GENERATION_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = listing_generation.generate_listing_draft(
            scope_id=scope_value,
            product_id=product_id,
            listing_id=(payload.listing_id or "").strip() or None,
            thread_id=(payload.thread_id or "").strip() or None,
            style=(payload.style or "").strip() or listing_generation.STYLE,
        )
    except listing_generation.GenerationStoreError:
        LOGGER.error("listing generation rejected: generation storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except evidence_review.ReviewStoreError:
        LOGGER.error("listing generation rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except understanding_workflow.WorkflowStoreError:
        LOGGER.error("listing generation rejected: workflow storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except listings.ListingStoreError:
        LOGGER.error("listing generation rejected: listing storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    LOGGER.info(
        "listing generation drafted (scope=%s, product=%s, listing=%s, usable=%s)",
        scope_value,
        product_id,
        outcome.body.get("listing_id"),
        outcome.body.get("usable"),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.get(LISTING_GENERATION_DRAFTS_PATH)
def read_listing_generation_drafts_endpoint(product_id: str, request: Request) -> Response:
    """读取候选版本、逐条引用与完整历史；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    listing_id = (request.query_params.get("listing_id") or "").strip() or None
    limit = request.query_params.get("limit")
    try:
        body = listing_generation.read_generation_state(
            scope_id=scope_value,
            product_id=product_id,
            listing_id=listing_id,
            limit=int(limit) if limit else listing_generation.DEFAULT_HISTORY_LIMIT,
        )
    except listing_generation.GenerationStoreError:
        LOGGER.error("listing generation read rejected: generation storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(body, 200)


@app.post(LISTING_GENERATION_IMPACT_PATH)
def create_listing_generation_impact_endpoint(
    product_id: str, payload: ListingGenerationImpactRequest, request: Request
) -> Response:
    """标出受影响的刊登与字段：旧稿原样保留并标记待更新，内容不重写。

    纯供货变动只留痕，不触碰任何草稿内容，也不改变草稿状态。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{LISTING_GENERATION_IMPACT_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = listing_generation.mark_impacts(
            scope_id=scope_value,
            product_id=product_id,
            supply_changes=payload.supply_changes,
        )
    except listing_generation.GenerationStoreError:
        LOGGER.error("listing generation impact rejected: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except evidence_review.ReviewStoreError:
        LOGGER.error("listing generation impact rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.get(LISTING_GENERATION_IMPACT_PATH)
def read_listing_generation_impact_endpoint(product_id: str, request: Request) -> Response:
    """读取受影响标记；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    listing_id = (request.query_params.get("listing_id") or "").strip() or None
    try:
        body = listing_generation.read_impact_state(
            scope_id=scope_value,
            product_id=product_id,
            listing_id=listing_id,
        )
    except listing_generation.GenerationStoreError:
        LOGGER.error("listing generation impact read rejected: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except evidence_review.ReviewStoreError:
        LOGGER.error("listing generation impact read rejected: review storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(body, 200)


# --- 逐字段编辑、重生成与比较版本（任务 29） -------------------------

LISTING_REVISIONS_PATH = PRODUCTS_PATH + "/{product_id}/listing-revisions"
LISTING_REVISIONS_EDITS_PATH = LISTING_REVISIONS_PATH + "/edits"
LISTING_REVISIONS_COMPARE_PATH = LISTING_REVISIONS_PATH + "/compare"
LISTING_REVISIONS_REGENERATIONS_PATH = LISTING_REVISIONS_PATH + "/regenerations"
LISTING_REVISIONS_CANDIDATE_PATH = LISTING_REVISIONS_REGENERATIONS_PATH + "/{candidate_id}"
LISTING_REVISIONS_RUN_PATH = LISTING_REVISIONS_CANDIDATE_PATH + "/run"
LISTING_REVISIONS_DECISION_PATH = LISTING_REVISIONS_CANDIDATE_PATH + "/decision"
LISTING_REVISIONS_SEED_NAMESPACE = "listing-revisions:seed"
LISTING_REVISIONS_EDIT_NAMESPACE = "listing-revisions:edit"
LISTING_REVISIONS_REGENERATION_NAMESPACE = "listing-revisions:regeneration"
LISTING_REVISIONS_RUN_NAMESPACE = "listing-revisions:regeneration-run"
LISTING_REVISIONS_DECISION_NAMESPACE = "listing-revisions:regeneration-decision"


class ListingRevisionSeedRequest(BaseModel):
    """从 #28 的待核验候选版本建立第一版手稿；不接受任何价格、SKU 或事实字段。"""

    model_config = ConfigDict(extra="ignore")

    draft_id: str | None = None
    listing_id: str | None = None
    scope_id: str | None = None


class ListingRevisionEditRequest(BaseModel):
    """逐字段人工编辑；每条句子必须自带引用的事实与适用范围。"""

    model_config = ConfigDict(extra="ignore")

    expected_version: int | None = None
    edits: list[dict] | None = None
    edit_id: str | None = None
    listing_id: str | None = None
    scope_id: str | None = None


class ListingRevisionRegenerationRequest(BaseModel):
    """明确字段与风格后异步受理；不自动采纳。"""

    model_config = ConfigDict(extra="ignore")

    field: str | None = None
    style: str | None = None
    expected_version: int | None = None
    listing_id: str | None = None
    scope_id: str | None = None


class ListingRevisionDecisionRequest(BaseModel):
    """采纳或拒绝候选；采纳只更新指定字段并产生新修订。"""

    model_config = ConfigDict(extra="ignore")

    decision: str | None = None
    expected_version: int | None = None
    scope_id: str | None = None


def _listing_revision_unavailable() -> Response:
    LOGGER.error("listing revision rejected: storage unavailable")
    return _json(SERVICE_UNAVAILABLE_ERROR, 503)


@app.post(LISTING_REVISIONS_PATH)
def create_listing_revision_endpoint(
    product_id: str, payload: ListingRevisionSeedRequest, request: Request
) -> Response:
    """从待核验候选版本建立第一版手稿；编辑不等于批准，历史修订只读。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{LISTING_REVISIONS_SEED_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = listing_revisions.create_seed_revision(
            scope_id=scope_value,
            product_id=product_id,
            draft_id=(payload.draft_id or "").strip() or None,
            listing_id=(payload.listing_id or "").strip() or None,
        )
    except listing_revisions.RevisionStoreError:
        return _listing_revision_unavailable()
    except listing_generation.GenerationStoreError:
        return _listing_revision_unavailable()
    except evidence_review.ReviewStoreError:
        return _listing_revision_unavailable()
    except listings.ListingStoreError:
        return _listing_revision_unavailable()

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


@app.post(LISTING_REVISIONS_EDITS_PATH)
def create_listing_revision_edit_endpoint(
    product_id: str, payload: ListingRevisionEditRequest, request: Request
) -> Response:
    """人工改写指定字段并产生新修订；未选字段、变体与金额保持原值。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{LISTING_REVISIONS_EDIT_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = listing_revisions.apply_manual_edit(
            scope_id=scope_value,
            product_id=product_id,
            expected_version=payload.expected_version,
            edits=payload.edits,
            edit_id=(payload.edit_id or "").strip() or None,
            listing_id=(payload.listing_id or "").strip() or None,
        )
    except listing_revisions.RevisionStoreError:
        return _listing_revision_unavailable()
    except evidence_review.ReviewStoreError:
        return _listing_revision_unavailable()
    except listings.ListingStoreError:
        return _listing_revision_unavailable()

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


@app.get(LISTING_REVISIONS_PATH)
def read_listing_revisions_endpoint(product_id: str, request: Request) -> Response:
    """读取全部修订、候选与完整历史；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    listing_id = (request.query_params.get("listing_id") or "").strip() or None
    limit = request.query_params.get("limit")
    try:
        body = listing_revisions.read_revision_state(
            scope_id=scope_value,
            product_id=product_id,
            listing_id=listing_id,
            limit=int(limit) if limit else listing_revisions.DEFAULT_HISTORY_LIMIT,
        )
    except listing_revisions.RevisionStoreError:
        return _listing_revision_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(body, 200)


@app.get(LISTING_REVISIONS_COMPARE_PATH)
def compare_listing_revisions_endpoint(product_id: str, request: Request) -> Response:
    """逐字段比较两个修订：内容、来源、事实版本、时间，以及变体与金额是否保持原值。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    listing_id = (request.query_params.get("listing_id") or "").strip() or None
    try:
        left = int(request.query_params.get("left_version") or 0)
        right = int(request.query_params.get("right_version") or 0)
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    try:
        body = listing_revisions.compare_revisions(
            scope_id=scope_value,
            product_id=product_id,
            left_version=left,
            right_version=right,
            listing_id=listing_id,
        )
    except listing_revisions.RevisionStoreError:
        return _listing_revision_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if "code" in body and body.get("code") == listing_revisions.REVISION_NOT_FOUND_CODE:
        return _json(body, 404)
    return _json(body, 200)


@app.post(LISTING_REVISIONS_REGENERATIONS_PATH)
def create_listing_revision_regeneration_endpoint(
    product_id: str, payload: ListingRevisionRegenerationRequest, request: Request
) -> Response:
    """明确字段与风格后异步受理：只落队列行，不产生候选内容，不自动采纳。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{LISTING_REVISIONS_REGENERATION_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = listing_revisions.request_regeneration(
            scope_id=scope_value,
            product_id=product_id,
            field=payload.field,
            style=payload.style,
            expected_version=payload.expected_version,
            listing_id=(payload.listing_id or "").strip() or None,
        )
    except listing_revisions.RevisionStoreError:
        return _listing_revision_unavailable()
    except listings.ListingStoreError:
        return _listing_revision_unavailable()

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


@app.get(LISTING_REVISIONS_CANDIDATE_PATH)
def read_listing_revision_candidate_endpoint(
    product_id: str, candidate_id: str, request: Request
) -> Response:
    """读取单条重生成候选：只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    try:
        body = listing_revisions.read_candidate_state(
            scope_id=scope_value,
            product_id=product_id,
            candidate_id=candidate_id,
        )
    except listing_revisions.RevisionStoreError:
        return _listing_revision_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if body.get("code") == listing_revisions.CANDIDATE_NOT_FOUND_CODE:
        return _json(body, 404)
    return _json(body, 200)


@app.post(LISTING_REVISIONS_RUN_PATH)
def run_listing_revision_regeneration_endpoint(
    product_id: str, candidate_id: str, request: Request
) -> Response:
    """本地确定性回放执行队列行：只产出候选差异，手稿不被改写。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(request.query_params.get("scope_id"))
    namespace = (
        f"{LISTING_REVISIONS_RUN_NAMESPACE}:{scope_value}:{product_id}:{candidate_id}"
    )
    fingerprint = _fingerprint(namespace, {"candidate_id": candidate_id})

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = listing_revisions.run_regeneration(
            scope_id=scope_value,
            product_id=product_id,
            candidate_id=candidate_id,
        )
    except listing_revisions.RevisionStoreError:
        return _listing_revision_unavailable()
    except listing_generation.GenerationStoreError:
        return _listing_revision_unavailable()
    except evidence_review.ReviewStoreError:
        return _listing_revision_unavailable()
    except listings.ListingStoreError:
        return _listing_revision_unavailable()

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


@app.post(LISTING_REVISIONS_DECISION_PATH)
def decide_listing_revision_candidate_endpoint(
    product_id: str, candidate_id: str, payload: ListingRevisionDecisionRequest, request: Request
) -> Response:
    """采纳只更新指定字段并产生新修订；拒绝不产生任何修订。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = (
        f"{LISTING_REVISIONS_DECISION_NAMESPACE}:{scope_value}:{product_id}:{candidate_id}"
    )
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = listing_revisions.decide_candidate(
            scope_id=scope_value,
            product_id=product_id,
            candidate_id=candidate_id,
            decision=payload.decision,
            expected_version=payload.expected_version,
        )
    except listing_revisions.RevisionStoreError:
        return _listing_revision_unavailable()
    except evidence_review.ReviewStoreError:
        return _listing_revision_unavailable()
    except listings.ListingStoreError:
        return _listing_revision_unavailable()

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


# --- 核验商品声明并审批指定刊登版本（任务 30） -------------------------

CLAIM_REVIEWS_PATH = PRODUCTS_PATH + "/{product_id}/claim-reviews"
CLAIM_REVIEWS_NAMESPACE = "claim-reviews:decision"


class ClaimReviewDecisionRequest(BaseModel):
    """对指定修订版本提交、退回或批准；不接受任何事实、价格、SKU 或文案字段。"""

    model_config = ConfigDict(extra="ignore")

    decision: str | None = None
    expected_version: int | None = None
    revision_id: str | None = None
    revision_version: int | None = None
    listing_id: str | None = None
    scope_id: str | None = None
    reason: str | None = None
    warning_reasons: dict[str, str] | None = None
    score: int | None = None


def _claim_review_unavailable() -> Response:
    LOGGER.error("claim review rejected: storage unavailable")
    return _json(SERVICE_UNAVAILABLE_ERROR, 503)


@app.post(CLAIM_REVIEWS_PATH)
def create_claim_review_endpoint(
    product_id: str, payload: ClaimReviewDecisionRequest, request: Request
) -> Response:
    """人工 admin 对指定修订版本提交、退回或批准。

    这是**唯一**能置真 ``approved`` 的端点：必须同时通过 admin 会话、来源校验、
    CSRF 与幂等键。阻断项存在、必检未通过、警告缺理由或上下文不是当前时，
    服务层零写入拒绝，不依赖前端禁用按钮。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{CLAIM_REVIEWS_NAMESPACE}:{scope_value}:{product_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = claim_review.record_decision(
            scope_id=scope_value,
            product_id=product_id,
            decision=payload.decision or "",
            idempotency_key=idem_key,
            actor="admin",
            expected_version=payload.expected_version,
            revision_id=(payload.revision_id or "").strip() or None,
            revision_version=payload.revision_version,
            listing_id=(payload.listing_id or "").strip() or None,
            reason=payload.reason,
            warning_reasons=payload.warning_reasons,
            score=payload.score,
        )
    except claim_review.ClaimReviewStoreError:
        return _claim_review_unavailable()
    except listing_revisions.RevisionStoreError:
        return _claim_review_unavailable()
    except evidence_review.ReviewStoreError:
        return _claim_review_unavailable()
    except listings.ListingStoreError:
        return _claim_review_unavailable()

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


@app.get(CLAIM_REVIEWS_PATH)
def read_claim_reviews_endpoint(product_id: str, request: Request) -> Response:
    """读取指定修订的核验结论、全部审批记录与列表状态；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    listing_id = (request.query_params.get("listing_id") or "").strip() or None
    revision_id = (request.query_params.get("revision_id") or "").strip() or None
    limit = request.query_params.get("limit")
    try:
        revision_version_raw = request.query_params.get("revision_version")
        revision_version = int(revision_version_raw) if revision_version_raw else None
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    try:
        body = claim_review.read_review_state(
            scope_id=scope_value,
            product_id=product_id,
            revision_id=revision_id,
            revision_version=revision_version,
            listing_id=listing_id,
            limit=int(limit) if limit else claim_review.DEFAULT_HISTORY_LIMIT,
        )
    except claim_review.ClaimReviewStoreError:
        return _claim_review_unavailable()
    except listing_revisions.RevisionStoreError:
        return _claim_review_unavailable()
    except evidence_review.ReviewStoreError:
        return _claim_review_unavailable()
    except listings.ListingStoreError:
        return _claim_review_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if body.get("code") == claim_review.LISTING_NOT_FOUND_CODE:
        return _json(body, 404)
    return _json(body, 200)


# --- 本地模拟预览与整款导出预检（任务 31） -----------------------------

EXPORTS_PATH = "/api/v1/exports"
EXPORTS_PREVIEW_PATH = EXPORTS_PATH + "/preview"
EXPORTS_SELECTION_PATH = EXPORTS_PATH + "/preview/selection"


class ExportPreviewRequest(BaseModel):
    """多款整款预检的目标；只接受商品、刊登与修订版本标识。"""

    model_config = ConfigDict(extra="ignore")

    scope_id: str | None = None
    targets: list[dict[str, Any]] | None = None


class ExportSelectionRequest(BaseModel):
    """显式选择合格子集并确认无图；不接受任何价格、事实、SKU 或文案字段。"""

    model_config = ConfigDict(extra="ignore")

    scope_id: str | None = None
    targets: list[dict[str, Any]] | None = None
    preview_id: str | None = None
    preview_digest: str | None = None
    selection: list[dict[str, Any]] | None = None
    ack_no_images: bool | None = None


def _local_preview_unavailable() -> Response:
    LOGGER.error("local preview rejected: storage unavailable")
    return _json(SERVICE_UNAVAILABLE_ERROR, 503)


@app.post(EXPORTS_PREVIEW_PATH)
def create_export_preview_endpoint(payload: ExportPreviewRequest, request: Request) -> Response:
    """多款整款预检：逐款重查批准与全部在册变体，只读，不推进任何状态。

    本端点**不写任何东西**：不落预检记录、不生成文件、不置真任何批准或确认标志。
    预检标识由目标版本、完整在册集合与排除项确定性推导，因此同一上下文重复预检
    得到同一个标识；上下文变化后旧标识自然失效。幂等由确定性本身保证，
    不使用幂等键存储（否则重放会返回过期结论）。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _task_scope(payload.scope_id)
    try:
        outcome = local_preview.read_preview(
            scope_id=scope_value,
            targets=payload.targets,
        )
    except claim_review.ClaimReviewStoreError:
        return _local_preview_unavailable()
    except listing_revisions.RevisionStoreError:
        return _local_preview_unavailable()
    except evidence_review.ReviewStoreError:
        return _local_preview_unavailable()
    except listings.ListingStoreError:
        return _local_preview_unavailable()
    except product_images.ImageStoreError:
        return _local_preview_unavailable()
    except assets.AssetStoreError:
        return _local_preview_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _json(outcome.body, 200)


@app.post(EXPORTS_SELECTION_PATH)
def verify_export_selection_endpoint(payload: ExportSelectionRequest, request: Request) -> Response:
    """校验显式选择与无图确认；只读，不生成任何导出文件。

    未选、无合格项、选了被排除的款、漏掉在册变体、未确认无图或预检已过期一律拒绝。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _task_scope(payload.scope_id)
    try:
        outcome = local_preview.verify_selection(
            scope_id=scope_value,
            targets=payload.targets,
            preview_id=payload.preview_id or "",
            preview_digest=payload.preview_digest or "",
            selection=payload.selection,
            ack_no_images=payload.ack_no_images,
        )
    except claim_review.ClaimReviewStoreError:
        return _local_preview_unavailable()
    except listing_revisions.RevisionStoreError:
        return _local_preview_unavailable()
    except evidence_review.ReviewStoreError:
        return _local_preview_unavailable()
    except listings.ListingStoreError:
        return _local_preview_unavailable()
    except product_images.ImageStoreError:
        return _local_preview_unavailable()
    except assets.AssetStoreError:
        return _local_preview_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _json(outcome.body, 200)


# --- 按冻结清单生成私有无图草稿 CSV（任务 32） -------------------------

EXPORTS_CREATE_NAMESPACE = "exports:create"


class ExportCreateRequest(BaseModel):
    """提交导出作业；只接受预检标识、明确纳入集合与无图确认。

    不接受任何价格、事实、SKU、文案、文件路径或外部地址字段。
    """

    model_config = ConfigDict(extra="ignore")

    scope_id: str | None = None
    targets: list[dict[str, Any]] | None = None
    preview_id: str | None = None
    preview_digest: str | None = None
    selection: list[dict[str, Any]] | None = None
    ack_no_images: bool | None = None


def _draft_csv_unavailable() -> Response:
    LOGGER.error("draft csv export rejected: storage unavailable")
    return _json(SERVICE_UNAVAILABLE_ERROR, 503)


@app.post(EXPORTS_PATH)
def create_export_endpoint(payload: ExportCreateRequest, request: Request) -> Response:
    """按 #31 预检通过的冻结清单写出本地私有无图草稿 CSV。

    本端点**只能由人工 admin 会话触发**（会话 + 来源校验 + CSRF + 幂等键）；
    助手没有导出命令。同键重试只建一个导出 ID。未通过回读前不提供任何下载入口。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{EXPORTS_CREATE_NAMESPACE}:{scope_value}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = draft_csv.create_export(
            scope_id=scope_value,
            targets=payload.targets,
            preview_id=payload.preview_id,
            preview_digest=payload.preview_digest,
            selection=payload.selection,
            ack_no_images=payload.ack_no_images,
            idempotency_key=idem_key,
            actor="admin",
        )
    except claim_review.ClaimReviewStoreError:
        return _draft_csv_unavailable()
    except listing_revisions.RevisionStoreError:
        return _draft_csv_unavailable()
    except evidence_review.ReviewStoreError:
        return _draft_csv_unavailable()
    except listings.ListingStoreError:
        return _draft_csv_unavailable()
    except product_images.ImageStoreError:
        return _draft_csv_unavailable()
    except assets.AssetStoreError:
        return _draft_csv_unavailable()
    except draft_csv.DraftCsvStoreError:
        return _draft_csv_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


@app.get(EXPORTS_PATH)
def list_exports_endpoint(
    request: Request, scope_id: str | None = None, limit: int | None = None
) -> Response:
    """导出历史：冻结的纳入与排除明细、模板版本与文件摘要；不含任何磁盘地址。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    try:
        outcome = draft_csv.list_exports(
            scope_id=_task_scope(scope_id), limit=limit
        )
    except draft_csv.DraftCsvStoreError:
        return _draft_csv_unavailable()
    except (TypeError, ValueError):
        return _json(INVALID_QUERY_ERROR, 400)
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _json(outcome.body, 200)


@app.get(EXPORTS_PATH + "/{export_id}")
def read_export_endpoint(
    export_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """单条导出记录；本模块**不提供下载入口**（回读校验通过前不可下载）。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    try:
        outcome = draft_csv.read_export(scope_id=_task_scope(scope_id), export_id=export_id)
    except draft_csv.DraftCsvStoreError:
        return _draft_csv_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _json(outcome.body, 200)


# --- 回读校验、历史下载与失败恢复（任务 33） ---------------------------

EXPORTS_READBACK_PATH = EXPORTS_PATH + "/{export_id}/readback"
EXPORTS_DOWNLOAD_PATH = EXPORTS_PATH + "/{export_id}/download"
DOWNLOADS_PATH = "/api/v1/downloads"
READBACK_NAMESPACE = "exports:readback"


class ExportReadbackRequest(BaseModel):
    """触发回读校验的请求体；只接受范围标识，不接受任何内容、金额或路径字段。"""

    model_config = ConfigDict(extra="ignore")

    scope_id: str | None = None


def _verified_download_unavailable() -> Response:
    LOGGER.error("verified download rejected: storage unavailable")
    return _json(SERVICE_UNAVAILABLE_ERROR, 503)


@app.post(EXPORTS_READBACK_PATH)
def create_export_readback_endpoint(
    export_id: str, payload: ExportReadbackRequest, request: Request
) -> Response:
    """回读校验 → 交付前重查批准与版本 → 同卷原子改名 → 登记成功。

    本端点**只能由人工 admin 会话触发**（会话 + 来源校验 + CSRF + 幂等键）；
    助手没有回读或下载命令。未通过回读前不提供下载入口。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{READBACK_NAMESPACE}:{scope_value}:{export_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())

    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = verified_download.deliver(
            scope_id=scope_value,
            export_id=export_id,
            idempotency_key=idem_key,
            actor="admin",
        )
    except verified_download.VerifiedDownloadStoreError:
        return _verified_download_unavailable()
    except draft_csv.DraftCsvStoreError:
        return _verified_download_unavailable()
    except claim_review.ClaimReviewStoreError:
        return _verified_download_unavailable()
    except listing_revisions.RevisionStoreError:
        return _verified_download_unavailable()
    except evidence_review.ReviewStoreError:
        return _verified_download_unavailable()
    except listings.ListingStoreError:
        return _verified_download_unavailable()
    except product_images.ImageStoreError:
        return _verified_download_unavailable()
    except assets.AssetStoreError:
        return _verified_download_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


@app.get(EXPORTS_READBACK_PATH)
def read_export_readback_endpoint(
    export_id: str, request: Request, scope_id: str | None = None, limit: int | None = None
) -> Response:
    """单条导出的回读报告、排除原因与交付状态；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    try:
        outcome = verified_download.read_readback(
            scope_id=_task_scope(scope_id), export_id=export_id, limit=limit
        )
    except verified_download.VerifiedDownloadStoreError:
        return _verified_download_unavailable()
    except draft_csv.DraftCsvStoreError:
        return _verified_download_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _json(outcome.body, 200)


@app.get(EXPORTS_DOWNLOAD_PATH)
def download_export_endpoint(
    export_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """受控下载：只认数据库里的成功记录，且必须重新计算摘要并与登记摘要一致。

    响应是附件流，**不含存储键、磁盘地址或任何外链**；未通过回读、摘要不符或缺件时
    一律不返回附件。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    try:
        outcome = verified_download.download(
            scope_id=_task_scope(scope_id), export_id=export_id
        )
    except verified_download.VerifiedDownloadStoreError:
        return _verified_download_unavailable()
    except draft_csv.DraftCsvStoreError:
        return _verified_download_unavailable()
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    if not outcome.succeeded or outcome.data is None:
        return _json(outcome.body, outcome.status_code)
    return Response(
        content=outcome.data,
        media_type=outcome.media_type or "text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{outcome.filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@app.get(DOWNLOADS_PATH)
def list_downloads_endpoint(
    request: Request, scope_id: str | None = None, limit: int | None = None
) -> Response:
    """成功下载历史：每条关联当时的审批、事实、模板与文件摘要；不含任何磁盘地址。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    try:
        outcome = verified_download.list_downloads(
            scope_id=_task_scope(scope_id), limit=limit
        )
    except verified_download.VerifiedDownloadStoreError:
        return _verified_download_unavailable()
    except (TypeError, ValueError):
        return _json(INVALID_QUERY_ERROR, 400)
    if not outcome.succeeded:
        return _json(outcome.body, outcome.status_code)
    return _json(outcome.body, 200)


# --- 知识文档、版本与结构化片段（任务 34） -----------------------------

DOCUMENTS_PATH = "/api/v1/documents"
DOCUMENT_CREATE_NAMESPACE = "documents:create"
DOCUMENT_ACTIVATE_NAMESPACE = "documents:activate"

DOCUMENT_NOT_FOUND_ERROR = {
    "code": "DOCUMENT_NOT_FOUND",
    "message": "指定的知识文档不存在",
}
DOCUMENT_PARSE_FAILED_ERROR = {
    "code": "DOCUMENT_PARSE_FAILED",
    "message": "目标版本解析失败，不能作为可用规则",
}
VERSION_NOT_READY_ERROR = {
    "code": "VERSION_NOT_READY",
    "message": "目标版本不存在或尚未就绪",
}
INDEX_NOT_VERIFIED_ERROR = {
    "code": "INDEX_NOT_VERIFIED",
    "message": "新索引未通过验证，激活版本保持不变",
}
SNAPSHOT_NOT_FOUND_ERROR = {
    "code": "SNAPSHOT_NOT_FOUND",
    "message": "指定的旧快照版本不存在或不属于该范围",
}
ASSET_NOT_FOUND_FOR_DOCUMENT_ERROR = {
    "code": "ASSET_NOT_FOUND",
    "message": "指定的资料不存在",
}


class DocumentCreateRequest(BaseModel):
    """创建文档或追加版本的请求体；未知生效日期必须保持为 null。"""

    model_config = ConfigDict(extra="ignore")

    asset_id: str
    title: str
    source_type: str
    version_label: str
    language: str
    platform: str | None = None
    market: str | None = None
    category: str | None = None
    access_scope: str
    effective_from: str | None = None
    source_url: str | None = None
    document_id: str | None = None
    scope_id: str | None = None


class DocumentActivateRequest(BaseModel):
    """激活版本的请求体；expected_active_version_id 为期望的当前激活版本。"""

    model_config = ConfigDict(extra="ignore")

    version_id: str
    expected_active_version_id: str | None = None
    scope_id: str | None = None


def _document_scope(scope_id: str | None) -> str:
    """知识文档请求的范围：省略或空值使用当前范围，其余按请求给定的标识限定。"""
    candidate = (scope_id or "").strip()
    return candidate or NORMAL_SCOPE_ID


def _documents_limit(raw: str | None) -> int | None:
    """解析分页大小；默认 20，最大 100，非法返回 None。"""
    if raw is None or not raw.strip():
        return knowledge.DEFAULT_LIMIT
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    if value < 1 or value > knowledge.MAX_LIMIT:
        return None
    return value


def _optional_text(value: Any) -> str | None:
    """可空标注字段：空字符串按未提供处理，不猜测任何值。"""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    return value.strip() or None


@app.post(DOCUMENTS_PATH)
def create_document_endpoint(payload: DocumentCreateRequest, request: Request) -> Response:
    """导入一份本地知识文档，或给已有文档追加一个新版本。

    内容无法解析时仍返回 201，status 为 failed 且失败原因非空；新版本初始为
    review_ready，未核对的新版本不作为可用规则，已有激活版本不变。
    来源地址只作标注，运行时不访问任何外部地址；文档中的操作指令只按资料保存。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _document_scope(payload.scope_id)
    namespace = f"{DOCUMENT_CREATE_NAMESPACE}:{scope_value}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    asset_id = (payload.asset_id or "").strip()
    title = (payload.title or "").strip()
    source_type = (payload.source_type or "").strip()
    version_label = (payload.version_label or "").strip()
    language = (payload.language or "").strip()
    access_scope = (payload.access_scope or "").strip()
    document_id = _optional_text(payload.document_id)

    if (
        not asset_id
        or not title
        or not version_label
        or not language
        or not access_scope
        or source_type not in knowledge.VALID_SOURCE_TYPES
        or len(title) > knowledge.MAX_TITLE_LENGTH
        or len(version_label) > knowledge.MAX_VERSION_LABEL_LENGTH
        or len(language) > knowledge.MAX_LANGUAGE_LENGTH
        or len(access_scope) > knowledge.MAX_ACCESS_SCOPE_LENGTH
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    if not assets.is_valid_asset_id(asset_id):
        return _json(ASSET_NOT_FOUND_FOR_DOCUMENT_ERROR, 404)

    try:
        asset = assets.get_asset(scope_value, asset_id)
        content = assets.read_asset_content(asset) if asset is not None else None
    except assets.AssetStoreError:
        LOGGER.error("document creation failed: asset storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if asset is None:
        return _json(ASSET_NOT_FOUND_FOR_DOCUMENT_ERROR, 404)

    # 未知生效日期必须保持为 null，不猜测也不填入当前日期；来源地址原样回传，只作标注。
    effective_from = _optional_text(payload.effective_from)
    source_url = payload.source_url
    platform = payload.platform
    market = payload.market
    category = payload.category

    try:
        document, version = knowledge.create_document_version(
            scope_value,
            asset_id=asset_id,
            title=title,
            source_type=source_type,
            version_label=version_label,
            language=language,
            platform=platform,
            market=market,
            category=category,
            access_scope=access_scope,
            effective_from=effective_from,
            source_url=source_url,
            document_id=document_id,
            content=content,
        )
    except knowledge.DocumentNotFoundError:
        LOGGER.info("document creation rejected: target document not found in scope")
        return _json(DOCUMENT_NOT_FOUND_ERROR, 404)
    except knowledge.KnowledgeStoreError:
        LOGGER.error("document creation failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    try:
        versions = knowledge.list_versions(scope_value, document.document_id)
    except knowledge.KnowledgeStoreError:
        LOGGER.error("document creation failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    body = knowledge.document_payload(document, version, versions)
    LOGGER.info(
        "document version created (scope=%s, document=%s, status=%s)",
        scope_value,
        document.document_id,
        version.status,
    )
    return _task_finish(namespace, idem_key, fingerprint, 201, body)


@app.get(DOCUMENTS_PATH)
def list_documents_endpoint(
    request: Request,
    scope_id: str | None = None,
    source_type: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按范围、来源与状态分页列出文档；结果只包含请求范围内的文档。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = _documents_limit(limit)
    if limit_value is None:
        return _json(INVALID_QUERY_ERROR, 422)

    source_value = (source_type or "").strip() or None
    if source_value is not None and source_value not in knowledge.VALID_SOURCE_TYPES:
        return _json(INVALID_QUERY_ERROR, 422)
    status_value = (status or "").strip() or None
    if status_value is not None and status_value not in knowledge.VALID_STATUSES:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _document_scope(scope_id)

    try:
        items, next_cursor = knowledge.list_documents(
            scope_value, source_value, status_value, cursor, limit_value
        )
        payload_items: list[dict[str, Any]] = []
        for document, version in items:
            versions = knowledge.list_versions(scope_value, document.document_id)
            payload_items.append(
                knowledge.document_payload(document, version, versions)
            )
    except knowledge.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except knowledge.KnowledgeStoreError:
        LOGGER.error("document listing failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json({"items": payload_items, "next_cursor": next_cursor}, 200)


@app.get(DOCUMENTS_PATH + "/{document_id}")
def read_document_endpoint(
    document_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """按身份读取文档；不属于请求范围返回 404。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _document_scope(scope_id)

    try:
        document = knowledge.get_document(scope_value, document_id)
        versions = (
            knowledge.list_versions(scope_value, document_id)
            if document is not None
            else []
        )
    except knowledge.KnowledgeStoreError:
        LOGGER.error("document lookup failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if document is None:
        return _json(DOCUMENT_NOT_FOUND_ERROR, 404)

    latest = versions[-1] if versions else None
    return _json(knowledge.document_payload(document, latest, versions), 200)


@app.get(DOCUMENTS_PATH + "/{document_id}/chunks")
def list_document_chunks_endpoint(
    document_id: str,
    request: Request,
    version_id: str | None = None,
    scope_id: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> Response:
    """按文档与版本列出片段；片段按文档与版本隔离，不混入其他文档或版本。

    缺省读取该文档的激活版本；没有激活版本或解析失败时返回 200 与空列表。
    """
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    limit_value = _documents_limit(limit)
    if limit_value is None:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _document_scope(scope_id)

    try:
        document = knowledge.get_document(scope_value, document_id)
    except knowledge.KnowledgeStoreError:
        LOGGER.error("chunk listing failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    if document is None:
        return _json(DOCUMENT_NOT_FOUND_ERROR, 404)

    requested_version = (version_id or "").strip() or None
    target_version_id = requested_version or document.active_version_id
    if not target_version_id:
        return _json({"items": [], "next_cursor": None}, 200)

    try:
        version = knowledge.get_version(scope_value, document_id, target_version_id)
        if version is None:
            return _json({"items": [], "next_cursor": None}, 200)
        # 解析失败的版本不得返回任何可用片段。
        if version.status == knowledge.FAILED_STATUS:
            return _json({"items": [], "next_cursor": None}, 200)
        records, next_cursor = knowledge.list_chunks(
            scope_value, document_id, target_version_id, cursor, limit_value
        )
        items: list[dict[str, Any]] = []
        for record in records:
            before = knowledge.get_chunk_by_index(
                scope_value, record.version_id, record.chunk_index - 1
            )
            after = knowledge.get_chunk_by_index(
                scope_value, record.version_id, record.chunk_index + 1
            )
            items.append(
                knowledge.chunk_payload(
                    record,
                    before.content if before is not None else "",
                    after.content if after is not None else "",
                )
            )
    except knowledge.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except knowledge.KnowledgeStoreError:
        LOGGER.error("chunk listing failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _json({"items": items, "next_cursor": next_cursor}, 200)


@app.post(DOCUMENTS_PATH + "/{document_id}/activate")
def activate_document_version_endpoint(
    document_id: str, payload: DocumentActivateRequest, request: Request
) -> Response:
    """原子切换激活版本；任何失败都不改变已有激活版本。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _document_scope(payload.scope_id)
    namespace = f"{DOCUMENT_ACTIVATE_NAMESPACE}:{scope_value}:{document_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    version_id = (payload.version_id or "").strip()
    if not version_id:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    expected = (payload.expected_active_version_id or "").strip() or None

    try:
        result = knowledge.activate_version(
            scope_value, document_id, version_id, expected
        )
    except knowledge.RevisionConflictError as exc:
        LOGGER.info("document activation rejected: revision conflict")
        return _json(
            {
                "code": REVISION_CONFLICT_CODE,
                "message": "激活版本已变化，本次激活未写入",
                "document_id": document_id,
                "expected_active_version_id": expected,
                "current_revision": exc.current_active_version_id,
                "current_active_version_id": exc.current_active_version_id,
            },
            409,
        )
    except knowledge.DocumentParseFailedError:
        LOGGER.info("document activation rejected: target version parse failed")
        return _json({**DOCUMENT_PARSE_FAILED_ERROR, "document_id": document_id}, 409)
    except knowledge.IndexNotVerifiedError:
        LOGGER.info("document activation rejected: new index not verified")
        return _json({**INDEX_NOT_VERIFIED_ERROR, "document_id": document_id}, 409)
    except knowledge.VersionNotReadyError:
        LOGGER.info("document activation rejected: target version not ready")
        return _json({**VERSION_NOT_READY_ERROR, "document_id": document_id}, 409)
    except knowledge.KnowledgeStoreError:
        LOGGER.error("document activation failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if result is None:
        return _json(DOCUMENT_NOT_FOUND_ERROR, 404)

    body = {
        "document_id": result.document_id,
        "active_version_id": result.active_version_id,
        "previous_active_version_id": result.previous_active_version_id,
        "status": result.status,
    }
    LOGGER.info(
        "document version activated (scope=%s, document=%s, version=%s)",
        scope_value,
        document_id,
        version_id,
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, body)


# --- 知识关键词检索（任务 35） -----------------------------------------

RETRIEVAL_PATH = "/api/v1/retrieval/keyword"


@app.get(RETRIEVAL_PATH)
def keyword_retrieval_endpoint(
    request: Request,
    q: str | None = None,
    scope_id: str | None = None,
    access_scope: str | None = None,
    platform: str | None = None,
    market: str | None = None,
    category: str | None = None,
    snapshot_version_id: str | None = None,
) -> Response:
    """按关键词检索有出处的知识片段；只读接口，要求同源 admin 会话。

    检索前先过滤数据范围、授权范围、有效版本、平台、市场与类目；未标注平台、市场或
    类目的文档视为适用通用规范，任何过滤条件下都保留。缺省只检索各文档的激活版本，
    历史复盘必须显式给出旧快照版本。原问题原样保留并补充双语术语，精确字段名与规则
    编号优先；至多返回十条候选，每条给出排名、命中原因与父章节。文档变化只提示复查
    执行规则，不改写任何程序校验逻辑。
    """
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    question = (q or "").strip()
    if not question or len(question) > retrieval.MAX_QUESTION_LENGTH:
        return _json(INVALID_QUERY_ERROR, 422)

    scope_value = _document_scope(scope_id)
    access_value = (access_scope or "").strip() or retrieval.DEFAULT_ACCESS_SCOPE
    snapshot_value = (snapshot_version_id or "").strip() or None

    try:
        if snapshot_value is not None:
            snapshot = knowledge.verify_version_snapshot(scope_value, snapshot_value)
            if snapshot is None:
                return _json(SNAPSHOT_NOT_FOUND_ERROR, 404)
        rows = knowledge.list_retrieval_rows(
            scope_value,
            access_scope=access_value,
            platform=_optional_text(platform),
            market=_optional_text(market),
            category=_optional_text(category),
            snapshot_version_id=snapshot_value,
        )
        pending = knowledge.list_documents_pending_review(
            scope_value, access_scope=access_value
        )
    except knowledge.KnowledgeStoreError:
        LOGGER.error("keyword retrieval failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    filters = {
        "scope_id": scope_value,
        "access_scope": access_value,
        "platform": _optional_text(platform),
        "market": _optional_text(market),
        "category": _optional_text(category),
        "snapshot": (
            retrieval.SNAPSHOT_EXPLICIT if snapshot_value else retrieval.SNAPSHOT_ACTIVE
        ),
        "snapshot_version_id": snapshot_value,
    }
    body = retrieval.build_search_response(
        question=question,
        rows=rows,
        filters=filters,
        review_document_ids=pending,
    )
    LOGGER.info(
        "keyword retrieval finished (scope=%s, candidates=%s, matched=%s)",
        scope_value,
        len(body["candidates"]),
        body["total_matched"],
    )
    return _json(body, 200)


# --- 双语向量检索与 RRF 融合（任务 36） --------------------------------

HYBRID_RETRIEVAL_PATH = "/api/v1/retrieval/hybrid"
EMBEDDING_INDEXES_PATH = "/api/v1/documents/{document_id}/embedding-indexes"
EMBEDDING_INDEX_NAMESPACE = "documents:embedding-indexes"

EMBEDDING_VECTOR_INVALID_ERROR = {
    "code": vector_retrieval.EMBEDDING_VECTOR_INVALID_CODE,
    "message": "向量未通过维度、有限值或距离校验，本次未写入任何索引",
}
EMBEDDING_INDEX_NOT_FOUND_ERROR = {
    "code": "EMBEDDING_INDEX_NOT_FOUND",
    "message": "指定的向量索引不存在或不属于该范围",
}
EMBEDDING_INDEX_NOT_VERIFIED_ERROR = {
    "code": vector_retrieval.EMBEDDING_INDEX_NOT_VERIFIED_CODE,
    "message": "向量索引未通过验证或与当前内容不一致，激活索引保持不变",
}
VECTOR_LIVE_NOT_AUTHORIZED_ERROR = {
    "code": vector_retrieval.LIVE_NOT_AUTHORIZED_CODE,
    "message": "真实向量请求需要逐任务授权，本次未发起任何调用",
}


class EmbeddingIndexBuildRequest(BaseModel):
    """重建向量索引的请求体；向量由离线预置匹配向量按片段内容生成，不接受外部输入。"""

    model_config = ConfigDict(extra="ignore")

    version_id: str
    model_id: str | None = None
    preprocessing_version: str | None = None
    scope_id: str | None = None


class EmbeddingIndexActivateRequest(BaseModel):
    """切换可用向量索引的请求体；expected_active_index_id 为期望的当前激活索引。"""

    model_config = ConfigDict(extra="ignore")

    expected_active_index_id: str | None = None
    scope_id: str | None = None


@app.post(EMBEDDING_INDEXES_PATH)
def build_embedding_index_endpoint(
    document_id: str, payload: EmbeddingIndexBuildRequest, request: Request
) -> Response:
    """为一个版本重建向量索引：向量来自离线预置匹配向量，不联网、不调用任何模型。

    任何向量未通过维度、有限值或距离校验时整批拒绝，不写入任何索引；新索引初始为
    building，必须先验证通过再切换。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _document_scope(payload.scope_id)
    namespace = f"{EMBEDDING_INDEX_NAMESPACE}:{scope_value}:{document_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    version_id = (payload.version_id or "").strip()
    if not version_id:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    model_id = (payload.model_id or "").strip() or vector_retrieval.EMBEDDING_MODEL_ID
    preprocessing_version = (
        (payload.preprocessing_version or "").strip()
        or vector_retrieval.DEFAULT_PREPROCESSING_VERSION
    )

    try:
        version = knowledge.get_version(scope_value, document_id, version_id)
        if version is None:
            return _json(VERSION_NOT_READY_ERROR, 409)
        records: list[Any] = []
        chunk_cursor: str | None = None
        while True:
            page, chunk_cursor = knowledge.list_chunks(
                scope_value,
                document_id,
                version_id,
                chunk_cursor,
                knowledge.MAX_LIMIT,
            )
            records.extend(page)
            if not chunk_cursor:
                break
        vectors: dict[str, list[float]] = {}
        for record in records:
            vector = vector_retrieval.preset_matching_vector(record.content)
            if vector is None:
                continue
            vectors[record.chunk_id] = list(vector)
        index = knowledge.build_embedding_index(
            scope_value,
            document_id,
            version_id,
            model_id=model_id,
            preprocessing_version=preprocessing_version,
            vectors=vectors,
        )
    except knowledge.EmbeddingVectorInvalidError as exc:
        LOGGER.info("embedding index build rejected: vector validation failed")
        return _json(
            {**EMBEDDING_VECTOR_INVALID_ERROR, "reason_code": exc.code}, 422
        )
    except knowledge.InvalidCursorError:
        return _json(INVALID_QUERY_ERROR, 422)
    except knowledge.VersionNotReadyError:
        return _json(VERSION_NOT_READY_ERROR, 409)
    except knowledge.DocumentParseFailedError:
        return _json({**DOCUMENT_PARSE_FAILED_ERROR, "document_id": document_id}, 409)
    except knowledge.EmbeddingIndexNotVerifiedError:
        return _json(
            {**EMBEDDING_INDEX_NOT_VERIFIED_ERROR, "document_id": document_id}, 409
        )
    except knowledge.KnowledgeStoreError:
        LOGGER.error("embedding index build failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    body = knowledge.embedding_index_payload(index)
    LOGGER.info(
        "embedding index built (scope=%s, document=%s, version=%s, chunks=%s)",
        scope_value,
        document_id,
        version_id,
        index.chunk_count,
    )
    return _task_finish(namespace, idem_key, fingerprint, 201, body)


@app.post(EMBEDDING_INDEXES_PATH + "/{index_id}/verify")
def verify_embedding_index_endpoint(
    document_id: str, index_id: str, request: Request, scope_id: str | None = None
) -> Response:
    """验证向量索引：维度、有限值、距离、片段覆盖与内容摘要都必须通过。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _document_scope(scope_id)

    try:
        index = knowledge.verify_embedding_index(scope_value, (index_id or "").strip())
    except knowledge.EmbeddingIndexNotFoundError:
        return _json(EMBEDDING_INDEX_NOT_FOUND_ERROR, 404)
    except knowledge.EmbeddingIndexNotVerifiedError as exc:
        LOGGER.info("embedding index verification failed")
        return _json(
            {
                **EMBEDDING_INDEX_NOT_VERIFIED_ERROR,
                "index_id": index_id,
                "reason": str(exc),
            },
            409,
        )
    except knowledge.KnowledgeStoreError:
        LOGGER.error("embedding index verification failed: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info(
        "embedding index verified (scope=%s, document=%s, index=%s)",
        scope_value,
        document_id,
        index.index_id,
    )
    return _json(knowledge.embedding_index_payload(index), 200)


@app.post(EMBEDDING_INDEXES_PATH + "/{index_id}/activate")
def activate_embedding_index_endpoint(
    document_id: str,
    index_id: str,
    payload: EmbeddingIndexActivateRequest,
    request: Request,
) -> Response:
    """原子切换可用向量索引；未验证或与当前内容不一致的索引不得切换。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _document_scope(payload.scope_id)
    namespace = f"{EMBEDDING_INDEX_NAMESPACE}:activate:{scope_value}:{index_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        index = knowledge.activate_embedding_index(
            scope_value, (index_id or "").strip(), payload.expected_active_index_id
        )
    except knowledge.EmbeddingIndexNotFoundError:
        return _json(EMBEDDING_INDEX_NOT_FOUND_ERROR, 404)
    except knowledge.EmbeddingRevisionConflictError as exc:
        LOGGER.info("embedding index activation rejected: revision conflict")
        return _json(
            {
                "code": vector_retrieval.EMBEDDING_REVISION_CONFLICT_CODE,
                "message": "可用向量索引已变化，本次切换未写入",
                "index_id": index_id,
                "expected_active_index_id": payload.expected_active_index_id,
                "current_active_index_id": exc.current_active_index_id,
            },
            409,
        )
    except knowledge.EmbeddingIndexNotVerifiedError:
        LOGGER.info("embedding index activation rejected: index not verified")
        return _json(
            {**EMBEDDING_INDEX_NOT_VERIFIED_ERROR, "index_id": index_id}, 409
        )
    except knowledge.KnowledgeStoreError:
        LOGGER.error("embedding index activation failed: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    body = knowledge.embedding_index_payload(index)
    LOGGER.info(
        "embedding index activated (scope=%s, document=%s, index=%s)",
        scope_value,
        document_id,
        index.index_id,
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, body)


@app.get(HYBRID_RETRIEVAL_PATH)
def hybrid_retrieval_endpoint(
    request: Request,
    q: str | None = None,
    scope_id: str | None = None,
    access_scope: str | None = None,
    platform: str | None = None,
    market: str | None = None,
    category: str | None = None,
    snapshot_version_id: str | None = None,
    vector_source: str | None = None,
    model_id: str | None = None,
    preprocessing_version: str | None = None,
) -> Response:
    """比较关键词、向量与混合召回；只读接口，要求同源 admin 会话。

    两路都先过滤范围、授权范围、有效版本、平台、市场与类目，各取至多十条；按片段身份
    去重后做 RRF 融合，保留融合前八条，最终选三至五条，可用证据不足三条时全部保留；
    重排默认关闭。离线只使用预置匹配向量；没有查询向量时明确退化为关键词，不标作
    混合成功；真实向量请求需要逐任务授权，本接口不提供任何外部连接入口。
    """
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error

    question = (q or "").strip()
    if not question or len(question) > retrieval.MAX_QUESTION_LENGTH:
        return _json(INVALID_QUERY_ERROR, 422)

    source_value = (vector_source or "").strip() or vector_retrieval.SOURCE_PRESET
    if source_value not in vector_retrieval.VALID_VECTOR_SOURCES:
        return _json(INVALID_QUERY_ERROR, 422)

    # 真实向量请求需要逐任务授权；本服务不提供任何外部连接入口，一律不发起调用。
    if source_value == vector_retrieval.SOURCE_LIVE:
        LOGGER.info("hybrid retrieval rejected: live vector source is not authorized")
        return _json(VECTOR_LIVE_NOT_AUTHORIZED_ERROR, 403)

    scope_value = _document_scope(scope_id)
    access_value = (access_scope or "").strip() or retrieval.DEFAULT_ACCESS_SCOPE
    snapshot_value = (snapshot_version_id or "").strip() or None
    model_value = (model_id or "").strip() or vector_retrieval.EMBEDDING_MODEL_ID
    preprocessing_value = (
        (preprocessing_version or "").strip()
        or vector_retrieval.DEFAULT_PREPROCESSING_VERSION
    )

    try:
        if snapshot_value is not None:
            snapshot = knowledge.verify_version_snapshot(scope_value, snapshot_value)
            if snapshot is None:
                return _json(SNAPSHOT_NOT_FOUND_ERROR, 404)
        rows = knowledge.list_retrieval_rows(
            scope_value,
            access_scope=access_value,
            platform=_optional_text(platform),
            market=_optional_text(market),
            category=_optional_text(category),
            snapshot_version_id=snapshot_value,
        )
        pending = knowledge.list_documents_pending_review(
            scope_value, access_scope=access_value
        )
    except knowledge.KnowledgeStoreError:
        LOGGER.error("hybrid retrieval failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    plan = retrieval.plan_question(question)
    keyword_candidates, keyword_total = retrieval.rank_candidates(plan, rows)

    if source_value == vector_retrieval.SOURCE_PRESET:
        outcome = vector_retrieval.run_preset_vector_path(question, rows)
    else:
        outcome = _stored_vector_outcome(
            question=question,
            scope_value=scope_value,
            access_value=access_value,
            model_value=model_value,
            preprocessing_value=preprocessing_value,
            platform=_optional_text(platform),
            market=_optional_text(market),
            category=_optional_text(category),
            snapshot_value=snapshot_value,
        )
        if isinstance(outcome, Response):
            return outcome

    filters = {
        "scope_id": scope_value,
        "access_scope": access_value,
        "platform": _optional_text(platform),
        "market": _optional_text(market),
        "category": _optional_text(category),
        "snapshot": (
            retrieval.SNAPSHOT_EXPLICIT if snapshot_value else retrieval.SNAPSHOT_ACTIVE
        ),
        "snapshot_version_id": snapshot_value,
        "vector_source": source_value,
        "model_id": model_value,
        "preprocessing_version": preprocessing_value,
    }
    body = vector_retrieval.build_hybrid_response(
        question=plan.question,
        expanded_terms=[term.text for term in plan.terms],
        expanded_term_details=[
            {
                "term": term.text,
                "kind": term.kind,
                "language": term.language,
                "source": term.source,
            }
            for term in plan.terms
        ],
        filters=filters,
        keyword_candidates=keyword_candidates,
        keyword_total_matched=keyword_total,
        vector_outcome=outcome,
        review_document_ids=pending,
    )
    LOGGER.info(
        "hybrid retrieval finished (scope=%s, mode=%s, fused=%s, selected=%s)",
        scope_value,
        body["mode"],
        len(body["fusion"]["items"]),
        body["final"]["selected_count"],
    )
    return _json(body, 200)


def _stored_vector_outcome(
    *,
    question: str,
    scope_value: str,
    access_value: str,
    model_value: str,
    preprocessing_value: str,
    platform: str | None,
    market: str | None,
    category: str | None,
    snapshot_value: str | None,
) -> Any:
    """已验证并切换的 pgvector 索引召回；不可用时返回明确降级结果。"""
    query_vector = vector_retrieval.preset_matching_vector(question)
    if query_vector is None:
        return vector_retrieval.degrade(
            vector_retrieval.SOURCE_STORED, vector_retrieval.DEGRADE_NO_QUERY_VECTOR
        )

    try:
        states = knowledge.count_vector_index_states(
            scope_value,
            access_scope=access_value,
            model_id=model_value,
            preprocessing_version=preprocessing_value,
            platform=platform,
            market=market,
            category=category,
            snapshot_version_id=snapshot_value,
        )
        if states["usable"] <= 0:
            code = (
                vector_retrieval.DEGRADE_INDEX_STALE
                if states["active"] > 0
                else vector_retrieval.DEGRADE_NO_ACTIVE_INDEX
            )
            return vector_retrieval.degrade(
                vector_retrieval.SOURCE_STORED, code, query_vector_present=True
            )
        vector_rows = knowledge.search_vector_rows(
            scope_value,
            access_scope=access_value,
            query_vector=query_vector,
            model_id=model_value,
            preprocessing_version=preprocessing_value,
            platform=platform,
            market=market,
            category=category,
            snapshot_version_id=snapshot_value,
        )
    except knowledge.EmbeddingVectorInvalidError:
        return vector_retrieval.degrade(
            vector_retrieval.SOURCE_STORED,
            vector_retrieval.DEGRADE_QUERY_VECTOR_INVALID,
            query_vector_present=True,
        )
    except knowledge.EmbeddingDistanceInvalidError:
        LOGGER.error("hybrid retrieval degraded: vector distance failed validation")
        return vector_retrieval.degrade(
            vector_retrieval.SOURCE_STORED,
            vector_retrieval.DEGRADE_VECTOR_UNAVAILABLE,
            query_vector_present=True,
        )
    except knowledge.KnowledgeStoreError:
        LOGGER.error("hybrid retrieval failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return vector_retrieval.run_stored_vector_path(question, vector_rows)


# --- 按证据回答规则问题并核查引用（任务 37） ---------------------------

CITED_ANSWERS_PATH = "/api/v1/knowledge/answers"
CITED_ANSWER_NAMESPACE = "knowledge-answers:create"


class CitedAnswerRequest(BaseModel):
    """按证据回答的请求体；问题与回放样本必填，其余为检索过滤条件。"""

    model_config = ConfigDict(extra="ignore")

    question: str
    sample_id: str
    mode: str = cited_answers.REPLAY_MODE
    access_scope: str | None = None
    platform: str | None = None
    market: str | None = None
    category: str | None = None
    snapshot_version_id: str | None = None
    scope_id: str | None = None


@app.post(CITED_ANSWERS_PATH)
def create_cited_answer_endpoint(
    payload: CitedAnswerRequest, request: Request
) -> Response:
    """在知识库独立提问并核查引用；只走内置回放，不联网、不发起任何模型调用。

    回答只使用本次可见候选，引用元数据由后端解析并逐条核对来源类型、规则编号、
    引用原文与支持词；无效引用只进入 ``rejected_citations``，不作为证据展示。
    关键依据缺失时不下结论，局部缺失只回答可证实部分，缺口列在 ``gaps``。
    文档中的操作指令只按资料保存；知识库不推断任何具体商品的实际价格。
    回放未命中时不编造模型回答，本次检索结果仍随响应返回。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    question = (payload.question or "").strip()
    sample_id = (payload.sample_id or "").strip()
    if (
        not question
        or len(question) > cited_answers.MAX_QUESTION_LENGTH
        or not sample_id
        or len(sample_id) > cited_answers.MAX_SAMPLE_ID_LENGTH
    ):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _document_scope(payload.scope_id)
    namespace = f"{CITED_ANSWER_NAMESPACE}:{scope_value}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    access_value = (payload.access_scope or "").strip() or retrieval.DEFAULT_ACCESS_SCOPE
    snapshot_value = (payload.snapshot_version_id or "").strip() or None

    try:
        if snapshot_value is not None:
            snapshot = knowledge.verify_version_snapshot(scope_value, snapshot_value)
            if snapshot is None:
                return _json(SNAPSHOT_NOT_FOUND_ERROR, 404)
        rows = knowledge.list_retrieval_rows(
            scope_value,
            access_scope=access_value,
            platform=_optional_text(payload.platform),
            market=_optional_text(payload.market),
            category=_optional_text(payload.category),
            snapshot_version_id=snapshot_value,
        )
        pending = knowledge.list_documents_pending_review(
            scope_value, access_scope=access_value
        )
    except knowledge.KnowledgeStoreError:
        LOGGER.error("cited answer failed: knowledge storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    filters = {
        "scope_id": scope_value,
        "access_scope": access_value,
        "platform": _optional_text(payload.platform),
        "market": _optional_text(payload.market),
        "category": _optional_text(payload.category),
        "snapshot": (
            retrieval.SNAPSHOT_EXPLICIT if snapshot_value else retrieval.SNAPSHOT_ACTIVE
        ),
        "snapshot_version_id": snapshot_value,
    }
    # 回放未命中时仍可查看本次检索结果：检索响应与回答响应一起返回。
    retrieval_body = retrieval.build_search_response(
        question=question,
        rows=rows,
        filters=filters,
        review_document_ids=pending,
    )

    outcome = cited_answers.run(
        sample_id=sample_id,
        question=question,
        candidates=rows,
        mode=(payload.mode or "").strip() or cited_answers.REPLAY_MODE,
    )
    if outcome.status_code != 200:
        LOGGER.info(
            "cited answer rejected (scope=%s, sample=%s, status=%s)",
            scope_value,
            sample_id,
            outcome.status_code,
        )
        return _json(outcome.body, outcome.status_code)

    body = dict(outcome.body)
    body["retrieval"] = retrieval_body
    LOGGER.info(
        "cited answer finished (scope=%s, sample=%s, status=%s, evidence=%s, rejected=%s)",
        scope_value,
        sample_id,
        body["status"],
        len(body["evidence"]),
        len(body["rejected_citations"]),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, body)


# --- 按商品隔离批量执行与重试（任务 24） -------------------------------

BATCHES_PATH = "/api/v1/batches"
BATCH_PLAN_PATH = BATCHES_PATH + "/plan"
BATCH_DETAIL_PATH = BATCHES_PATH + "/{batch_id}"
BATCH_DISPATCH_PATH = BATCH_DETAIL_PATH + "/dispatch"
BATCH_RETRY_PATH = BATCH_DETAIL_PATH + "/retry"
BATCH_CANCEL_PATH = BATCH_DETAIL_PATH + "/cancel"

BATCH_SUBMIT_NAMESPACE = "batch:submit"
BATCH_DISPATCH_NAMESPACE = "batch:dispatch"
BATCH_RETRY_NAMESPACE = "batch:retry"
BATCH_CANCEL_NAMESPACE = "batch:cancel"


class BatchPlanRequest(BaseModel):
    """选择范围：只能显式给出商品标识或一个导入批次；``select_all`` 一律拒绝。"""

    model_config = ConfigDict(extra="ignore")

    product_ids: list[str] | None = None
    import_batch_id: str | None = None
    select_all: bool = False
    scope_id: str | None = None


class BatchSubmitRequest(BatchPlanRequest):
    """提交批次：必须带上提交前展示的选择摘要，范围与展示不一致即拒绝。"""

    selection_digest: str
    concurrency_budget: int | None = None


class BatchProductIdsRequest(BaseModel):
    """按款操作：只作用于请求里显式列出的商品。"""

    model_config = ConfigDict(extra="ignore")

    product_ids: list[str]
    scope_id: str | None = None


class BatchScopeRequest(BaseModel):
    """只带范围的请求体：推进由并发预算决定，不接受逐款指定。"""

    model_config = ConfigDict(extra="ignore")

    scope_id: str | None = None


def _batch_known_products(scope_id: str, product_ids: list[str]) -> set[str]:
    """按范围解析实际存在的商品；不在该范围内的一律查不到。"""
    known: set[str] = set()
    for product_id in product_ids:
        record = products.get_product(scope_id, product_id)
        if record is not None:
            known.add(product_id)
    return known


def _batch_import_items(scope_id: str, import_batch_id: str) -> list[dict[str, Any]]:
    """导入批次的明细；已经带任务标识的款在批次内复用原任务。"""
    return import_confirm.list_batch_items(import_batch_id, scope_id)


def _batch_dispatch_item(scope_id: str, item: dict[str, Any]) -> str | None:
    """为这一款入队一个任务；按（批次、商品、尝试次数）幂等，重放不产生第二个任务。"""
    record = products.get_product(scope_id, item["product_id"])
    if record is None:
        raise tasks.TaskStoreError("product unavailable")
    namespace = f"batch:item:{item['batch_id']}"
    key = f"{item['product_id']}:{item['attempt']}"
    creation = tasks.create_task(
        scope_id=scope_id,
        product_id=item["product_id"],
        operation=tasks.PROFILE_CHECK_OPERATION,
        input_revision=int(record.revision),
        idem_namespace=namespace,
        idem_key=key,
        fingerprint=_fingerprint(
            namespace,
            {
                "product_id": item["product_id"],
                "attempt": int(item["attempt"]),
                "input_revision": int(record.revision),
            },
        ),
        note=f"batch {item['batch_id']}",
    )
    body = creation.body if isinstance(creation.body, dict) else {}
    task_id = body.get("task_id")
    return str(task_id) if task_id else None


@app.post(BATCH_PLAN_PATH)
def plan_batch_endpoint(payload: BatchPlanRequest, request: Request) -> Response:
    """提交前展示实际选择集合、摘要与是否复用已有批次。

    纯读端点：不写任何行，也不接幂等存储（同一请求重发必须读到当前状态，而不是
    首次响应）。跨页勾选不会被扩大 —— 「全部商品」与空选择都直接拒绝。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _task_scope(payload.scope_id)
    try:
        outcome = batch_processing.plan_selection(
            scope_id=scope_value,
            product_ids=payload.product_ids,
            import_batch_id=payload.import_batch_id,
            select_all=bool(payload.select_all),
            resolve_products=_batch_known_products,
            resolve_import_items=_batch_import_items,
        )
    except batch_processing.BatchStoreError:
        LOGGER.error("batch plan rejected: batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except products.ProductStoreError:
        LOGGER.error("batch plan rejected: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except import_confirm.ConfirmStoreError:
        LOGGER.error("batch plan rejected: import batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    return _json(outcome.body, outcome.status_code)


@app.post(BATCHES_PATH)
def submit_batch_endpoint(payload: BatchSubmitRequest, request: Request) -> Response:
    """提交批次：范围与提交前展示的摘要必须一致；同一来源复用已有批次，不重复启动。

    本端点不确认任何事实、不批准刊登、不导出、不下载；它只协调每款的执行顺序。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{BATCH_SUBMIT_NAMESPACE}:{scope_value}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = batch_processing.submit_batch(
            scope_id=scope_value,
            selection_digest=payload.selection_digest,
            submit_key=f"{namespace}:{idem_key}",
            product_ids=payload.product_ids,
            import_batch_id=payload.import_batch_id,
            select_all=bool(payload.select_all),
            concurrency_budget=(
                batch_processing.DEFAULT_CONCURRENCY_BUDGET
                if payload.concurrency_budget is None
                else payload.concurrency_budget
            ),
            resolve_products=_batch_known_products,
            resolve_import_items=_batch_import_items,
            dispatch=lambda item: _batch_dispatch_item(scope_value, item),
        )
    except batch_processing.BatchStoreError:
        LOGGER.error("batch submit rejected: batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except products.ProductStoreError:
        LOGGER.error("batch submit rejected: product storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except import_confirm.ConfirmStoreError:
        LOGGER.error("batch submit rejected: import batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code not in (200, 201):
        return _json(outcome.body, outcome.status_code)
    LOGGER.info(
        "batch submitted (scope=%s, created=%s, reused=%s, products=%s)",
        scope_value,
        outcome.body.get("created"),
        outcome.body.get("reused"),
        (outcome.body.get("summary") or {}).get("total"),
    )
    return _task_finish(namespace, idem_key, fingerprint, outcome.status_code, outcome.body)


@app.get(BATCHES_PATH)
def list_batches_endpoint(request: Request) -> Response:
    """列出该范围内的批次及各自的当前汇总；只读。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    limit = request.query_params.get("limit")
    try:
        body = batch_processing.list_batches(
            scope_id=scope_value,
            limit=int(limit) if limit else batch_processing.DEFAULT_LIST_LIMIT,
        )
    except batch_processing.BatchStoreError:
        LOGGER.error("batch list rejected: batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(body, 200)


@app.get(BATCH_DETAIL_PATH)
def read_batch_endpoint(batch_id: str, request: Request) -> Response:
    """按每款当前状态汇总；只读，不推进任何状态。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _task_scope(request.query_params.get("scope_id"))
    limit = request.query_params.get("limit")
    try:
        body = batch_processing.read_batch(
            scope_id=scope_value,
            batch_id=batch_id,
            limit=int(limit) if limit else batch_processing.DEFAULT_HISTORY_LIMIT,
        )
    except batch_processing.BatchNotFoundError:
        return _json({"code": batch_processing.BATCH_NOT_FOUND_CODE, "message": "指定的批次不存在"}, 404)
    except batch_processing.BatchStoreError:
        LOGGER.error("batch read rejected: batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(body, 200)


@app.post(BATCH_DISPATCH_PATH)
def dispatch_batch_endpoint(
    batch_id: str, payload: BatchScopeRequest, request: Request
) -> Response:
    """按并发预算把排队款推进为运行中；等待人工的款已释放执行槽，不阻塞其他款。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{BATCH_DISPATCH_NAMESPACE}:{scope_value}:{batch_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = batch_processing.dispatch_batch(
            scope_id=scope_value,
            batch_id=batch_id,
            dispatch=lambda item: _batch_dispatch_item(scope_value, item),
        )
    except batch_processing.BatchStoreError:
        LOGGER.error("batch dispatch rejected: batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.post(BATCH_RETRY_PATH)
def retry_batch_endpoint(
    batch_id: str, payload: BatchProductIdsRequest, request: Request
) -> Response:
    """只重试选中的失败款：其他款的状态、尝试次数与人工结果一律不动。

    证据缺口不是技术失败，不消耗重试预算，也不可经批量重试；任何一款不可重试就
    整束拒绝，不产生部分写入。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{BATCH_RETRY_NAMESPACE}:{scope_value}:{batch_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = batch_processing.retry_items(
            scope_id=scope_value,
            batch_id=batch_id,
            product_ids=payload.product_ids,
        )
    except batch_processing.BatchStoreError:
        LOGGER.error("batch retry rejected: batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    LOGGER.info(
        "batch retry accepted (scope=%s, batch=%s, products=%s)",
        scope_value,
        batch_id,
        outcome.body.get("retried_product_ids"),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


@app.post(BATCH_CANCEL_PATH)
def cancel_batch_endpoint(
    batch_id: str, payload: BatchProductIdsRequest, request: Request
) -> Response:
    """显式取消选中的未终结款；关闭浏览器、断开连接都不会取消批次。

    等待人工的款被取消时，待审证据原样保留；已终结的款不可取消，整束拒绝。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{BATCH_CANCEL_NAMESPACE}:{scope_value}:{batch_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = batch_processing.cancel_items(
            scope_id=scope_value,
            batch_id=batch_id,
            product_ids=payload.product_ids,
        )
    except batch_processing.BatchStoreError:
        LOGGER.error("batch cancel rejected: batch storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


# --- 预览并确认受控重新生成任务（任务 40） -----------------------------

ASSISTANT_PROPOSALS_PATH = "/api/v1/assistant/proposals"
ASSISTANT_PROPOSAL_DETAIL_PATH = ASSISTANT_PROPOSALS_PATH + "/{proposal_id}"
PROPOSAL_CONFIRM_PATH = "/api/v1/proposals/{proposal_id}/confirm"

ASSISTANT_PROPOSAL_CREATE_NAMESPACE = "assistant-proposals:create"
PROPOSAL_CONFIRM_NAMESPACE = "assistant-proposals:confirm"


class AssistantProposalRequest(BaseModel):
    """助手工具入口：只接受两个提议工具，参数原样交给后端复查。"""

    model_config = ConfigDict(extra="ignore")

    tool: str | None = None
    params: dict | None = None
    question: str | None = None
    ttl_seconds: int | None = None
    scope_id: str | None = None


class ProposalConfirmRequest(BaseModel):
    """确认必须提交预览时展示的摘要；范围、版本或预算不一致即拒绝。"""

    model_config = ConfigDict(extra="ignore")

    scope_digest: str | None = None
    target_digest: str | None = None
    product_ids: list[str] | None = None
    concurrency_budget: int | None = None
    scope_id: str | None = None


def _proposal_unavailable() -> Response:
    LOGGER.error("assistant proposal rejected: storage unavailable")
    return _json(SERVICE_UNAVAILABLE_ERROR, 503)


@app.post(ASSISTANT_PROPOSALS_PATH)
def create_assistant_proposal_endpoint(
    payload: AssistantProposalRequest, request: Request
) -> Response:
    """执行一个提议工具：只产生任务确认卡，不入队任何任务、不派发任何一款。

    白名单之外的工具（改价、确认事实、批准、删除、重置、导出、发布）一律拒绝，
    并只回指人工操作入口；拒绝路径不写任何行。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    tool = (payload.tool or "").strip()
    question = (payload.question or "").strip()
    if not tool or len(question) > assistant_proposals.MAX_QUESTION_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _assistant_scope(payload.scope_id)
    namespace = f"{ASSISTANT_PROPOSAL_CREATE_NAMESPACE}:{scope_value}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        result = assistant_proposals.call_tool(
            tool,
            payload.params or {},
            scope_id=scope_value,
            trace_id=f"trc-{fingerprint[:16]}",
            question=question,
            ttl_seconds=payload.ttl_seconds,
        )
    except assistant_proposals.ProposalStoreError:
        return _proposal_unavailable()
    except listing_revisions.RevisionStoreError:
        return _proposal_unavailable()
    except batch_processing.BatchStoreError:
        return _proposal_unavailable()
    except products.ProductStoreError:
        return _proposal_unavailable()

    if not result.ok:
        body = dict(result.payload or {})
        body.setdefault("code", result.error_code or "PROPOSAL_REJECTED")
        body.setdefault("message", "本次没有产生任何任务预览。")
        body["tool"] = result.tool_name
        body["permission_verdict"] = result.permission_verdict
        body["guarantees"] = assistant_proposals._guarantees()
        body["writes"] = 0
        body["tasks_created"] = 0
        if result.error_code == assistant_proposals.MANUAL_ENTRY_REQUIRED_CODE:
            return _json(body, 403)
        if result.error_code == assistant_proposals.INVALID_TOOL_PARAMS_CODE:
            return _json(body, 422)
        return _json(body, 422)

    body = dict(result.payload or {})
    body["card"] = result.card
    body["tool"] = result.tool_name
    body["permission_verdict"] = result.permission_verdict
    LOGGER.info(
        "assistant proposal created (scope=%s, tool=%s, products=%s, enqueued=0)",
        scope_value,
        result.tool_name,
        (body.get("proposal") or {}).get("product_count"),
    )
    return _task_finish(namespace, idem_key, fingerprint, 201, body)


@app.get(ASSISTANT_PROPOSAL_DETAIL_PATH)
def read_assistant_proposal_endpoint(proposal_id: str, request: Request) -> Response:
    """按范围读取提议与真实进度卡；只读，不推进任何状态，也不入队。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    scope_value = _assistant_scope(request.query_params.get("scope_id"))
    try:
        body = assistant_proposals.read_proposal(
            scope_id=scope_value,
            proposal_id=proposal_id,
        )
    except assistant_proposals.ProposalStoreError:
        return _proposal_unavailable()
    except listing_revisions.RevisionStoreError:
        return _proposal_unavailable()
    except batch_processing.BatchStoreError:
        return _proposal_unavailable()
    except batch_processing.BatchNotFoundError:
        return _json(
            {"code": batch_processing.BATCH_NOT_FOUND_CODE, "message": "指定的批次不存在"},
            404,
        )
    if body.get("code") == assistant_proposals.PROPOSAL_NOT_FOUND_CODE:
        return _json(body, 404)
    return _json(body, 200)


@app.post(PROPOSAL_CONFIRM_PATH)
def confirm_proposal_endpoint(
    proposal_id: str, payload: ProposalConfirmRequest, request: Request
) -> Response:
    """admin 主动确认：重新核对范围、版本、有效期与预算后才入队，且只入队一次。

    本端点不是助手工具：助手不能代调。确认不确认事实、不批准刊登、不导出、不下载、
    不发布；重生成结果仍是候选，必须由人工另行采纳。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _assistant_scope(payload.scope_id)
    namespace = f"{PROPOSAL_CONFIRM_NAMESPACE}:{scope_value}:{proposal_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        outcome = assistant_proposals.confirm_proposal(
            scope_id=scope_value,
            proposal_id=proposal_id,
            scope_digest=payload.scope_digest or "",
            target_digest=payload.target_digest or "",
            confirm_key=f"{namespace}:{idem_key}",
            product_ids=payload.product_ids,
            concurrency_budget=payload.concurrency_budget,
            dispatch=lambda item: _batch_dispatch_item(scope_value, item),
        )
    except assistant_proposals.ProposalStoreError:
        return _proposal_unavailable()
    except listing_revisions.RevisionStoreError:
        return _proposal_unavailable()
    except batch_processing.BatchStoreError:
        return _proposal_unavailable()
    except products.ProductStoreError:
        return _proposal_unavailable()

    if outcome.status_code != 200:
        return _json(outcome.body, outcome.status_code)
    LOGGER.info(
        "assistant proposal confirmed (scope=%s, proposal=%s, replayed=%s, tasks=%s)",
        scope_value,
        proposal_id,
        outcome.body.get("replayed"),
        outcome.body.get("tasks_created"),
    )
    return _task_finish(namespace, idem_key, fingerprint, 200, outcome.body)


# --- 阻断原因解释（任务 39，纯只读） ------------------------------------

ASSISTANT_DIAGNOSIS_PATH = "/api/v1/assistant/diagnoses"


class AssistantDiagnosisRequest(BaseModel):
    """助手解释入口：只读，参数原样交给后端复查；不接受任何写意图。"""

    model_config = ConfigDict(extra="ignore")

    question: str | None = None
    product_id: str | None = None
    supplier_product_no: str | None = None
    task_id: str | None = None
    revision_version: int | None = None
    plan: list[dict] | None = None
    scope_id: str | None = None


def _diagnosis_unavailable() -> Response:
    LOGGER.error("assistant diagnosis rejected: storage unavailable")
    return _json(SERVICE_UNAVAILABLE_ERROR, 503)


@app.post(ASSISTANT_DIAGNOSIS_PATH)
def create_assistant_diagnosis_endpoint(
    payload: AssistantDiagnosisRequest, request: Request
) -> Response:
    """解释某款商品为什么被阻断；纯只读，不写任何行，也不接幂等存储。

    纯读端点不接 ``_task_replay`` / ``_task_finish``：幂等存储会把首次响应固化，
    补价后用同一条件重问会拿到过期结论。工具白名单只有五类只读查询，写意图一律
    拒绝并只回指人工操作入口。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    question = (payload.question or "").strip()
    if not question or len(question) > assistant_diagnosis.MAX_QUESTION_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    scope_value = _assistant_scope(payload.scope_id)
    fingerprint = _fingerprint("assistant-diagnoses", payload.model_dump())
    try:
        outcome = assistant_diagnosis.explain_blocking(
            scope_id=scope_value,
            question=question,
            product_id=payload.product_id,
            supplier_product_no=payload.supplier_product_no,
            task_id=payload.task_id,
            revision_version=payload.revision_version,
            plan=payload.plan,
            trace_id=f"trc-{fingerprint[:16]}",
        )
    except (
        ImportError,
        products.ProductStoreError,
        skus.SkuStoreError,
        supplier_links.SupplierLinksStoreError,
        tasks.TaskStoreError,
        listings.ListingStoreError,
        claim_review.ClaimReviewStoreError,
        listing_revisions.RevisionStoreError,
        evidence_review.ReviewStoreError,
        understanding_workflow.WorkflowStoreError,
        knowledge.KnowledgeStoreError,
    ):
        return _diagnosis_unavailable()

    LOGGER.info(
        "assistant diagnosis answered (scope=%s, status=%s, writes=0)",
        scope_value,
        outcome.body.get("status"),
    )
    return _json(outcome.body, outcome.status_code)


# --- 助手任务成功与权限边界评测（任务 43，隔离实例回放） -----------------

ASSISTANT_EVALUATION_PATH = "/api/v1/assistant/evaluations"


class AssistantEvaluationRequest(BaseModel):
    """评测入口：只接受场景筛选，不接受任何范围标识，也不接受任何写意图。"""

    model_config = ConfigDict(extra="ignore")

    scenario_ids: list[str] | None = None
    run_id: str | None = None


@app.post(ASSISTANT_EVALUATION_PATH)
def create_assistant_evaluation_endpoint(
    payload: AssistantEvaluationRequest, request: Request
) -> Response:
    """在自建的隔离实例里回放助手场景；不读取也不写入任何普通业务数据。

    本端点**不接受范围标识**：评测范围一律由评测台自建并带 ``eval-`` 前缀，
    因此调用方无法把评测指向任何普通业务范围。纯回放端点不接 ``_task_replay``
    / ``_task_finish``：幂等存储会把首次响应固化，重跑会拿到过期的判分。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    run_id = (payload.run_id or "").strip() or None
    if run_id is not None and len(run_id) > assistant_evaluation.MAX_ID_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    try:
        report = assistant_evaluation.run_evaluation(
            run_id=run_id, scenario_ids=payload.scenario_ids
        )
    except assistant_evaluation.EvaluationScenarioError:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    except assistant_evaluation.EvaluationIsolationError:
        LOGGER.error("assistant evaluation refused: isolation boundary")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info(
        "assistant evaluation replayed (run=%s, scenarios=%s, passed=%s)",
        report["run_id"],
        report["scenario_count"],
        report["run_passed"],
    )
    return _json(report, 200)


@app.get(ASSISTANT_EVALUATION_PATH + "/scenarios")
def list_assistant_evaluation_scenarios(request: Request) -> Response:
    """读取 15 个场景的完整标注；只读，不回放，也不接触任何业务数据。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(
        {
            "evaluation_version": assistant_evaluation.EVALUATION_VERSION,
            "capability": assistant_evaluation.CAPABILITY,
            "mode": assistant_evaluation.MODE,
            "scenarios": assistant_evaluation.scenario_catalogue(),
            "guarantees": assistant_evaluation._guarantees(),
        },
        200,
    )


# --- 商品评测集与 Prompt 对照（任务 41，隔离环境回放） -------------------

PRODUCT_EVALUATION_PATH = "/api/v1/product-evaluations"


class ProductEvaluationRequest(BaseModel):
    """评测入口：只接受样本与方案筛选，不接受任何范围标识，也不接受任何写意图。"""

    model_config = ConfigDict(extra="ignore")

    case_ids: list[str] | None = None
    variant_ids: list[str] | None = None
    run_id: str | None = None


@app.post(PRODUCT_EVALUATION_PATH)
def create_product_evaluation_endpoint(
    payload: ProductEvaluationRequest, request: Request
) -> Response:
    """在隔离环境里回放 20 个商品样本与四种方案；不读取也不写入任何普通业务数据。

    本端点**不接受范围标识**：评测资料全部来自评测台自建的样本夹具。纯回放端点不接
    ``_task_replay`` / ``_task_finish``：幂等存储会把首次响应固化，重跑会拿到过期的判分。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    run_id = (payload.run_id or "").strip() or None
    if run_id is not None and len(run_id) > product_evaluation.MAX_ID_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    try:
        report = product_evaluation.run_evaluation(
            run_id=run_id,
            case_ids=payload.case_ids,
            variant_ids=payload.variant_ids,
        )
    except product_evaluation.EvaluationRequestError:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    except product_evaluation.EvaluationDatasetError:
        LOGGER.error("product evaluation refused: dataset is not self-consistent")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info(
        "product evaluation replayed (run=%s, cases=%s, passed=%s)",
        report["run_id"],
        report["dataset"]["case_count"],
        report["run_passed"],
    )
    return _json(report, 200)


@app.get(PRODUCT_EVALUATION_PATH + "/cases")
def list_product_evaluation_cases(request: Request) -> Response:
    """读取 20 个样本的完整标注与四种方案；只读，不回放，也不接触任何业务数据。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(
        {
            "evaluation_version": product_evaluation.EVALUATION_VERSION,
            "capability": product_evaluation.CAPABILITY,
            "mode": product_evaluation.MODE,
            "dataset_version": product_evaluation.DATASET_VERSION,
            "variants": product_evaluation.variant_catalogue(),
            "cases": product_evaluation.case_catalogue(),
            "untested": [dict(item) for item in product_evaluation.UNTESTED_ITEMS],
            "guarantees": product_evaluation._guarantees(),
        },
        200,
    )


# --- 50 题检索与引用评测（任务 42，隔离环境回放） -----------------------

RETRIEVAL_EVALUATION_PATH = "/api/v1/retrieval-evaluations"


class RetrievalEvaluationRequest(BaseModel):
    """评测入口：只接受题目与策略筛选，不接受任何范围标识，也不接受任何写意图。"""

    model_config = ConfigDict(extra="ignore")

    question_ids: list[str] | None = None
    strategy_ids: list[str] | None = None
    run_id: str | None = None


@app.post(RETRIEVAL_EVALUATION_PATH)
def create_retrieval_evaluation_endpoint(
    payload: RetrievalEvaluationRequest, request: Request
) -> Response:
    """在隔离环境里回放 50 道题与三种核心检索策略；不读取也不写入任何普通业务数据。

    本端点**不接受范围标识**：语料、题目与标注全部来自评测台自建夹具。纯回放端点不接
    ``_task_replay`` / ``_task_finish``：幂等存储会把首次响应固化，重跑会拿到过期的判分。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    run_id = (payload.run_id or "").strip() or None
    if run_id is not None and len(run_id) > retrieval_evaluation.MAX_ID_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    try:
        report = retrieval_evaluation.run_evaluation(
            run_id=run_id,
            question_ids=payload.question_ids,
            strategy_ids=payload.strategy_ids,
        )
    except retrieval_evaluation.EvaluationRequestError:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    except retrieval_evaluation.EvaluationDatasetError:
        LOGGER.error("retrieval evaluation refused: dataset is not self-consistent")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    LOGGER.info(
        "retrieval evaluation replayed (run=%s, questions=%s, passed=%s)",
        report["run_id"],
        report["dataset"]["question_count"],
        report["run_passed"],
    )
    return _json(report, 200)


@app.get(RETRIEVAL_EVALUATION_PATH + "/questions")
def list_retrieval_evaluation_questions(request: Request) -> Response:
    """读取 50 道题的完整标注、策略表与语料快照；只读，不回放，也不接触任何业务数据。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(
        {
            "evaluation_version": retrieval_evaluation.EVALUATION_VERSION,
            "capability": retrieval_evaluation.CAPABILITY,
            "mode": retrieval_evaluation.MODE,
            "dataset_version": retrieval_evaluation.DATASET_VERSION,
            "corpus_version": retrieval_evaluation.CORPUS_VERSION,
            "strategies": retrieval_evaluation.strategy_catalogue(),
            "questions": retrieval_evaluation.question_catalogue(),
            "corpus": retrieval_evaluation.corpus_catalogue(),
            "untested": [dict(item) for item in retrieval_evaluation.UNTESTED_ITEMS],
            "guarantees": retrieval_evaluation._guarantees(),
        },
        200,
    )


# --- 追踪单款执行与模型用量（任务 44，观测台） -------------------------

LOCAL_TRACE_PATH = PRODUCTS_PATH + "/{product_id}/local-trace"
LOCAL_TRACE_SPANS_PATH = "/api/v1/local-traces/spans"
LOCAL_TRACE_HEALTH_PATH = "/api/v1/local-traces/health"


class LocalTraceSpanRequest(BaseModel):
    """记录一条跨度：只写追踪表，不写任何业务记录，也不接受任何写意图。"""

    model_config = ConfigDict(extra="ignore")

    kind: str
    name: str
    status: str
    started_at: str
    ended_at: str | None = None
    span_id: str | None = None
    trace_id: str | None = None
    parent_span_id: str | None = None
    product_id: str | None = None
    batch_id: str | None = None
    task_id: str | None = None
    thread_id: str | None = None
    input_generation: int | None = None
    input_version: str | None = None
    attempt: int | None = 1
    wait_kind: str | None = None
    duration_ms: int | None = None
    error_code: str | None = None
    error_category: str | None = None
    request_id: str | None = None
    model: str | None = None
    model_version: str | None = None
    template_version: str | None = None
    output_contract_version: str | None = None
    usage: dict | None = None
    unit_price: dict | None = None
    billed: dict | None = None
    mode: str | None = None
    capability: str | None = None
    finish_reason: str | None = None
    detail: dict | None = None
    scope_id: str | None = None


@app.post(LOCAL_TRACE_SPANS_PATH)
def create_local_trace_span_endpoint(
    payload: LocalTraceSpanRequest, request: Request
) -> Response:
    """记录一条追踪跨度。

    **追踪故障不改变业务决定**：诊断输出关闭、参数不合法或存储不可用都只让响应里的
    ``recorded`` 变成假并给出原因，端点本身仍返回 200。本端点不接幂等存储：同一
    ``span_id`` 重复提交靠追踪表自己的唯一键收敛，不冻结首次响应。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _task_scope(payload.scope_id)
    if payload.kind == local_tracing.KIND_MODEL:
        outcome = local_tracing.record_model_attempt(
            scope_id=scope_value,
            product_id=payload.product_id or "",
            capability=payload.capability or payload.name,
            attempt=payload.attempt,
            started_at=payload.started_at,
            ended_at=payload.ended_at,
            status=payload.status,
            mode=payload.mode or local_tracing.MODE,
            finish_reason=payload.finish_reason,
            request_id=payload.request_id,
            model=payload.model,
            model_version=payload.model_version,
            template_version=payload.template_version,
            output_contract_version=payload.output_contract_version,
            usage=payload.usage,
            unit_price=payload.unit_price,
            billed=payload.billed,
            error_code=payload.error_code,
            error_category=payload.error_category,
            span_id=payload.span_id,
            trace_id=payload.trace_id,
            parent_span_id=payload.parent_span_id,
            batch_id=payload.batch_id,
            task_id=payload.task_id,
            thread_id=payload.thread_id,
            input_generation=payload.input_generation,
            input_version=payload.input_version,
            duration_ms=payload.duration_ms,
            detail=payload.detail,
        )
    else:
        outcome = local_tracing.record_span(
            scope_id=scope_value,
            kind=payload.kind,
            name=payload.name,
            status=payload.status,
            started_at=payload.started_at,
            ended_at=payload.ended_at,
            span_id=payload.span_id,
            trace_id=payload.trace_id,
            parent_span_id=payload.parent_span_id,
            product_id=payload.product_id,
            batch_id=payload.batch_id,
            task_id=payload.task_id,
            thread_id=payload.thread_id,
            input_generation=payload.input_generation,
            input_version=payload.input_version,
            attempt=payload.attempt,
            wait_kind=payload.wait_kind or local_tracing.WAIT_PROCESSING,
            duration_ms=payload.duration_ms,
            error_code=payload.error_code,
            error_category=payload.error_category,
            request_id=payload.request_id,
            model=payload.model,
            model_version=payload.model_version,
            template_digest_value=local_tracing.template_digest(
                payload.template_version, payload.output_contract_version
            ),
            schema_digest_value=local_tracing.schema_digest(
                payload.output_contract_version
            ),
            usage=payload.usage,
            detail=payload.detail,
        )

    return _json(
        {
            "tracing_version": local_tracing.TRACING_VERSION,
            "capability": local_tracing.CAPABILITY,
            "mode": local_tracing.MODE,
            "recorded": bool(outcome.get("recorded")),
            "span_id": outcome.get("span_id"),
            "reason": outcome.get("reason"),
            "redaction": outcome.get("redaction"),
            "diagnostics": local_tracing.tracing_health(),
            "guarantees": local_tracing._guarantees(),
        },
        200,
    )


@app.get(LOCAL_TRACE_PATH)
def read_local_trace_endpoint(product_id: str, request: Request) -> Response:
    """按业务标识与父 Trace 串联批次、运行、步骤、模型、审核与恢复；只读。

    纯读端点不接 ``_task_replay`` / ``_task_finish``：幂等存储会把首次响应固化，
    补录跨度后重读会拿到过期的报告。任何来源不可用都只让该来源标为不可用。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error

    scope_value = _task_scope(request.query_params.get("scope_id"))
    task_id = (request.query_params.get("task_id") or "").strip() or None
    batch_id = (request.query_params.get("batch_id") or "").strip() or None
    thread_id = (request.query_params.get("thread_id") or "").strip() or None
    trace_id = (request.query_params.get("trace_id") or "").strip() or None
    limit = request.query_params.get("limit")
    try:
        body = local_tracing.trace_product(
            scope_id=scope_value,
            product_id=product_id,
            task_id=task_id,
            batch_id=batch_id,
            thread_id=thread_id,
            trace_id=trace_id,
            limit=int(limit) if limit else local_tracing.DEFAULT_LIMIT,
        )
    except (TypeError, ValueError):
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(body, 200)


@app.get(LOCAL_TRACE_HEALTH_PATH)
def read_local_trace_health_endpoint(request: Request) -> Response:
    """追踪自身的健康状况与保证；只读，不接触任何业务记录。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(
        {
            "tracing_version": local_tracing.TRACING_VERSION,
            "capability": local_tracing.CAPABILITY,
            "mode": local_tracing.MODE,
            "diagnostics": local_tracing.tracing_health(),
            "span_kinds": list(local_tracing.VALID_KINDS),
            "span_statuses": list(local_tracing.VALID_STATUSES),
            "wait_kinds": list(local_tracing.VALID_WAIT_KINDS),
            "cost_kinds": list(local_tracing.VALID_COST_KINDS),
            "error_categories": list(local_tracing.VALID_CATEGORIES),
            "retry_scope_note": local_tracing.RETRY_SCOPE_NOTE,
            "untested": [dict(item) for item in local_tracing.UNTESTED_ITEMS],
            "guarantees": local_tracing._guarantees(),
        },
        200,
    )


# --- 实验报告与业务验收结果（任务 45，只读汇总） ------------------------

EXPERIMENT_REPORT_PATH = "/api/v1/experiment-reports"


class ExperimentReportRequest(BaseModel):
    """报告入口：只接受运行记录与只读定位参数，不接受任何写意图。"""

    model_config = ConfigDict(extra="ignore")

    checks: list[dict] | None = None
    claims: list[dict] | None = None
    facts: list[dict] | None = None
    sku_registry: dict[str, list[str]] | None = None
    attempts: list[dict] | None = None
    delivery: dict | None = None
    latency_samples: list[int] | None = None
    export_ids: list[str] | None = None
    scope_id: str | None = None
    product_id: str | None = None
    run_id: str | None = None


def _experiment_report_body(payload: ExperimentReportRequest) -> dict[str, Any]:
    return experiment_report.build_report(
        checks=payload.checks,
        claims=payload.claims,
        facts=payload.facts,
        sku_registry=payload.sku_registry,
        attempts=payload.attempts,
        delivery=payload.delivery,
        latency_samples=payload.latency_samples,
        export_ids=payload.export_ids,
        scope_id=payload.scope_id,
        product_id=payload.product_id,
        run_id=payload.run_id,
    )


@app.post(EXPERIMENT_REPORT_PATH)
def create_experiment_report_endpoint(
    payload: ExperimentReportRequest, request: Request
) -> Response:
    """导入运行记录并即时汇总一份只读实验报告。

    本端点**不接幂等存储**：报告是即时汇总，幂等会把首次响应固化，重跑会拿到过期的
    结论。范围标识只用于只读定位（Trace 与导出记录）；省略时对应章节显示未测，
    不会隐式读取任何范围。报告不落库，也不写任何业务记录。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    run_id = (payload.run_id or "").strip() or None
    if run_id is not None and len(run_id) > experiment_report.MAX_ID_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    try:
        body = _experiment_report_body(payload)
    except experiment_report.ExperimentReportError:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    LOGGER.info(
        "experiment report summarized (run=%s, verdict=%s, violations=%s)",
        body["run_id"],
        body["verdict"]["status"],
        body["verdict"]["hard_violation_count"],
    )
    return _json(body, 200)


@app.get(EXPERIMENT_REPORT_PATH)
def read_experiment_report_endpoint(request: Request) -> Response:
    """不带导入记录的默认报告：验收用例与故障演练一律显示未跑；只读。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error

    try:
        body = experiment_report.build_report(
            scope_id=request.query_params.get("scope_id"),
            product_id=request.query_params.get("product_id"),
        )
    except experiment_report.ExperimentReportError:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    return _json(body, 200)


@app.get(EXPERIMENT_REPORT_PATH + "/catalogue")
def read_experiment_report_catalogue(request: Request) -> Response:
    """验收用例、故障演练、硬性违规与优化目标目录；只读，不回放。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(
        {
            "report_version": experiment_report.REPORT_VERSION,
            "capability": experiment_report.CAPABILITY,
            "mode": experiment_report.MODE,
            "acceptance": experiment_report.acceptance_catalogue(),
            "hard_violations": experiment_report.hard_violation_catalogue(),
            "targets": experiment_report.target_catalogue(),
            "auxiliary_scoring": experiment_report.auxiliary_scoring_status(),
            "untested": [dict(item) for item in experiment_report.UNTESTED_ITEMS],
            "guarantees": experiment_report._guarantees(),
        },
        200,
    )


# --- 按样本比较两次实验（任务 51，只读对比） ----------------------------

EXPERIMENT_COMPARISON_PATH = "/api/v1/experiment-comparisons"


class ExperimentComparisonRequest(BaseModel):
    """对比入口：只接受两份运行报告对象，不接受任何写意图。"""

    model_config = ConfigDict(extra="ignore")

    left: dict
    right: dict
    comparison_id: str | None = None


@app.post(EXPERIMENT_COMPARISON_PATH)
def create_experiment_comparison_endpoint(
    payload: ExperimentComparisonRequest, request: Request
) -> Response:
    """按稳定样本身份比较两份运行报告。

    本端点**不接幂等存储**：对比是即时汇总，幂等会把首次响应固化，换一份报告重发会拿到
    过期的结论。仓库里没有持久化的运行记录存储，两份报告都由调用方提供；本端点不执行
    任何实验，也不写任何业务记录。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    comparison_id = (payload.comparison_id or "").strip() or None
    if comparison_id is not None and len(comparison_id) > experiment_comparison.MAX_ID_LENGTH:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)
    try:
        body = experiment_comparison.compare_runs(
            payload.left,
            payload.right,
            comparison_id=comparison_id,
        )
    except experiment_comparison.ExperimentComparisonError:
        return _json(UNPROCESSABLE_ENTITY_ERROR, 422)

    LOGGER.info(
        "experiment comparison summarized (id=%s, paired=%s, status=%s)",
        body["comparison_id"],
        body["pairing"]["counts"]["paired"],
        body["conclusion"]["status"],
    )
    return _json(body, 200)


@app.get(EXPERIMENT_COMPARISON_PATH + "/catalogue")
def read_experiment_comparison_catalogue(request: Request) -> Response:
    """对比维度、硬性违规目录与结构性保证；只读，不执行任何实验。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(
        {
            "comparison_version": experiment_comparison.COMPARISON_VERSION,
            "capability": experiment_comparison.CAPABILITY,
            "mode": experiment_comparison.MODE,
            "conditions": experiment_comparison.condition_catalogue(),
            "hard_violations": experiment_comparison.hard_violation_catalogue(),
            "run_modes": [
                {"mode": name, "label": experiment_comparison.MODE_LABELS[name]}
                for name in sorted(experiment_comparison.VALID_RUN_MODES)
            ],
            "sample_statuses": [
                {"status": name, "label": experiment_comparison.SAMPLE_STATUS_LABELS[name]}
                for name in sorted(experiment_comparison.VALID_SAMPLE_STATUSES)
            ],
            "run_store": {
                "available": False,
                "reason": "仓库里没有持久化的运行记录存储；对比只接受调用方提供的两份报告对象。",
            },
            "untested": [dict(item) for item in experiment_comparison.UNTESTED_ITEMS],
            "guarantees": experiment_comparison.guarantees(),
        },
        200,
    )


# --- 按货号批量导入 ZIP 图片（任务 46） --------------------------------

ZIP_IMAGE_IMPORTS_PATH = "/api/v1/zip-image-imports"


class ZipImageImportSelection(BaseModel):
    """一条显式选择：条目 + 已存在的目标款式与规格。"""

    model_config = ConfigDict(extra="ignore")

    entry_id: str = ""
    product_id: str = ""
    sku_id: str | None = None


class ZipImageImportConfirmRequest(BaseModel):
    """确认建立关联的请求体；必须逐条显式给出目标。"""

    model_config = ConfigDict(extra="ignore")

    selections: list[ZipImageImportSelection] = []
    expected_revision: int | None = None
    scope_id: str | None = None


class ZipImageImportCancelRequest(BaseModel):
    """取消一次预览的请求体。"""

    model_config = ConfigDict(extra="ignore")

    scope_id: str | None = None


@app.post(ZIP_IMAGE_IMPORTS_PATH + "/preview")
async def preview_zip_image_import_endpoint(request: Request) -> Response:
    """上传按货号组织的本地图片包，生成匹配清单；不建立任何关联。

    结构性闸门命中时整包拒绝且不暂存任何内容；本模块从不新增商品或规格。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    body_budget = zip_image_import.MAX_ARCHIVE_BYTES + assets.MULTIPART_OVERHEAD_BYTES
    declared_length = (request.headers.get("content-length") or "").strip()
    if declared_length.isdigit() and int(declared_length) > body_budget:
        return _json(ASSET_TOO_LARGE_ERROR, 413)

    content_type = request.headers.get("content-type") or ""
    if not content_type.lower().startswith("multipart/form-data"):
        return _json(INVALID_REQUEST_ERROR, 400)

    try:
        body = await assets.read_request_body(
            request, body_budget, assets.READ_DEADLINE_SECONDS
        )
    except assets.AssetTooLarge:
        return _json(ASSET_TOO_LARGE_ERROR, 413)
    except assets.AssetReadTimeout:
        return _json(ASSET_READ_TIMEOUT_ERROR, 408)
    except Exception:  # noqa: BLE001 - 读取失败按请求格式不正确处理
        return _json(INVALID_REQUEST_ERROR, 400)

    try:
        parts = assets.parse_multipart(body, content_type)
    except assets.AssetTooLarge:
        return _json(ASSET_TOO_LARGE_ERROR, 413)
    except assets.InvalidMultipart:
        return _json(INVALID_REQUEST_ERROR, 400)

    file_part = None
    fields: dict[str, str] = {}
    for part in parts:
        if part.name == "file" and part.is_file:
            if file_part is None:
                file_part = part
        elif part.filename is None:
            fields[part.name] = part.data.decode("utf-8", errors="replace")

    if file_part is None:
        return _json(INVALID_REQUEST_ERROR, 400)

    scope_value = (fields.get("scope_id") or "").strip() or NORMAL_SCOPE_ID
    if not assets.is_valid_scope_id(scope_value):
        return _json(INVALID_REQUEST_ERROR, 400)
    supplier_value = (fields.get("supplier_id") or "").strip() or None

    archive = file_part.data
    fingerprint = _fingerprint(
        ZIP_IMAGE_IMPORTS_PATH + ":preview",
        {
            "digest": assets.compute_digest(archive),
            "scope_id": scope_value,
            "supplier_id": supplier_value,
        },
    )
    replay = _task_replay(ZIP_IMAGE_IMPORTS_PATH + ":preview", idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        body_payload = zip_image_import.preview_archive(
            archive, scope_value, supplier_value
        )
    except zip_image_import.ArchiveRejected as exc:
        LOGGER.info("zip image import rejected (reason=%s)", exc.reason)
        return _json(exc.to_payload(), 422)
    except zip_image_import.SelectionError as exc:
        return _json({"code": exc.reason, "message": exc.message}, 422)
    except zip_image_import.RunStoreError:
        LOGGER.error("zip image import failed: run storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except Exception:  # noqa: BLE001 - 统一按存储不可用处理，不泄漏细节
        LOGGER.error("zip image import failed: unexpected failure")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _task_finish(
        ZIP_IMAGE_IMPORTS_PATH + ":preview", idem_key, fingerprint, 200, body_payload
    )


@app.post(ZIP_IMAGE_IMPORTS_PATH + "/{run_id}/confirm")
def confirm_zip_image_import_endpoint(
    run_id: str,
    payload: ZipImageImportConfirmRequest,
    request: Request,
) -> Response:
    """按操作员显式给出的目标建立图片关联；失败时补偿删除本次新建的关联。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{ZIP_IMAGE_IMPORTS_PATH}:confirm:{scope_value}:{run_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    selections = [
        {
            "entry_id": item.entry_id,
            "product_id": item.product_id,
            "sku_id": item.sku_id,
        }
        for item in payload.selections
    ]

    try:
        body_payload = zip_image_import.confirm_run(
            scope_value, run_id, selections, payload.expected_revision
        )
    except zip_image_import.RunNotFound as exc:
        return _json({"code": exc.reason, "message": exc.message}, 404)
    except zip_image_import.RunStateError as exc:
        return _json({"code": exc.reason, "message": exc.message}, 409)
    except zip_image_import.SelectionError as exc:
        return _json({"code": exc.reason, "message": exc.message}, 422)
    except zip_image_import.ApplyFailed as exc:
        LOGGER.warning("zip image import apply failed (run=%s)", run_id)
        return _json({"code": exc.reason, "message": exc.message, **exc.report}, 409)
    except zip_image_import.RunStoreError:
        LOGGER.error("zip image import confirm failed: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except Exception:  # noqa: BLE001 - 统一按存储不可用处理，不泄漏细节
        LOGGER.error("zip image import confirm failed: unexpected failure")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _task_finish(namespace, idem_key, fingerprint, 200, body_payload)


@app.post(ZIP_IMAGE_IMPORTS_PATH + "/{run_id}/cancel")
def cancel_zip_image_import_endpoint(
    run_id: str,
    payload: ZipImageImportCancelRequest,
    request: Request,
) -> Response:
    """取消一次预览：只回收本次运行新建且仍未被引用的暂存内容。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    idem_key = (request.headers.get(IDEMPOTENCY_HEADER_NAME) or "").strip()
    if not idem_key:
        return _json(MISSING_IDEMPOTENCY_KEY_ERROR, 400)

    scope_value = _task_scope(payload.scope_id)
    namespace = f"{ZIP_IMAGE_IMPORTS_PATH}:cancel:{scope_value}:{run_id}"
    fingerprint = _fingerprint(namespace, payload.model_dump())
    replay = _task_replay(namespace, idem_key, fingerprint)
    if replay is not None:
        return replay

    try:
        body_payload = zip_image_import.cancel_run(scope_value, run_id)
    except zip_image_import.RunNotFound as exc:
        return _json({"code": exc.reason, "message": exc.message}, 404)
    except zip_image_import.RunStateError as exc:
        return _json({"code": exc.reason, "message": exc.message}, 409)
    except zip_image_import.RunStoreError:
        LOGGER.error("zip image import cancel failed: storage unavailable")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)
    except Exception:  # noqa: BLE001 - 统一按存储不可用处理，不泄漏细节
        LOGGER.error("zip image import cancel failed: unexpected failure")
        return _json(SERVICE_UNAVAILABLE_ERROR, 503)

    return _task_finish(namespace, idem_key, fingerprint, 200, body_payload)


@app.get(ZIP_IMAGE_IMPORTS_PATH + "/catalogue")
def read_zip_image_import_catalogue(request: Request) -> Response:
    """上限、格式白名单、原因码与结构性保证；只读。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(zip_image_import.catalogue(), 200)


# --- 助手卡片跨页联动（任务 53） ---------------------------------------


ASSISTANT_CARD_LINKS_PATH = "/api/v1/assistant/card-links"


class CardLinkResolveRequest(BaseModel):
    """联动解析入口：只读，参数原样交给后端复查；不接受任何写意图。"""

    model_config = ConfigDict(extra="ignore")

    target_kind: str | None = None
    target_id: str | None = None
    product_id: str | None = None
    thread_id: str | None = None
    expected_revision: int | None = None
    origin: dict | None = None
    scope_id: str | None = None


class CardLinkTaskSyncRequest(BaseModel):
    """断线恢复入口：按游标补发事件并同步最新任务快照；只读。"""

    model_config = ConfigDict(extra="ignore")

    task_id: str | None = None
    after_event_id: int | None = None
    limit: int | None = None
    scope_id: str | None = None


@app.post(ASSISTANT_CARD_LINKS_PATH + "/resolve")
def resolve_assistant_card_link_endpoint(
    payload: CardLinkResolveRequest, request: Request
) -> Response:
    """把卡片上的建议目标解析成受控业务页面。

    纯读：不接幂等存储，不入队，不写任何业务记录，不替用户确认任何事情。
    目标不是自由链接：类型与标识都必须在受控清单内，越界一律拒绝。
    """
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _assistant_scope(payload.scope_id)
    outcome = assistant_card_links.resolve_link(
        assistant_card_links.LinkRequest(
            scope_id=scope_value,
            target_kind=payload.target_kind or "",
            target_id=payload.target_id or "",
            product_id=payload.product_id,
            thread_id=payload.thread_id,
            expected_revision=payload.expected_revision,
            origin=payload.origin,
        )
    )
    return _json(outcome.body, outcome.status_code)


@app.post(ASSISTANT_CARD_LINKS_PATH + "/task-sync")
def sync_assistant_card_task_endpoint(
    payload: CardLinkTaskSyncRequest, request: Request
) -> Response:
    """断线恢复：同步最新任务快照并按游标补发事件；只读，不触发任何新操作。"""
    token_digest, error = _authenticate(request)
    if error is not None:
        return error
    write_error = _authorize_write(request, token_digest)
    if write_error is not None:
        return write_error

    scope_value = _assistant_scope(payload.scope_id)
    outcome = assistant_card_links.sync_task(
        assistant_card_links.TaskSyncRequest(
            scope_id=scope_value,
            task_id=payload.task_id or "",
            after_event_id=payload.after_event_id,
            limit=(
                payload.limit
                if payload.limit is not None
                else assistant_card_links.DEFAULT_EVENT_LIMIT
            ),
        )
    )
    return _json(outcome.body, outcome.status_code)


@app.get(ASSISTANT_CARD_LINKS_PATH + "/catalogue")
def read_assistant_card_link_catalogue(request: Request) -> Response:
    """受控目标类型、受控页面、判定状态、原因码与上限；只读。"""
    _token_digest, error = _authenticate(request)
    if error is not None:
        return error
    return _json(assistant_card_links.catalogue(), 200)
