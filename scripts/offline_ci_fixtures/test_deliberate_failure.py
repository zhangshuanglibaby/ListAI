"""故意失败的测试夹具 —— 只用于核对离线入口的失败定位与退出状态。

默认被跳过（``LISTAI_OFFLINE_CI_INJECT_FAILURE`` 未置 1 时整模块 skip），
因此不会影响常规全量回归的收集数量与结果；本目录也不在 ``testpaths`` 里。

只有 ``scripts/offline_ci.py --inject-failure`` 才会把它连同 ``tests/`` 一起交给 pytest，
并把环境变量置 1。届时这条用例**必须**失败，入口必须把它判成「新增失败」并返回非成功。
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("LISTAI_OFFLINE_CI_INJECT_FAILURE") != "1",
    reason="仅在离线入口的 --inject-failure 模式下执行",
)


def test_deliberate_failure_is_reported_as_new() -> None:
    """故意失败：用于核对离线入口会如实报红并定位到本用例。"""
    assert False, "故意失败：离线入口必须把本用例判成新增失败并返回非成功"
