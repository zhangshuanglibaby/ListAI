"""#31 本地模拟预览与整款导出预检（只读）。

本模块只做两件事：**按规格展示本地模拟预览**，以及**对多款商品做整款导出预检**。
它不写任何文件、不生成任何导出内容、不新增任何置真路径：

- ``approved`` 仍然只能由 #30 的人工 ``approve`` 路径置真；本模块对审批存储只有读权限；
- ``approved_for_export`` 恒为假（#30 的库层 ``CHECK (approved_for_export = FALSE)`` 钉住），
  本模块不提供任何写入面，因此不可能把它置真；
- ``confirmed`` 仍然只能由 #22 的人工 ``accept`` / ``correct`` 置真；本模块不触碰核实存储的写面。

**预检复用 #30 的同一套时效判定**：``claim_review._approval_currency`` 的七维绑定
（``revision_id`` / ``content_digest`` / ``fact_revision`` / ``listing_revision`` /
``rule_set_digest`` / ``variant_set_digest`` / ``price_digest``）在这里被原样调用，
本模块不另写一份「批准是否还有效」的逻辑。整束重跑也直接调用
``claim_review._verification``：不信任落库结论。

**图片只用受控本地图片**：预览只读本地的图片关联记录与素材登记，输出的是受控读取入口
``/api/v1/assets/{asset_id}/content``（同源、会话校验、不含磁盘地址）；缺图时给占位说明，
不拼任何公开图链，也不访问任何外部服务。

**预检标识是确定性推导的**：``preview_id`` / ``preview_digest`` 由目标版本、完整在册集合、
逐款绑定摘要与排除项一起摘要得到，不落库。因此「预检后改价再用旧摘要继续」必然对不上，
被 ``STALE_PREVIEW`` 拒绝；同一上下文重复预检得到同一个标识。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any

from . import assets, claim_review, listing_prices, listing_revisions, product_images

LOGGER = logging.getLogger("listai.local_preview")

CAPABILITY = "local_preview"
PREVIEW_VERSION = "local-preview-v1"
MODE = "replay"
REPLAY_MODEL_ID: str | None = None
REPLAY_DISPLAY_NAME: str | None = None

# 本模块不做任何自动确认或自动批准；预检只读。
HUMAN_ONLY = True
AUTO_CONFIRM = False
AUTO_APPROVE = False

# --- 页面必须显示的两条声明 ---------------------------------------------

LOCAL_SIMULATION_NOTICE = "本地模拟 · 非店铺页面"
IMAGE_PREVIEW_NOTICE = "仅预览，不随 CSV 导出"
NO_IMAGE_ACK_LABEL = "我已确认：本次导出不含任何图片，CSV 不写任何图像列、路径或链接"
FINAL_STATUS_LABEL = "本地校验通过 · 无图草稿"
PRECHECK_STATUS_LABEL = "本地预检通过 · 未生成任何文件"

# --- 本地 CSV 契约（建议快照 v1） ----------------------------------------

EXPORT_CONTRACT_VERSION = "local-csv-draft-v1"
EXPORT_COLUMNS: tuple[str, ...] = (
    "Title",
    "Description",
    "URL handle",
    "Status",
    "Published on online store",
    "SKU",
    "Price",
    "Option1 name",
    "Option1 value",
    "Option2 name",
    "Option2 value",
)
MAX_EXPORTED_OPTIONS = 2

# 版本字段到导出列的映射；卖点合入正文。
EXPORTED_REVISION_FIELDS: dict[str, str] = {
    listing_revisions.FIELD_TITLE: "Title",
    listing_revisions.FIELD_BODY: "Description",
    listing_revisions.FIELD_BULLETS: "Description",
}

# 契约里显式省略、预检必须显示的「不导出字段」。
CONTRACT_OMISSIONS: tuple[tuple[str, str, str], ...] = (
    ("supplier_quote", "供应商报价与采购信息不导出", "CSV_DRAFT"),
    ("inventory", "库存不导出", "CSV_DRAFT"),
    ("private_links", "私有链接不导出", "CSV_DRAFT"),
    ("local_paths", "本地绝对路径不导出", "CSV_DRAFT"),
    ("seo_and_internal_editing", "未列出的 SEO 等内部编辑信息保留在版本中，不导出", "CSV_DRAFT"),
    ("listing_price", "商品级金额不导出；CSV 只写逐 SKU 的 Price", "CSV_DRAFT"),
    ("field_sources", "字段溯源、事实 ID 与引用保留在版本中，不导出", "CSV_DRAFT"),
    (
        "revision_metadata",
        "版本号、事实修订、刊登修订与输入版本不导出",
        "CSV_DRAFT",
    ),
)

# --- 规则 ----------------------------------------------------------------

RULE_LOCAL_ONLY = "LOCAL_ONLY"
RULE_CSV_DRAFT = "CSV_DRAFT"
RULE_PRICE_REQUIRED = claim_review.RULE_PRICE_REQUIRED
RULE_REVIEW_CURRENT = claim_review.RULE_REVIEW_CURRENT

RULES: tuple[dict[str, Any], ...] = (
    {
        "rule": RULE_LOCAL_ONLY,
        "source": "项目边界",
        "source_kind": "project",
        "version": "local-only-v1",
        "declared_level": "blocking",
        "declared_level_label": "阻断",
        "summary": "本地图片仅供审核与预览；用户确认无图后才允许导出，CSV 中不写任何本地路径或图像链接",
        "applies_to": "预览图片与导出请求",
        "remedy": "在预检里显式确认无图后再继续",
    },
    {
        "rule": RULE_CSV_DRAFT,
        "source": "企业策略",
        "source_kind": "enterprise",
        "version": "csv-draft-v1",
        "declared_level": "blocking",
        "declared_level_label": "阻断",
        "summary": "首行显式设置草稿和在线商店不可见；不依赖平台缺省值",
        "applies_to": "导出列与每款首行",
        "remedy": "按固定表头与顺序导出",
    },
    *claim_review.RULES,
)

RULE_BY_NAME: dict[str, dict[str, Any]] = {rule["rule"]: rule for rule in RULES}

# --- 阻断来源 ------------------------------------------------------------

SOURCE_LISTING_MISSING = "LISTING_MISSING"
SOURCE_REVISION_MISSING = "REVISION_MISSING"
SOURCE_TARGET_REVISION_MISSING = "TARGET_REVISION_MISSING"
SOURCE_APPROVAL_MISSING = "APPROVAL_MISSING"
SOURCE_REVIEW_CURRENT = "REVIEW_CURRENT"
SOURCE_TARGET_NOT_CURRENT = "TARGET_NOT_CURRENT"
SOURCE_PRICE_REQUIRED = "PRICE_REQUIRED"
SOURCE_REQUIRED_CHECK_FAILED = "REQUIRED_CHECK_FAILED"
SOURCE_BLOCKING_FINDING = "BLOCKING_FINDING"
SOURCE_EXPORT_APPROVAL_NOT_ALLOWED = "EXPORT_APPROVAL_NOT_ALLOWED"

SOURCE_LABELS: dict[str, str] = {
    SOURCE_LISTING_MISSING: "该商品还没有模拟美国站刊登",
    SOURCE_REVISION_MISSING: "该刊登还没有可预检的修订版本",
    SOURCE_TARGET_REVISION_MISSING: "指定的修订版本不存在",
    SOURCE_APPROVAL_MISSING: "这一版还没有生效的人工批准",
    SOURCE_REVIEW_CURRENT: "既有批准已不对应当前上下文",
    SOURCE_TARGET_NOT_CURRENT: "预检目标不是当前最新修订",
    SOURCE_PRICE_REQUIRED: "有变体缺少人工确认的有效美元售价",
    SOURCE_REQUIRED_CHECK_FAILED: "必检未通过",
    SOURCE_BLOCKING_FINDING: "存在阻断项",
    SOURCE_EXPORT_APPROVAL_NOT_ALLOWED: "批准记录带有导出批准标志",
}

PRICE_REASON_LABELS: dict[str, str] = {
    "PRICE_MISSING": "该变体没有美元售价",
    "PRICE_NOT_CONFIRMED": "该变体的售价尚未人工确认",
    listing_prices.REASON_CURRENCY: "该变体的售价币种不是美元",
    listing_prices.REASON_NOT_DECIMAL: "该变体的售价不是十进制金额",
    listing_prices.REASON_NOT_POSITIVE: "该变体的售价不是正数",
    listing_prices.REASON_TOO_MANY_DECIMALS: "该变体的售价超过两位小数",
}

# --- 错误码 --------------------------------------------------------------

TARGETS_REQUIRED_CODE = "TARGETS_REQUIRED"
TARGET_INVALID_CODE = "TARGET_INVALID"
LISTING_NOT_FOUND_CODE = claim_review.LISTING_NOT_FOUND_CODE
TARGET_LIMIT_EXCEEDED_CODE = "TARGET_LIMIT_EXCEEDED"
PREVIEW_ID_REQUIRED_CODE = "PREVIEW_ID_REQUIRED"
STALE_PREVIEW_CODE = "STALE_PREVIEW"
NO_ELIGIBLE_PRODUCT_CODE = "NO_ELIGIBLE_PRODUCT"
EMPTY_SELECTION_CODE = "EMPTY_SELECTION"
SELECTION_INVALID_CODE = "SELECTION_INVALID"
SELECTION_UNKNOWN_PRODUCT_CODE = "SELECTION_UNKNOWN_PRODUCT"
SELECTION_NOT_ELIGIBLE_CODE = "SELECTION_NOT_ELIGIBLE"
VARIANT_SET_INCOMPLETE_CODE = "VARIANT_SET_INCOMPLETE"
NO_IMAGE_ACK_REQUIRED_CODE = "NO_IMAGE_ACK_REQUIRED"

MAX_TARGETS = 50
MAX_ID_LENGTH = 64
MAX_SELECTION_SKUS = 500
MAX_IMAGE_LIMIT = product_images.MAX_LIMIT

CONTROLLED_CONTENT_PATH = "/api/v1/assets/{asset_id}/content"
IMAGE_PLACEHOLDER_TEXT = "缺图占位：本地没有可预览的受控图片"


# --- 小工具 --------------------------------------------------------------


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def _digest_of(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _sku_ids(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in values:
        candidate = _text(item, MAX_ID_LENGTH)
        if candidate and candidate not in out:
            out.append(candidate)
    return out


def _rule_view(rule: str) -> dict[str, Any]:
    item = RULE_BY_NAME.get(rule)
    if item is None:  # pragma: no cover - 规则表是模块内的封闭集合
        return {
            "rule": rule,
            "source": "",
            "source_kind": "",
            "version": "",
            "declared_level": "",
            "declared_level_label": "",
            "summary": "",
            "applies_to": "",
            "remedy": "",
        }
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


def _guarantees() -> dict[str, Any]:
    """结构性保证：本模块只读，不新增任何置真路径，不写文件，不外呼。"""
    return {
        "auto_confirm": AUTO_CONFIRM,
        "auto_approve": AUTO_APPROVE,
        "human_only": HUMAN_ONLY,
        "machine_may_confirm": False,
        "machine_may_approve": False,
        "read_only": True,
        "writes": 0,
        "may_set_approved": False,
        "may_set_approved_for_export": False,
        "may_set_confirmed": False,
        "may_change_price": False,
        "may_change_sku": False,
        "may_change_copy": False,
        "approved_for_export": False,
        "approval_currency_reused_from_claim_review": True,
        "verification_rerun_not_trusted_from_storage": True,
        "local_only": True,
        "no_external_calls": True,
        "no_public_image_urls": True,
        "no_file_written": True,
        "no_export_generated": True,
        "selection_requires_explicit_subset": True,
        "selection_requires_no_image_ack": True,
        "stale_preview_rejected": True,
    }


@dataclass
class PreviewOutcome:
    """一次预检协调的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _error(code: str, message: str, status_code: int, **extra: Any) -> PreviewOutcome:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra)
    body["guarantees"] = _guarantees()
    return PreviewOutcome(status_code, body, False)


def _notices() -> dict[str, Any]:
    return {
        "local_simulation": LOCAL_SIMULATION_NOTICE,
        "images": IMAGE_PREVIEW_NOTICE,
        "no_image_ack_label": NO_IMAGE_ACK_LABEL,
        "precheck_status_label": PRECHECK_STATUS_LABEL,
        "final_status_label": FINAL_STATUS_LABEL,
        "final_status_note": "最终状态只在真正导出并回读成功后使用；本模块不产生该状态。",
    }


def _export_contract() -> dict[str, Any]:
    return {
        "version": EXPORT_CONTRACT_VERSION,
        "columns": list(EXPORT_COLUMNS),
        "max_option_groups": MAX_EXPORTED_OPTIONS,
        "status_value": "draft",
        "published_on_online_store": False,
        "image_columns": [],
        "contains_local_paths": False,
        "contains_image_links": False,
        "written": False,
        "preview_only": True,
    }


# --- 目标规范化 ----------------------------------------------------------


def _normalize_targets(raw: Any) -> tuple[list[dict[str, Any]] | None, PreviewOutcome | None]:
    if not isinstance(raw, (list, tuple)) or not raw:
        return None, _error(TARGETS_REQUIRED_CODE, "至少要选择一款商品做预检", 422)
    if len(raw) > MAX_TARGETS:
        return None, _error(
            TARGET_LIMIT_EXCEEDED_CODE,
            "一次预检的商品数超出上限",
            422,
            max_targets=MAX_TARGETS,
            given=len(raw),
        )
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            return None, _error(TARGET_INVALID_CODE, "预检目标格式不正确", 422)
        product_id = _text(item.get("product_id"), MAX_ID_LENGTH)
        if not product_id:
            return None, _error(TARGET_INVALID_CODE, "预检目标必须给出商品标识", 422)
        if product_id in seen:
            return None, _error(
                TARGET_INVALID_CODE,
                "同一商品不能在一个预检里出现两次",
                422,
                product_id=product_id,
            )
        seen.add(product_id)
        raw_version = item.get("revision_version")
        revision_version: int | None = None
        if raw_version is not None:
            try:
                revision_version = int(raw_version)
            except (TypeError, ValueError):
                return None, _error(
                    TARGET_INVALID_CODE, "修订版本号必须是整数", 422, product_id=product_id
                )
        targets.append(
            {
                "product_id": product_id,
                "listing_id": _text(item.get("listing_id"), MAX_ID_LENGTH) or None,
                "revision_id": _text(item.get("revision_id"), MAX_ID_LENGTH) or None,
                "revision_version": revision_version,
            }
        )
    return targets, None


# --- 图片：只读受控本地关联 ----------------------------------------------


def _image_views(scope_id: str, product_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """读取受控本地图片关联；素材不可读时给占位说明，不拼任何公开图链。"""
    try:
        records, _cursor = product_images.list_images(
            scope_id, product_id, None, None, None, None, MAX_IMAGE_LIMIT
        )
    except Exception:
        # 图片关联存储不可用（含引擎创建失败）：降级成占位说明，绝不虚构图片。
        LOGGER.warning("local preview: image link storage unavailable")
        return [], [
            {
                "target_type": product_images.TARGET_PRODUCT,
                "sku_id": None,
                "reason": "IMAGE_STORE_UNAVAILABLE",
                "placeholder": IMAGE_PLACEHOLDER_TEXT,
            }
        ]

    images: list[dict[str, Any]] = []
    for record in records:
        asset_id = _text(getattr(record, "asset_id", ""), MAX_ID_LENGTH)
        try:
            asset = assets.get_asset(scope_id, asset_id) if asset_id else None
        except Exception:
            # 素材登记不可用：按缺图处理，给占位说明。
            LOGGER.warning("local preview: asset storage unavailable")
            asset = None
        if asset is None or asset.mime_type not in (assets.PNG_MIME, assets.JPEG_MIME):
            images.append(
                {
                    "image_id": _text(getattr(record, "image_id", ""), MAX_ID_LENGTH),
                    "asset_id": asset_id,
                    "target_type": _text(getattr(record, "target_type", ""), 32),
                    "sku_id": getattr(record, "sku_id", None),
                    "purpose": _text(getattr(record, "purpose", ""), 32),
                    "available": False,
                    "placeholder": IMAGE_PLACEHOLDER_TEXT,
                    "reason": "ASSET_NOT_READABLE",
                    "notice": IMAGE_PREVIEW_NOTICE,
                    "exported": False,
                }
            )
            continue
        images.append(
            {
                "image_id": _text(getattr(record, "image_id", ""), MAX_ID_LENGTH),
                "asset_id": asset_id,
                "target_type": _text(getattr(record, "target_type", ""), 32),
                "sku_id": getattr(record, "sku_id", None),
                "purpose": _text(getattr(record, "purpose", ""), 32),
                "mime_type": asset.mime_type,
                "original_filename": asset.original_filename,
                "digest": asset.digest,
                "width": int(getattr(record, "width", 0) or 0),
                "height": int(getattr(record, "height", 0) or 0),
                "available": True,
                "content_path": CONTROLLED_CONTENT_PATH.format(asset_id=asset_id),
                "content_scope": "controlled_local",
                "notice": IMAGE_PREVIEW_NOTICE,
                "exported": False,
            }
        )
    return images, []


def _image_placeholders(
    variants: list[dict[str, Any]], images: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """缺图占位：没有任何可用图片时逐个变体说明，不虚构占位图。"""
    available = [item for item in images if item.get("available")]
    product_level = [
        item for item in available if item.get("target_type") == product_images.TARGET_PRODUCT
    ]
    placeholders: list[dict[str, Any]] = []
    if not product_level:
        placeholders.append(
            {
                "target_type": product_images.TARGET_PRODUCT,
                "sku_id": None,
                "reason": "NO_PRODUCT_IMAGE",
                "placeholder": IMAGE_PLACEHOLDER_TEXT,
            }
        )
    sku_level = {
        _text(item.get("sku_id"), MAX_ID_LENGTH)
        for item in available
        if item.get("target_type") == product_images.TARGET_SKU
    }
    for variant in variants:
        sku_id = _text(variant.get("sku_id"), MAX_ID_LENGTH)
        if sku_id in sku_level:
            continue
        placeholders.append(
            {
                "target_type": product_images.TARGET_SKU,
                "sku_id": sku_id,
                "reason": "NO_SKU_IMAGE",
                "placeholder": IMAGE_PLACEHOLDER_TEXT,
            }
        )
    return placeholders


# --- 不导出字段 ----------------------------------------------------------


def _non_exported_fields(
    revision: dict[str, Any] | None, variants: list[dict[str, Any]], images: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """预检必须显示的未导出字段：契约省略项 + 没有导出列的版本字段 + 实际存在的图片。"""
    items: list[dict[str, Any]] = []
    for field, reason, rule in CONTRACT_OMISSIONS:
        items.append(
            {
                "field": field,
                "reason": reason,
                "rule": rule,
                "exported": False,
                "source": "contract",
            }
        )
    if images:
        items.append(
            {
                "field": "images",
                "reason": "本地图片仅供审核与预览；CSV 不写任何图像列、本地路径或链接",
                "rule": RULE_LOCAL_ONLY,
                "exported": False,
                "source": "listing",
                "count": len(images),
            }
        )
    extra_option_names: list[str] = []
    for variant in variants:
        for option in list(variant.get("options") or [])[MAX_EXPORTED_OPTIONS:]:
            name = _text(option.get("name"), 64)
            if name and name not in extra_option_names:
                extra_option_names.append(name)
    if extra_option_names:
        items.append(
            {
                "field": "option_groups_beyond_two",
                "reason": "本地 CSV 契约只保留两组选项；多出的选项维度不导出",
                "rule": RULE_CSV_DRAFT,
                "exported": False,
                "source": "listing",
                "option_names": extra_option_names,
            }
        )
    for block in list((revision or {}).get("fields") or []):
        if not isinstance(block, dict):
            continue
        name = _text(block.get("field"), 64)
        if not name or name in EXPORTED_REVISION_FIELDS:
            continue
        items.append(
            {
                "field": name,
                "reason": "版本中的该字段没有对应的导出列，保留在版本里不导出",
                "rule": RULE_CSV_DRAFT,
                "exported": False,
                "source": "revision",
            }
        )
    return items


# --- 阻断条目 ------------------------------------------------------------


def _blocking(
    *,
    source: str,
    rule: str,
    reason: str,
    sku_ids: list[str] | None = None,
    items: list[dict[str, Any]] | None = None,
    finding_id: str | None = None,
    check: str | None = None,
) -> dict[str, Any]:
    view = _rule_view(rule)
    return {
        "source": source,
        "source_label": SOURCE_LABELS.get(source, source),
        "rule": rule,
        "rule_source": view["source"],
        "rule_version": view["version"],
        "level": "blocking",
        "reason": reason,
        "sku_ids": list(sku_ids or []),
        "items": list(items or []),
        "finding_id": finding_id,
        "check": check,
    }


def _price_blocking(problems: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """逐个变体列出售价阻断：任何一个有问题的变体都不能被省略。"""
    entries: list[dict[str, Any]] = []
    for problem in problems:
        sku_id = _text(problem.get("sku_id"), MAX_ID_LENGTH)
        code = _text(problem.get("reason"), 64)
        entries.append(
            _blocking(
                source=SOURCE_PRICE_REQUIRED,
                rule=RULE_PRICE_REQUIRED,
                reason=PRICE_REASON_LABELS.get(code, f"该变体的售价不可用（{code}）"),
                sku_ids=[sku_id] if sku_id else [],
                items=[{"sku_id": sku_id, "reason": code}],
                check=claim_review.CHECK_PRICE,
            )
        )
    return entries


# --- 逐款预检 ------------------------------------------------------------


def _variant_views(
    context: dict[str, Any], covered_sku_ids: set[str], coverage: dict[str, Any]
) -> list[dict[str, Any]]:
    summary = context["price_state"]["summary"]
    problems_by_sku: dict[str, list[dict[str, Any]]] = {}
    for problem in context["price_state"]["problems"]:
        problems_by_sku.setdefault(_text(problem.get("sku_id"), MAX_ID_LENGTH), []).append(
            {
                "reason": _text(problem.get("reason"), 64),
                "reason_label": PRICE_REASON_LABELS.get(
                    _text(problem.get("reason"), 64), "该变体的售价不可用"
                ),
            }
        )
    missing_required: set[str] = set()
    for item in list(coverage.get("missing") or []):
        missing_required.update(_sku_ids(item.get("missing_sku_ids")))

    entries: list[dict[str, Any]] = []
    for entry in list(summary.get("variants") or []):
        sku_id = _text(entry.get("sku_id"), MAX_ID_LENGTH)
        options = [dict(option) for option in (entry.get("options") or [])]
        entries.append(
            {
                "sku_id": sku_id,
                "options": options,
                "option_names": [_text(option.get("name"), 64) for option in options],
                "price": entry.get("price"),
                "currency": entry.get("currency"),
                "price_confirmed": bool(entry.get("price_confirmed")),
                "confirmed_by": entry.get("confirmed_by"),
                "confirmed_at": entry.get("confirmed_at"),
                "confirmed_revision": entry.get("confirmed_revision"),
                "problems": problems_by_sku.get(sku_id, []),
                "blocking": bool(problems_by_sku.get(sku_id)),
                "covered_by_copy": sku_id in covered_sku_ids,
                "required_facts_covered": sku_id not in missing_required,
                "exported": True,
            }
        )
    return entries


def _covered_sku_ids(revision: dict[str, Any] | None) -> set[str]:
    covered: set[str] = set()
    for block in list((revision or {}).get("fields") or []):
        if not isinstance(block, dict):
            continue
        for statement in listing_revisions._statements(block):
            covered.update(_sku_ids(statement.get("applies_to_sku_ids")))
    return covered


def _product_preview(
    *,
    scope_id: str,
    target: dict[str, Any],
    active_claim: Any,
    active_revisions: Any,
    active_review: Any,
    active_listings: Any,
) -> tuple[dict[str, Any] | None, PreviewOutcome | None]:
    product_id = target["product_id"]
    _record, view, failure = claim_review._listing_or_error(
        active_listings, scope_id, product_id, target["listing_id"]
    )
    if failure is not None or view is None:
        return None, _error(
            LISTING_NOT_FOUND_CODE,
            "该商品还没有模拟美国站刊登，或指定的刊登不属于该商品",
            404,
            product_id=product_id,
            listing_id=target["listing_id"],
        )

    listing_id = str(view["listing_id"])
    rows = claim_review._revisions_of(active_revisions, scope_id, product_id, listing_id)
    current = claim_review._latest_revision(rows)
    target_revision = claim_review._locate_revision(
        rows, target["revision_id"], target["revision_version"]
    )
    context = claim_review._context(active_listings, active_review, scope_id, product_id, view)
    facts = active_review.list_facts(scope_id, product_id)
    records = active_claim.list_records(scope_id, product_id, listing_id)

    blocking: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    approval: dict[str, Any] | None = None
    currency: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    state = claim_review.STATE_PENDING_REVIEW

    if current is None:
        blocking.append(
            _blocking(
                source=SOURCE_REVISION_MISSING,
                rule=RULE_REVIEW_CURRENT,
                reason="该刊登还没有任何修订版本，无法预检。",
            )
        )
    elif target_revision is None:
        blocking.append(
            _blocking(
                source=SOURCE_TARGET_REVISION_MISSING,
                rule=RULE_REVIEW_CURRENT,
                reason="指定的修订版本不存在：预检目标版本无法解析。",
                items=[
                    {
                        "requested_revision_id": target["revision_id"],
                        "requested_revision_version": target["revision_version"],
                        "available_versions": sorted(int(row["version"]) for row in rows),
                    }
                ],
            )
        )
    else:
        state, detail = claim_review._state_of(records, target_revision, current, context)
        approval = None if detail is None or detail["record"] is None else claim_review._record_view(
            detail["record"]
        )
        currency = None if detail is None else detail["currency"]
        verification = claim_review._verification(
            scope_id=scope_id,
            product_id=product_id,
            revision=target_revision,
            current_version=int(current["version"]),
            context=context,
            facts=facts,
        )

        if approval is None or not bool(approval["approved"]):
            blocking.append(
                _blocking(
                    source=SOURCE_APPROVAL_MISSING,
                    rule=RULE_REVIEW_CURRENT,
                    reason="这一版还没有生效的人工批准：预检不代替审批。",
                    items=[
                        {
                            "revision_id": str(target_revision["revision_id"]),
                            "revision_version": int(target_revision["version"]),
                        }
                    ],
                )
            )
        elif currency is not None and not bool(currency["current"]):
            blocking.append(
                _blocking(
                    source=SOURCE_REVIEW_CURRENT,
                    rule=RULE_REVIEW_CURRENT,
                    reason="既有批准绑定的上下文已变化：必须重新核验并重新批准。",
                    items=list(currency["drift"]),
                )
            )
        if approval is not None and bool(approval["approved_for_export"]):
            blocking.append(
                _blocking(
                    source=SOURCE_EXPORT_APPROVAL_NOT_ALLOWED,
                    rule=RULE_LOCAL_ONLY,
                    reason="批准记录带有导出批准标志：本项目不允许由审批直接放行导出。",
                )
            )

        # 整束重跑 #30 的核验：不信任落库结论。
        for finding in list(verification["blocking"]):
            blocking.append(
                _blocking(
                    source=SOURCE_BLOCKING_FINDING,
                    rule=str(finding.get("rule") or claim_review.RULE_CLAIM_SUPPORT),
                    reason=str(finding.get("reason") or "存在阻断项"),
                    sku_ids=_sku_ids(finding.get("applies_to_sku_ids")),
                    items=[finding],
                    finding_id=str(finding.get("finding_id") or ""),
                )
            )
        for check in list(verification["checks"]):
            if bool(check["passed"]):
                continue
            blocking.append(
                _blocking(
                    source=SOURCE_REQUIRED_CHECK_FAILED,
                    rule=str(check["rule"]),
                    reason=str(check["detail"]),
                    items=list(check.get("items") or []),
                    check=str(check["check"]),
                )
            )
        for item in list(verification["warnings"]):
            warnings.append(
                {
                    "finding_id": str(item.get("finding_id") or ""),
                    "rule": str(item.get("rule") or ""),
                    "reason": str(item.get("reason") or ""),
                    "reason_recorded": bool(
                        (approval or {}).get("warning_reasons", {}).get(
                            str(item.get("finding_id") or "")
                        )
                    ),
                }
            )

    # 逐个变体的售价阻断：任何一个有问题的变体都必须出现在列表里。
    price_problems = list(context["price_state"]["problems"])
    blocking.extend(_price_blocking(price_problems))

    if target_revision is not None and current is not None:
        if int(target_revision["version"]) != int(current["version"]):
            blocking.append(
                _blocking(
                    source=SOURCE_TARGET_NOT_CURRENT,
                    rule=RULE_REVIEW_CURRENT,
                    reason="预检目标不是当前最新修订：批准须对应当前刊登。",
                    items=[
                        {
                            "target_version": int(target_revision["version"]),
                            "current_version": int(current["version"]),
                        }
                    ],
                )
            )

    variants = _variant_views(
        context,
        _covered_sku_ids(target_revision),
        (verification or {}).get("coverage") or {},
    )
    images, image_store_placeholders = _image_views(scope_id, product_id)
    placeholders = image_store_placeholders or _image_placeholders(variants, images)

    sources = sorted({str(item["source"]) for item in blocking})
    rules = sorted({str(item["rule"]) for item in blocking})
    blocked_sku_ids = sorted(
        {sku_id for item in blocking for sku_id in item.get("sku_ids") or []}
    )
    eligible = not blocking

    binding = {
        "product_id": product_id,
        "listing_id": listing_id,
        "target_revision_id": None if target_revision is None else str(target_revision["revision_id"]),
        "target_revision_version": None
        if target_revision is None
        else int(target_revision["version"]),
        "current_revision_id": None if current is None else str(current["revision_id"]),
        "current_revision_version": None if current is None else int(current["version"]),
        "fact_revision": int(context["fact_revision"]),
        "listing_revision": int(context["listing_revision"]),
        "rule_set_version": str(context["rule_set_version"]),
        "rule_set_digest": str(context["rule_set_digest"]),
        "variant_set_digest": str(context["variant_set_digest"]),
        "price_digest": str(context["price_digest"]),
        "content_digest": None
        if target_revision is None
        else str(target_revision["content_digest"]),
        "approval_context_digest": None
        if approval is None
        else str(approval.get("context_digest") or ""),
        "variant_sku_ids": list(context["variant_sku_ids"]),
        "eligible": eligible,
        "blocking_sources": sources,
    }

    body = {
        "product_id": product_id,
        "listing_id": listing_id,
        "handle": str(view["handle"]),
        "market": str(view["market"]),
        "channel": str(view["channel"]),
        "listing_status": str(view["status"]),
        "eligible": eligible,
        "state": state,
        "state_label": claim_review.STATE_LABELS.get(state, state),
        "target": {
            "revision_id": None if target_revision is None else str(target_revision["revision_id"]),
            "revision_version": None
            if target_revision is None
            else int(target_revision["version"]),
        },
        "current": {
            "revision_id": None if current is None else str(current["revision_id"]),
            "revision_version": None if current is None else int(current["version"]),
        },
        "approval": approval,
        "approval_currency": currency,
        "context": {
            "fact_revision": int(context["fact_revision"]),
            "listing_revision": int(context["listing_revision"]),
            "rule_set_version": str(context["rule_set_version"]),
            "rule_set_digest": str(context["rule_set_digest"]),
            "variant_set_digest": str(context["variant_set_digest"]),
            "price_digest": str(context["price_digest"]),
        },
        "content": None
        if target_revision is None
        else listing_revisions._content(list(target_revision.get("fields") or [])),
        "blocking": blocking,
        "blocking_count": len(blocking),
        "blocking_sources": sources,
        "blocking_rules": rules,
        "blocked_sku_ids": blocked_sku_ids,
        "warnings": warnings,
        "warning_count": len(warnings),
        "variants": variants,
        "variant_count": len(variants),
        "variant_sku_ids": list(context["variant_sku_ids"]),
        "price_summary": {
            "rule": listing_prices.PRICE_REQUIRED_RULE,
            "currency": listing_prices.PRICE_CURRENCY,
            "total_variants": int(context["price_state"]["summary"]["total_variants"]),
            "confirmed_count": int(context["price_state"]["summary"]["confirmed_count"]),
            "missing_sku_ids": list(context["price_state"]["summary"]["missing_sku_ids"]),
            "price_complete": bool(context["price_state"]["summary"]["price_complete"]),
        },
        "checks": list((verification or {}).get("checks") or []),
        "required_checks_passed": bool((verification or {}).get("required_checks_passed", False)),
        "failed_checks": list((verification or {}).get("failed_checks") or []),
        "images": images,
        "image_count": len(images),
        "image_placeholders": placeholders,
        "image_notice": IMAGE_PREVIEW_NOTICE,
        "non_exported_fields": _non_exported_fields(target_revision, variants, images),
        "exported_columns": list(EXPORT_COLUMNS),
        "binding": binding,
        "read_only": True,
    }
    return body, None


# --- 预检 ----------------------------------------------------------------


def _preview_binding(
    scope_id: str, targets: list[dict[str, Any]], products: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "preview_version": PREVIEW_VERSION,
        "export_contract_version": EXPORT_CONTRACT_VERSION,
        "scope_id": scope_id,
        "targets": [
            {
                "product_id": item["product_id"],
                "listing_id": item["listing_id"],
                "revision_id": item["revision_id"],
                "revision_version": item["revision_version"],
            }
            for item in targets
        ],
        "full_set": {
            str(item["product_id"]): list(item["variant_sku_ids"]) for item in products
        },
        "bindings": [item["binding"] for item in products],
        "exclusions": [
            {
                "product_id": item["product_id"],
                "listing_id": item["listing_id"],
                "sources": list(item["blocking_sources"]),
                "sku_ids": list(item["blocked_sku_ids"]),
            }
            for item in products
            if not item["eligible"]
        ],
    }


def _build_preview(
    *,
    scope_id: str,
    targets: list[dict[str, Any]],
    active_claim: Any,
    active_revisions: Any,
    active_review: Any,
    active_listings: Any,
) -> tuple[dict[str, Any] | None, PreviewOutcome | None]:
    products: list[dict[str, Any]] = []
    for target in targets:
        body, failure = _product_preview(
            scope_id=scope_id,
            target=target,
            active_claim=active_claim,
            active_revisions=active_revisions,
            active_review=active_review,
            active_listings=active_listings,
        )
        if failure is not None:
            return None, failure
        assert body is not None  # noqa: S101 - 上面已排除失败分支
        products.append(body)

    binding = _preview_binding(scope_id, targets, products)
    digest = _digest_of(binding)
    eligible = [item for item in products if item["eligible"]]
    excluded = [item for item in products if not item["eligible"]]
    image_total = sum(int(item["image_count"]) for item in products)

    return (
        {
            "preview_version": PREVIEW_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "model": REPLAY_MODEL_ID,
            "display_name": REPLAY_DISPLAY_NAME,
            "scope_id": scope_id,
            "notices": _notices(),
            "export_contract": _export_contract(),
            "rules": [_rule_view(rule["rule"]) for rule in RULES],
            "preview_id": f"prv-{digest[:32]}",
            "preview_digest": digest,
            "binding": binding,
            "targets": targets,
            "products": products,
            "counts": {
                "products": len(products),
                "skus": sum(int(item["variant_count"]) for item in products),
                "eligible_products": len(eligible),
                "excluded_products": len(excluded),
                "eligible_skus": sum(int(item["variant_count"]) for item in eligible),
                "excluded_skus": sum(int(item["variant_count"]) for item in excluded),
                "blocking": sum(int(item["blocking_count"]) for item in products),
                "images": image_total,
            },
            "eligible_product_ids": [str(item["product_id"]) for item in eligible],
            "excluded": [
                {
                    "product_id": item["product_id"],
                    "listing_id": item["listing_id"],
                    "target_revision_id": item["target"]["revision_id"],
                    "target_revision_version": item["target"]["revision_version"],
                    "sources": list(item["blocking_sources"]),
                    "rules": list(item["blocking_rules"]),
                    "sku_ids": list(item["blocked_sku_ids"]),
                    "variant_sku_ids": list(item["variant_sku_ids"]),
                    "reasons": [
                        {
                            "source": entry["source"],
                            "source_label": entry["source_label"],
                            "rule": entry["rule"],
                            "reason": entry["reason"],
                            "sku_ids": list(entry["sku_ids"]),
                        }
                        for entry in item["blocking"]
                    ],
                }
                for item in excluded
            ],
            "full_set": {
                str(item["product_id"]): list(item["variant_sku_ids"]) for item in products
            },
            "no_image_confirmation": {
                "required": True,
                "field": "ack_no_images",
                "label": NO_IMAGE_ACK_LABEL,
                "notice": IMAGE_PREVIEW_NOTICE,
                "image_count": image_total,
                "csv_contains_images": False,
                "exported_image_columns": [],
                "acknowledged": False,
            },
            "selection_required": True,
            "can_continue": bool(eligible),
            "writes": 0,
            "read_only": True,
            "guarantees": _guarantees(),
        },
        None,
    )


def read_preview(
    *,
    scope_id: str,
    targets: Any,
    store: Any | None = None,
    revision_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> PreviewOutcome:
    """多款整款预检：逐款重查批准与全部在册变体，只读，不推进任何状态。"""
    active_claim = claim_review._resolve_store(store)
    active_revisions = claim_review._resolve_revision_store(revision_store)
    active_review = claim_review._resolve_review_store(review_store)
    active_listings = claim_review._resolve_listing_source(listing_source)

    normalized, failure = _normalize_targets(targets)
    if failure is not None or normalized is None:
        return failure if failure is not None else _error(TARGETS_REQUIRED_CODE, "目标无效", 422)

    body, failure = _build_preview(
        scope_id=scope_id,
        targets=normalized,
        active_claim=active_claim,
        active_revisions=active_revisions,
        active_review=active_review,
        active_listings=active_listings,
    )
    if failure is not None or body is None:
        return failure if failure is not None else _error(TARGETS_REQUIRED_CODE, "预检失败", 422)
    return PreviewOutcome(200, body, True)


# --- 显式选择合格子集 ----------------------------------------------------


def _normalize_selection(
    raw: Any,
) -> tuple[list[dict[str, Any]] | None, PreviewOutcome | None]:
    if raw is None:
        return None, _error(EMPTY_SELECTION_CODE, "必须显式选择要继续的合格商品", 422)
    if not isinstance(raw, (list, tuple)):
        return None, _error(SELECTION_INVALID_CODE, "选择集合格式不正确", 422)
    if not raw:
        return None, _error(EMPTY_SELECTION_CODE, "必须显式选择要继续的合格商品", 422)
    selection: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    for item in raw:
        if not isinstance(item, dict):
            return None, _error(SELECTION_INVALID_CODE, "选择集合格式不正确", 422)
        product_id = _text(item.get("product_id"), MAX_ID_LENGTH)
        if not product_id:
            return None, _error(SELECTION_INVALID_CODE, "选择集合必须给出商品标识", 422)
        if product_id in seen:
            return None, _error(
                SELECTION_INVALID_CODE,
                "同一商品不能在选择集合里出现两次",
                422,
                product_id=product_id,
            )
        seen.add(product_id)
        sku_ids = _sku_ids(item.get("sku_ids"))
        total += len(sku_ids)
        if total > MAX_SELECTION_SKUS:
            return None, _error(
                SELECTION_INVALID_CODE, "选择集合的 SKU 数超出上限", 422, max_skus=MAX_SELECTION_SKUS
            )
        selection.append({"product_id": product_id, "sku_ids": sku_ids})
    return selection, None


def verify_selection(
    *,
    scope_id: str,
    targets: Any,
    preview_id: str,
    preview_digest: str,
    selection: Any,
    ack_no_images: Any,
    store: Any | None = None,
    revision_store: Any | None = None,
    review_store: Any | None = None,
    listing_source: Any | None = None,
) -> PreviewOutcome:
    """校验显式选择与无图确认；只读，不写任何文件，也不产生导出记录。

    未选、无合格项、选了被排除的款、漏掉在册变体、未确认无图或预检已过期，一律拒绝。
    """
    requested_id = _text(preview_id, MAX_ID_LENGTH)
    requested_digest = _text(preview_digest, 128)
    if not requested_id or not requested_digest:
        return _error(PREVIEW_ID_REQUIRED_CODE, "必须带上预检标识与摘要", 422)

    outcome = read_preview(
        scope_id=scope_id,
        targets=targets,
        store=store,
        revision_store=revision_store,
        review_store=review_store,
        listing_source=listing_source,
    )
    if not outcome.succeeded:
        return outcome
    preview = outcome.body

    if requested_id != preview["preview_id"] or requested_digest != preview["preview_digest"]:
        return _error(
            STALE_PREVIEW_CODE,
            "预检已过期：目标版本、在册集合或排除项已变化，必须重新预检。",
            409,
            requested_preview_id=requested_id,
            requested_preview_digest=requested_digest,
            current_preview_id=preview["preview_id"],
            current_preview_digest=preview["preview_digest"],
            current_preview=preview,
        )

    if not preview["eligible_product_ids"]:
        return _error(
            NO_ELIGIBLE_PRODUCT_CODE,
            "没有任何合格商品：不能继续，也不会创建空文件。",
            409,
            preview_id=preview["preview_id"],
            preview_digest=preview["preview_digest"],
            excluded=preview["excluded"],
            current_preview=preview,
        )

    normalized, failure = _normalize_selection(selection)
    if failure is not None or normalized is None:
        return failure if failure is not None else _error(EMPTY_SELECTION_CODE, "未选择", 422)

    full_set: dict[str, list[str]] = {
        str(key): list(value) for key, value in preview["full_set"].items()
    }
    eligible_ids = set(preview["eligible_product_ids"])
    unknown = [
        item["product_id"] for item in normalized if item["product_id"] not in full_set
    ]
    if unknown:
        return _error(
            SELECTION_UNKNOWN_PRODUCT_CODE,
            "选择集合里有不在本次预检范围内的商品。",
            422,
            unknown_product_ids=sorted(unknown),
            preview_id=preview["preview_id"],
        )

    not_eligible = [
        item["product_id"] for item in normalized if item["product_id"] not in eligible_ids
    ]
    if not_eligible:
        return _error(
            SELECTION_NOT_ELIGIBLE_CODE,
            "选择集合里有被排除的商品：只能显式选择合格子集。",
            409,
            not_eligible_product_ids=sorted(not_eligible),
            eligible_product_ids=sorted(eligible_ids),
            excluded=preview["excluded"],
            preview_id=preview["preview_id"],
            preview_digest=preview["preview_digest"],
            current_preview=preview,
        )

    for item in normalized:
        declared = list(item["sku_ids"])
        registered = list(full_set.get(item["product_id"]) or [])
        if sorted(declared) != sorted(registered):
            missing = sorted(set(registered) - set(declared))
            unexpected = sorted(set(declared) - set(registered))
            return _error(
                VARIANT_SET_INCOMPLETE_CODE,
                "选择集合必须覆盖该商品的全部在册变体：不能漏掉任何一个 SKU。",
                409,
                product_id=item["product_id"],
                missing_sku_ids=missing,
                unexpected_sku_ids=unexpected,
                registered_sku_ids=registered,
                preview_id=preview["preview_id"],
            )

    if ack_no_images is not True:
        return _error(
            NO_IMAGE_ACK_REQUIRED_CODE,
            "必须先确认本次导出不带任何图片，才能继续。",
            422,
            ack_no_images=False,
            no_image_confirmation=preview["no_image_confirmation"],
            preview_id=preview["preview_id"],
        )

    selected_products = sorted(item["product_id"] for item in normalized)
    selected_skus = {
        item["product_id"]: sorted(item["sku_ids"]) for item in normalized
    }
    selection_digest = _digest_of(
        {
            "preview_id": preview["preview_id"],
            "preview_digest": preview["preview_digest"],
            "product_ids": selected_products,
            "sku_ids": selected_skus,
            "ack_no_images": True,
        }
    )
    return PreviewOutcome(
        200,
        {
            "preview_version": PREVIEW_VERSION,
            "capability": CAPABILITY,
            "mode": MODE,
            "scope_id": scope_id,
            "notices": _notices(),
            "preview_id": preview["preview_id"],
            "preview_digest": preview["preview_digest"],
            "selection": {
                "product_ids": selected_products,
                "sku_ids": selected_skus,
                "product_count": len(selected_products),
                "sku_count": sum(len(value) for value in selected_skus.values()),
                "selection_digest": selection_digest,
                "explicit": True,
            },
            "no_image_confirmation": {
                **preview["no_image_confirmation"],
                "acknowledged": True,
            },
            "status": "PRECHECK_PASSED",
            "status_label": PRECHECK_STATUS_LABEL,
            "final_status_label": FINAL_STATUS_LABEL,
            "ready_for_export": True,
            "export_written": False,
            "file_created": False,
            "export_id": None,
            "message": "本地预检通过：只完成本地校验，未生成任何文件。真正的导出由后续任务执行。",
            "writes": 0,
            "read_only": True,
            "guarantees": _guarantees(),
        },
        True,
    )
