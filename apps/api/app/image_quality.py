# -*- coding: utf-8 -*-
"""图片尺寸探测与质量提示（任务 10）。

只做结构探测：按 PNG 的 IHDR 与 JPEG 的 SOF 段读取宽高，不解码像素、
不落盘、不引入第三方图像库。尺寸无法辨认时保留未知（宽高记为 0），
由调用方给出补件建议，绝不据此推测任何商品事实或新增规格。
"""

from __future__ import annotations

import struct
from typing import Any

# 低于该边长的图片视为分辨率不足：给出警告并建议补件，不因此拒绝关联。
MIN_DIMENSION = 800

LOW_RESOLUTION_CODE = "LOW_RESOLUTION"
DUPLICATE_IMAGE_CODE = "DUPLICATE_IMAGE"

# 探测时最多解析的标记数与扫描字节数，防止畸形文件造成长时间循环。
MAX_JPEG_MARKERS = 4096
MAX_PROBE_BYTES = 1024 * 1024

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_IHDR_OFFSET = 12
PNG_IHDR = b"IHDR"
PNG_IHDR_PAYLOAD_OFFSET = 16

# JPEG SOFn 段（0xC0-0xCF），排除 DHT(C4)、JPG(C8) 与 DAC(CC)。
JPEG_SOF_MARKERS = frozenset(
    marker
    for marker in range(0xC0, 0xD0)
    if marker not in (0xC4, 0xC8, 0xCC)
)


def _probe_png(data: bytes) -> tuple[int, int] | None:
    if len(data) < PNG_IHDR_PAYLOAD_OFFSET + 8:
        return None
    if data[PNG_IHDR_OFFSET : PNG_IHDR_OFFSET + len(PNG_IHDR)] != PNG_IHDR:
        return None
    width, height = struct.unpack(
        ">II", data[PNG_IHDR_PAYLOAD_OFFSET : PNG_IHDR_PAYLOAD_OFFSET + 8]
    )
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


def _probe_jpeg(data: bytes) -> tuple[int, int] | None:
    limit = min(len(data), MAX_PROBE_BYTES)
    index = 2  # 跳过 SOI
    for _ in range(MAX_JPEG_MARKERS):
        if index + 1 >= limit:
            return None
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        index += 2
        if marker == 0xFF:  # 填充字节，继续寻找标记
            index -= 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xD9 or marker == 0xDA:  # EOI 或进入压缩数据
            return None
        if index + 2 > limit:
            return None
        segment_length = struct.unpack(">H", data[index : index + 2])[0]
        if segment_length < 2:
            return None
        if marker in JPEG_SOF_MARKERS:
            if index + 7 > limit:
                return None
            height, width = struct.unpack(">HH", data[index + 3 : index + 7])
            if width <= 0 or height <= 0:
                return None
            return int(width), int(height)
        index += segment_length
    return None


def probe_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """按内容探测宽高；无法辨认时返回 None（尺寸保持未知）。"""
    if not isinstance(data, (bytes, bytearray)):
        return None
    payload = bytes(data)
    if payload.startswith(PNG_MAGIC):
        return _probe_png(payload)
    if payload.startswith(b"\xff\xd8\xff"):
        return _probe_jpeg(payload)
    return None


def is_low_resolution(width: Any, height: Any) -> bool:
    """任一边长低于下限即视为分辨率不足；未知尺寸（0）同样按不足处理。"""
    try:
        width_value = int(width)
        height_value = int(height)
    except (TypeError, ValueError):
        return True
    return width_value < MIN_DIMENSION or height_value < MIN_DIMENSION


def build_quality_warnings(
    width: Any,
    height: Any,
    *,
    duplicate: bool = False,
    dimensions_known: bool = True,
) -> list[dict[str, str]]:
    """生成质量警告；企业级质量问题只给警告，不因此拒绝关联。"""
    warnings: list[dict[str, str]] = []

    if not dimensions_known:
        warnings.append(
            {
                "code": LOW_RESOLUTION_CODE,
                "message": (
                    "无法从素材辨认图片尺寸（尺寸保留未知），请补件后重新核对，"
                    "不要据此填写任何商品事实。"
                ),
            }
        )
    elif is_low_resolution(width, height):
        warnings.append(
            {
                "code": LOW_RESOLUTION_CODE,
                "message": (
                    f"图片分辨率不足：当前 {int(width)}×{int(height)}，"
                    f"任一边长低于 {MIN_DIMENSION} 像素，建议补件更高分辨率的原图。"
                ),
            }
        )

    if duplicate:
        warnings.append(
            {
                "code": DUPLICATE_IMAGE_CODE,
                "message": "该商品已关联内容相同的图片，请核对是否为重复关联并补件。",
            }
        )

    return warnings
