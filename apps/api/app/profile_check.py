"""档案检查的纯规则实现（任务 20）。

检查只读取商品当前字段并按固定规则判断，不调用任何模型、不产生费用，
也不访问磁盘或外部服务。结果只包含规则编码与是否通过，
不包含口令、密钥、Cookie、磁盘路径或完整报价。
"""

from __future__ import annotations

from typing import Any

CHECK_NAME_PRESENT = "NAME_PRESENT"
CHECK_NAME_LENGTH = "NAME_LENGTH"
CHECK_INTERNAL_CODE_PRESENT = "INTERNAL_CODE_PRESENT"
CHECK_INTERNAL_CODE_FORMAT = "INTERNAL_CODE_FORMAT"
CHECK_NOT_ARCHIVED = "NOT_ARCHIVED"

MAX_NAME_LENGTH = 200
MAX_INTERNAL_CODE_LENGTH = 100
_INTERNAL_CODE_ALLOWED = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
)


def run_profile_check(product: dict[str, Any]) -> dict[str, Any]:
    """对一件商品执行档案检查，返回最小结果。

    product 是商品对象（products 模块的 to_payload 结果）。
    """
    name = str(product.get("name") or "")
    internal_code = str(product.get("internal_code") or "")
    archive_status = str(product.get("archive_status") or "")

    checks = [
        {
            "code": CHECK_NAME_PRESENT,
            "passed": bool(name.strip()),
        },
        {
            "code": CHECK_NAME_LENGTH,
            "passed": len(name) <= MAX_NAME_LENGTH,
        },
        {
            "code": CHECK_INTERNAL_CODE_PRESENT,
            "passed": bool(internal_code.strip()),
        },
        {
            "code": CHECK_INTERNAL_CODE_FORMAT,
            "passed": bool(internal_code)
            and len(internal_code) <= MAX_INTERNAL_CODE_LENGTH
            and all(char in _INTERNAL_CODE_ALLOWED for char in internal_code),
        },
        {
            "code": CHECK_NOT_ARCHIVED,
            "passed": archive_status != "ARCHIVED",
        },
    ]

    failed = [item for item in checks if not item["passed"]]
    return {
        "operation": "profile_check",
        "product_id": str(product.get("product_id") or ""),
        "input_revision": int(product.get("revision") or 0),
        "passed": not failed,
        "failed_count": len(failed),
        "checks": checks,
    }
