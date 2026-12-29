"""详情图片与规格参数表的视觉候选（任务 17）：只走内置回放，不联网、不上传图片。

本模块只做四件事：
- 按样本、模板版本与输出契约版本匹配内置夹具，未命中一律 REPLAY_MISS；
- 校验夹具输出的结构与 Schema，不合格整体丢弃（OUTPUT_INVALID），不返回残缺结果；
- 把候选定位到该商品当前在册 SKU：图片里出现的组合若不在册，一律拒绝，
  绝不因此新增任何规格，也不返回指向未登记规格的 sku_id；
- 补齐置信不足标记、原图标识与证据（区域与摘录）：没有可信坐标时 region 为 null，不伪造框选。

模块不读取也不写入任何存储，不创建或修改任何商品、SKU、图片或任务，
不生成、返回或依赖任何公共图片地址。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

CAPABILITY = "image_understanding"
REPLAY_MODE = "replay"
VISION_ROLE = "vision"
# 回放夹具绑定 Doubao-Seed-2.2-Turbo 的视觉角色；mode 恒为 replay，不发起任何真实调用。
REPLAY_MODEL_ID = "replay-fixture:doubao-seed-2-2-turbo-261215"
MODEL_DISPLAY_NAME = "Doubao-Seed-2.2-Turbo"

CLEAR_SAMPLE_ID = "devflow-vision-clear"
BLURRY_SAMPLE_ID = "devflow-vision-blurry"
NOCOORD_SAMPLE_ID = "devflow-vision-nocoord"
INVALID_SAMPLE_ID = "devflow-vision-invalid"
FIXTURE_SAMPLE_IDS: tuple[str, ...] = (
    CLEAR_SAMPLE_ID,
    BLURRY_SAMPLE_ID,
    NOCOORD_SAMPLE_ID,
    INVALID_SAMPLE_ID,
)

FIXTURE_TEMPLATE_VERSION = "vision-candidates-v1"
FIXTURE_OUTPUT_CONTRACT_VERSION = "vision-candidate-v1"

ATTRIBUTE_CAPACITY = "capacity"
ATTRIBUTE_WEIGHT = "weight"
ALLOWED_ATTRIBUTES: tuple[str, ...] = (ATTRIBUTE_CAPACITY, ATTRIBUTE_WEIGHT)
CAPACITY_UNIT = "L"
WEIGHT_UNIT = "g"

SIZE_OPTION = "Size"
COLOR_OPTION = "Color"

# 置信不足阈值：低于该值时 low_confidence 必须为 true。
CONFIDENCE_THRESHOLD = 0.6

AI_SOURCE = "ai"
STATUS_SUCCEEDED = "succeeded"

REPLAY_MISS_CODE = "REPLAY_MISS"
REPLAY_MISS_OPTIONS: tuple[str, ...] = ("reselect_sample", "stop")
OUTPUT_INVALID_CODE = "OUTPUT_INVALID"

UNKNOWN_ATTRIBUTE_CODE = "CANDIDATE_UNKNOWN_ATTRIBUTE"
SKU_NOT_REGISTERED_CODE = "SKU_NOT_REGISTERED"

REGION_KEYS: tuple[str, ...] = ("x", "y", "width", "height")

_RAW_ITEM_KEYS = frozenset(
    {"attribute", "value", "unit", "size", "color", "confidence", "region", "text"}
)

# 清晰表：两个尺码的容量与重量分别可读，且带可信区域坐标。
_CLEAR_REGION_SMALL = {"x": 96, "y": 180, "width": 320, "height": 48}
_CLEAR_REGION_LARGE = {"x": 96, "y": 252, "width": 320, "height": 48}

_CLEAR_RAW_ITEMS: tuple[dict[str, Any], ...] = (
    {
        "attribute": "capacity",
        "value": "20",
        "unit": "L",
        "size": "Small",
        "color": None,
        "confidence": 0.86,
        "region": dict(_CLEAR_REGION_SMALL),
        "text": "Size Small｜容量 20 L",
    },
    {
        "attribute": "weight",
        "value": "520",
        "unit": "g",
        "size": "Small",
        "color": None,
        "confidence": 0.82,
        "region": dict(_CLEAR_REGION_SMALL),
        "text": "Size Small｜重量 520 g",
    },
    {
        "attribute": "capacity",
        "value": "30",
        "unit": "L",
        "size": "Large",
        "color": None,
        "confidence": 0.84,
        "region": dict(_CLEAR_REGION_LARGE),
        "text": "Size Large｜容量 30 L",
    },
    {
        "attribute": "weight",
        "value": "680",
        "unit": "g",
        "size": "Large",
        "color": None,
        "confidence": 0.79,
        "region": dict(_CLEAR_REGION_LARGE),
        "text": "Size Large｜重量 680 g",
    },
    # 图片里出现、但该商品并未登记的组合：必须拒绝，不得因此新增规格。
    {
        "attribute": "capacity",
        "value": "20",
        "unit": "L",
        "size": "Small",
        "color": "Blue",
        "confidence": 0.71,
        "region": dict(_CLEAR_REGION_SMALL),
        "text": "图片中出现未登记的颜色与尺码组合",
    },
    # 属性不在候选白名单内：必须拒绝。
    {
        "attribute": "dimension",
        "value": "40x30x15",
        "unit": "cm",
        "size": None,
        "color": None,
        "confidence": 0.74,
        "region": dict(_CLEAR_REGION_LARGE),
        "text": "规格参数表中的外廓尺寸列",
    },
)

# 模糊表：行位置可辨，但数字无法辨认；数值一律保留未知，不给出任何数值。
_BLURRY_RAW_ITEMS: tuple[dict[str, Any], ...] = (
    {
        "attribute": "capacity",
        "value": None,
        "unit": None,
        "size": "Small",
        "color": None,
        "confidence": 0.32,
        "region": dict(_CLEAR_REGION_SMALL),
        "text": "Size Small｜容量数字模糊，无法辨认",
    },
    {
        "attribute": "weight",
        "value": None,
        "unit": None,
        "size": "Small",
        "color": None,
        "confidence": 0.28,
        "region": dict(_CLEAR_REGION_SMALL),
        "text": "Size Small｜重量数字模糊，无法辨认",
    },
    {
        "attribute": "capacity",
        "value": None,
        "unit": None,
        "size": "Large",
        "color": None,
        "confidence": 0.31,
        "region": dict(_CLEAR_REGION_LARGE),
        "text": "Size Large｜容量数字模糊，无法辨认",
    },
    {
        "attribute": "weight",
        "value": None,
        "unit": None,
        "size": "Large",
        "color": None,
        "confidence": 0.26,
        "region": dict(_CLEAR_REGION_LARGE),
        "text": "Size Large｜重量数字模糊，无法辨认",
    },
    {
        "attribute": "capacity",
        "value": None,
        "unit": None,
        "size": "Small",
        "color": "Blue",
        "confidence": 0.29,
        "region": dict(_CLEAR_REGION_SMALL),
        "text": "图片中出现未登记的颜色与尺码组合",
    },
)

# 无坐标表：数值可读，但原图没有可信坐标；只给摘录，不伪造框选。
_NOCOORD_RAW_ITEMS: tuple[dict[str, Any], ...] = tuple(
    {**item, "region": None}
    for item in _CLEAR_RAW_ITEMS
    if item["attribute"] in ALLOWED_ATTRIBUTES and item["color"] is None
)

# 输出无效样本：夹具输出结构不合格，必须整体拒绝，不得返回残缺结果。
INVALID_RAW_OUTPUT: dict[str, Any] = {"candidates": "not-a-list"}

_RAW_OUTPUT_BY_SAMPLE: dict[str, dict[str, Any]] = {
    CLEAR_SAMPLE_ID: {"candidates": [dict(item) for item in _CLEAR_RAW_ITEMS]},
    BLURRY_SAMPLE_ID: {"candidates": [dict(item) for item in _BLURRY_RAW_ITEMS]},
    NOCOORD_SAMPLE_ID: {"candidates": [dict(item) for item in _NOCOORD_RAW_ITEMS]},
    INVALID_SAMPLE_ID: INVALID_RAW_OUTPUT,
}


@dataclass(frozen=True)
class VisionOutcome:
    """一次视觉候选请求的完整结果：HTTP 状态码、响应体与是否成功。"""

    status_code: int
    body: dict[str, Any]
    succeeded: bool


def _fixture_match(
    sample_id: str, template_version: str, output_contract_version: str
) -> bool:
    return (
        sample_id in FIXTURE_SAMPLE_IDS
        and template_version == FIXTURE_TEMPLATE_VERSION
        and output_contract_version == FIXTURE_OUTPUT_CONTRACT_VERSION
    )


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    number = float(value)
    return number == number and number not in (float("inf"), float("-inf"))


def _valid_region(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    if set(value.keys()) != set(REGION_KEYS):
        return False
    return all(_is_number(value[key]) and float(value[key]) >= 0 for key in REGION_KEYS)


def _validate_raw_output(payload: Any) -> list[dict[str, Any]] | None:
    """校验夹具输出结构；不合格返回 None，调用方不得返回残缺结果。"""
    if not isinstance(payload, dict):
        return None
    if set(payload.keys()) != {"candidates"}:
        return None
    items = payload.get("candidates")
    if not isinstance(items, list) or not items:
        return None
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        # 只允许契约规定的字段：任何多余内容都视为不合格。
        if set(item.keys()) != _RAW_ITEM_KEYS:
            return None
        attribute = item.get("attribute")
        value = item.get("value")
        unit = item.get("unit")
        size = item.get("size")
        color = item.get("color")
        confidence = item.get("confidence")
        region = item.get("region")
        text = item.get("text")
        if not isinstance(attribute, str) or not attribute.strip():
            return None
        if value is not None and not isinstance(value, str):
            return None
        if unit is not None and not isinstance(unit, str):
            return None
        if size is not None and (not isinstance(size, str) or not size.strip()):
            return None
        if color is not None and (not isinstance(color, str) or not color.strip()):
            return None
        if not _is_number(confidence) or not (0.0 <= float(confidence) <= 1.0):
            return None
        if not _valid_region(region):
            return None
        if not isinstance(text, str) or not text.strip():
            return None
        normalized.append(
            {
                "attribute": attribute,
                "value": value,
                "unit": unit,
                "size": size,
                "color": color,
                "confidence": float(confidence),
                "region": dict(region) if isinstance(region, dict) else None,
                "text": text,
            }
        )
    return normalized


def _option_value(record: Any, name: str) -> str:
    options = getattr(record, "options", ()) or ()
    for option in options:
        if isinstance(option, dict) and option.get("name") == name:
            raw = option.get("value")
            return raw.strip().casefold() if isinstance(raw, str) else ""
    return ""


def _resolve_sku_id(
    active_skus: list[Any], size: str | None, color: str | None
) -> str | None:
    """按尺码（与颜色）在当前在册 SKU 中定位；没有匹配时返回 None。"""
    if size is None:
        return None
    wanted_size = size.strip().casefold()
    matches = [
        record for record in active_skus if _option_value(record, SIZE_OPTION) == wanted_size
    ]
    if color is not None:
        wanted_color = color.strip().casefold()
        matches = [
            record
            for record in matches
            if _option_value(record, COLOR_OPTION) == wanted_color
        ]
    if not matches:
        return None
    sku_id = getattr(matches[0], "sku_id", None)
    return sku_id if isinstance(sku_id, str) and sku_id else None


def run_replay(
    *,
    sample_id: str,
    template_version: str,
    output_contract_version: str,
    product_id: str,
    image_id: str,
    active_skus: list[Any],
) -> VisionOutcome:
    """匹配内置夹具并把原始候选整理成契约要求的响应体。

    `active_skus` 是该商品当前在册 SKU；候选只会指向其中之一或为 null，
    不会因为图片新增任何规格。
    """
    if not _fixture_match(sample_id, template_version, output_contract_version):
        return VisionOutcome(
            409,
            {
                "code": REPLAY_MISS_CODE,
                "message": "没有匹配的回放夹具，请更换样本或停止",
                "options": list(REPLAY_MISS_OPTIONS),
            },
            False,
        )

    raw_items = _validate_raw_output(_RAW_OUTPUT_BY_SAMPLE.get(sample_id))
    if raw_items is None:
        return VisionOutcome(
            502,
            {
                "code": OUTPUT_INVALID_CODE,
                "message": "视觉候选输出不符合契约，已整体丢弃",
            },
            False,
        )

    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for item in raw_items:
        attribute = item["attribute"]
        if attribute not in ALLOWED_ATTRIBUTES:
            rejected.append(
                {
                    "attribute": attribute,
                    "code": UNKNOWN_ATTRIBUTE_CODE,
                    "message": "属性不在视觉候选白名单内",
                }
            )
            continue

        size = item["size"]
        sku_id: str | None = None
        if size is not None:
            sku_id = _resolve_sku_id(active_skus, size, item["color"])
            if sku_id is None:
                # 图片里出现的组合并未登记：拒绝该候选，不新增规格，也不给出 sku_id。
                rejected.append(
                    {
                        "attribute": attribute,
                        "code": SKU_NOT_REGISTERED_CODE,
                        "message": "图片中的规格组合未在册，不新增规格",
                    }
                )
                continue

        confidence = item["confidence"]
        candidates.append(
            {
                "attribute": attribute,
                "value": item["value"],
                "unit": item["unit"],
                "sku_id": sku_id,
                "confidence": confidence,
                "low_confidence": confidence < CONFIDENCE_THRESHOLD,
                "source": AI_SOURCE,
                "confirmed": False,
                "evidence": {
                    "region": item["region"],
                    "text": item["text"],
                },
            }
        )

    needs_more_material = any(
        candidate["value"] is None for candidate in candidates
    )

    body: dict[str, Any] = {
        "candidate_id": f"vsc-{uuid.uuid4().hex}",
        "product_id": product_id,
        "image_id": image_id,
        "mode": REPLAY_MODE,
        "model": REPLAY_MODEL_ID,
        "display_name": MODEL_DISPLAY_NAME,
        "role": VISION_ROLE,
        "capability": CAPABILITY,
        "status": STATUS_SUCCEEDED,
        "candidates": candidates,
        "rejected": rejected,
        # 只用本地快照：从不生成、返回或依赖任何公共图片地址。
        "input_summary": {
            "image_id": image_id,
            "local_snapshot": True,
            "public_url": None,
        },
        "needs_more_material": needs_more_material,
    }
    return VisionOutcome(200, body, True)
