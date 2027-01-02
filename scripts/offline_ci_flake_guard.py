#!/usr/bin/env python3
"""区分「Docker 栈负载抖动」与「真实回归」的可机械判定检查。

本脚本**只做诊断分类**：它不改写 ``scripts/offline_ci_baseline.json``、不改写任何
断言、也不影响 ``scripts/offline_ci.py`` 的退出码。门禁仍然按「新增失败即失败」
判定；本脚本只回答「这次全量里多出来的失败，是负载抖动还是真回归」。

判定规则（两条证据必须**同时**成立才判为抖动）：

1. **额外失败只落在抖动文件里** —— 全量日志里「观测到的失败节点 − 基线已知失败」
   的差集，每一个节点的文件都必须在 ``FLAKY_FILES`` 内，并且日志里出现
   Postgres 目录/锁类错误标记（``DeadlockDetected`` / ``UniqueViolation`` /
   ``pg_type_typname_nsp_index`` / ``ShareLock``）。
2. **把抖动文件单独重跑是干净的** —— 单独跑 ``FLAKY_FILES`` 得到的失败节点
   全部是基线已知失败（零新增），且单独跑的日志里没有上述目录/锁类标记。

只满足第 1 条时判为「疑似抖动、证据不足」，**必须**用 ``--confirm`` 补第 2 条；
不满足第 1 条一律判为真实回归。

用法::

    uv run --no-sync python scripts/offline_ci_flake_guard.py --log <pytest.log>
    uv run --no-sync python scripts/offline_ci_flake_guard.py --log <pytest.log> --confirm

退出码：``0`` 无新增失败 / ``10`` 抖动已确认（两条证据齐备，不是回归）/
``20`` 疑似抖动但缺第二条证据 / ``30`` 真实回归 / ``40`` 输入不合法。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = ROOT / "scripts" / "offline_ci_baseline.json"

# 高负载下会大面积转 ERROR 的 Docker 栈测试文件（坑 11 / 108 / 128 / 154 / 167）。
#
# 必须是**全部**会起 Compose 栈的测试文件，不能只列两个：2027-01-02 的真实抖动事件里，
# 额外失败打在 `tests/test_supplier_stack.py::test_suppliers_table_exists` 上
# （该文件单独重跑通过、日志含 4 个 DeadlockDetected），只列两个文件会把真抖动误判成「真实回归」。
#
# 放宽白名单不会掩盖真回归：判据仍要求日志含目录/锁类标记，且 `--confirm` 会把这些文件
# 单独重跑、要求零新增失败才确认抖动。
FLAKY_FILES = (
    "tests/test_bootstrap_stack.py",
    "tests/test_product_stack.py",
    "tests/test_supplier_stack.py",
    "tests/test_session_stack.py",
    "tests/test_workbench_stack.py",
)

# Postgres 目录/锁类错误标记：出现即说明是并发建库竞态，不是业务回归。
CATALOG_LOCK_MARKERS = (
    "DeadlockDetected",
    "UniqueViolation",
    "pg_type_typname_nsp_index",
    "ShareLock",
)

NODE_LINE_RE = re.compile(r"^(?:FAILED|ERROR)\s+((?:tests|scripts)/[^\s]+\.py(?:::[^\s]+)?)")

EXIT_CLEAN = 0
EXIT_FLAKE_CONFIRMED = 10
EXIT_FLAKE_UNCONFIRMED = 20
EXIT_REGRESSION = 30
EXIT_BAD_INPUT = 40


def read_nodes(text: str) -> set[str]:
    """从 pytest 汇总行里取裸节点 ID（剥掉 ``FAILED ``/``ERROR `` 前缀与 `` - 消息`` 后缀）。"""
    return {
        match.group(1)
        for match in (NODE_LINE_RE.match(line) for line in text.splitlines())
        if match
    }


def node_file(node: str) -> str:
    return node.split("::", 1)[0]


def load_baseline(path: Path) -> set[str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"基线清单不可读：{path}（{exc}）") from exc
    known = payload.get("pytest", {}).get("known_failures")
    if not isinstance(known, list):
        raise SystemExit(f"基线清单缺少 pytest.known_failures：{path}")
    return {str(item) for item in known}


def has_catalog_lock_marker(text: str) -> bool:
    return any(marker in text for marker in CATALOG_LOCK_MARKERS)


def isolated_rerun(log_path: Path) -> str:
    """把抖动文件单独重跑一次，返回该次运行的完整输出。"""
    command = [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "-q",
        "-p",
        "no:randomly",
        *FLAKY_FILES,
    ]
    completed = subprocess.run(
        command,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    output = completed.stdout + completed.stderr
    log_path.write_text(output, encoding="utf-8")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="区分 Docker 栈负载抖动与真实回归（只做诊断）")
    parser.add_argument("--log", required=True, help="一次全量 pytest 运行的日志文件")
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE), help="已知基线清单路径")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="额外把抖动文件单独重跑一次，补齐第二条证据",
    )
    args = parser.parse_args(argv)

    log_path = Path(args.log)
    if not log_path.is_file():
        print(f"日志不存在：{log_path}", file=sys.stderr)
        return EXIT_BAD_INPUT
    text = log_path.read_text(encoding="utf-8", errors="replace")
    observed = read_nodes(text)
    known = load_baseline(Path(args.baseline))
    extra = sorted(observed - known)

    if not extra:
        print(f"干净：观测 {len(observed)} 条失败，全部是基线已知失败，零新增。")
        return EXIT_CLEAN

    extra_files = sorted({node_file(node) for node in extra})
    only_flaky_files = all(item in FLAKY_FILES for item in extra_files)
    marker = has_catalog_lock_marker(text)
    print(f"新增失败 {len(extra)} 条，涉及文件：{'、'.join(extra_files)}")
    print(f"证据 1a（新增失败只落在抖动文件）：{'成立' if only_flaky_files else '不成立'}")
    print(f"证据 1b（日志含 Postgres 目录/锁类标记）：{'成立' if marker else '不成立'}")

    if not (only_flaky_files and marker):
        print("判定：真实回归 —— 额外失败不满足抖动形态，不得按抖动放过。")
        for node in extra:
            print(f"  新增：{node}")
        return EXIT_REGRESSION

    if not args.confirm:
        print("判定：疑似抖动，但缺第二条证据 —— 请加 --confirm 单独重跑抖动文件。")
        return EXIT_FLAKE_UNCONFIRMED

    with tempfile.TemporaryDirectory() as tmp:
        isolated_text = isolated_rerun(Path(tmp) / "isolated.log")
    isolated_nodes = read_nodes(isolated_text)
    isolated_extra = sorted(isolated_nodes - known)
    isolated_marker = has_catalog_lock_marker(isolated_text)
    print(f"证据 2a（单独重跑零新增失败）：{'成立' if not isolated_extra else '不成立'}")
    print(f"证据 2b（单独重跑无目录/锁类标记）：{'成立' if not isolated_marker else '不成立'}")

    if isolated_extra or isolated_marker:
        print("判定：真实回归 —— 单独重跑仍不干净，不得按抖动放过。")
        for node in isolated_extra:
            print(f"  单独重跑新增：{node}")
        return EXIT_REGRESSION

    print("判定：负载抖动（两条证据齐备）—— 全量里的额外失败不是回归。")
    for node in extra:
        print(f"  抖动：{node}")
    return EXIT_FLAKE_CONFIRMED


if __name__ == "__main__":
    raise SystemExit(main())
