#!/usr/bin/env python3
"""ListAI 离线检查与业务回归入口 —— 本地与 CI 跑的是**同一套**检查。

    uv run --no-sync python scripts/offline_ci.py                 # 全量
    uv run --no-sync python scripts/offline_ci.py --only policy   # 只跑部分阶段（其余记为「未跑」）
    uv run --no-sync python scripts/offline_ci.py --inject-failure  # 叠加一条故意失败的夹具
    uv run --no-sync python scripts/offline_ci.py --write-baseline  # 用本次实跑结果重写已知基线清单
    uv run --no-sync python scripts/offline_ci.py --write-baseline-from <日志目录>  # 从上一次实跑重建基线
    LISTAI_OFFLINE_CI_WRITE_BASELINE=1 uv run --no-sync python scripts/offline_ci.py  # 同上（环境变量形式）

覆盖的检查（AC1）：
  static-backend   后端静态检查（stdlib AST：语法、重复顶层名、调试残留、裸 except、eval/exec）
  static-frontend  前端静态检查（``vite build``：SFC 模板与模块解析编译）
  types-frontend   前端类型检查（``vue-tsc --noEmit``）
  pytest           一次跑完 ``tests/`` 全量，再按文件归入 unit / contracts / evaluations / stack
  migration        隔离 Compose 项目 + 一次性私有卷上的**空库** ``alembic upgrade head``
  policy           硬约束（零外发、无凭据要求、私有卷隔离、CI 定义无上传/无发布/无密钥）

判定口径（AC3）：
  * 「必要检查未跑 / 未测」「硬性违规」「测试失败」一律返回非成功；
  * 失败分成**新增失败**与**已知基线失败**两类分别展示。已知基线失败**如实列出、不算通过**，
    入口因此在当前仓库上返回非成功 —— 这是刻意的，不提供任何「把基线算成通过」的开关；
  * 通过标准只有「检查已执行 + 无新增失败 + 无硬性违规 + 无未跑」，**不使用任何评测指标阈值**；
  * 未授权或工具不可用的实测一律标「未测」，绝不显示为通过。

全程为本地校验与离线回放：不接入任何真实店铺、云对象存储、公开图链或平台发布，
不调用任何付费模型，不上传任何私有数据、日志或密钥，不触发任何远端发布。
"""

from __future__ import annotations

import argparse
import ast
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
BASELINE_PATH = SCRIPTS_DIR / "offline_ci_baseline.json"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "offline-ci.yml"
FIXTURE_DIR = SCRIPTS_DIR / "offline_ci_fixtures"
NETGUARD_REPORT_ENV = "LISTAI_OFFLINE_CI_NETGUARD_REPORT"
INJECT_ENV = "LISTAI_OFFLINE_CI_INJECT_FAILURE"
WRITE_BASELINE_ENV = "LISTAI_OFFLINE_CI_WRITE_BASELINE"

EXIT_OK = 0
EXIT_NEW_FAILURE = 1
EXIT_NOT_RUN = 2
EXIT_VIOLATION = 3
EXIT_KNOWN_BASELINE = 4
EXIT_INTERNAL = 9

STAGES = ("static-backend", "static-frontend", "types-frontend", "pytest", "migration", "policy")
STAGE_LABELS = {
    "static-backend": "静态检查（后端）",
    "static-frontend": "静态检查（前端）",
    "types-frontend": "类型检查（前端）",
    "pytest": "单元测试 / 公开业务契约 / 离线评测 / Docker 端到端栈",
    "migration": "空库迁移",
    "policy": "硬约束",
    "browser": "浏览器回归（#52 · Playwright 驱动真实页面）",
}

PYTEST_CATEGORIES = ("unit", "contracts", "evaluations", "stack")
CATEGORY_LABELS = {
    "unit": "单元测试",
    "contracts": "公开业务契约",
    "evaluations": "离线评测",
    "stack": "Docker 端到端栈",
    "injected": "注入的故意失败夹具",
}

#: 离线评测模块的契约测试。清单里的文件必须都存在，否则按硬性违规处理（防止分类漂移）。
EVALUATION_FILES = frozenset(
    {
        "test_retrieval_evaluation_contract.py",
        "test_rerank_experiment_contract.py",
        "test_query_rewrite_experiment_contract.py",
        "test_assistant_evaluation_contract.py",
        "test_experiment_report_contract.py",
        "test_experiment_comparison_contract.py",
        "test_product_evaluation_contract.py",
    }
)

#: 测试阶段必须清空的环境变量：付费模型凭据、实测授权、外发授权、外部追踪与只读 MCP 令牌。
#: 清空后默认回放成立，即使维护者 shell 里残留了这些变量也不会被带进测试。
CREDENTIAL_ENV_VARS = (
    "LISTAI_ARK_API_KEY",
    "LISTAI_ARK_BASE_URL",
    "LISTAI_ARK_MODEL",
    "LISTAI_ASSISTANT_MODEL",
    "LISTAI_ASSISTANT_LIVE_AUTHORIZED",
    "LISTAI_MODEL_LIVE_SCOPE",
    "LISTAI_MODEL_LIVE_BUDGET_CALLS",
    "LISTAI_MODEL_API_KEY",
    "LISTAI_ADMIN_USERNAME",
    "LISTAI_ADMIN_PASSWORD_SALT",
    "LISTAI_ADMIN_PASSWORD_HASH",
    "LISTAI_LANGFUSE_CREDENTIAL",
    "LISTAI_LANGFUSE_TRACING_ENABLED",
    "LISTAI_LANGFUSE_OUTBOUND_AUTHORIZED",
    "LISTAI_LANGFUSE_ALLOWED_SCOPES",
    "LISTAI_QUERY_REWRITE_CREDENTIAL",
    "LISTAI_QUERY_REWRITE_EXPERIMENT_ENABLED",
    "LISTAI_QUERY_REWRITE_OUTBOUND_AUTHORIZED",
    "LISTAI_RERANK_CREDENTIAL",
    "LISTAI_RERANK_EXPERIMENT_ENABLED",
    "LISTAI_RERANK_OUTBOUND_AUTHORIZED",
    "LISTAI_READONLY_MCP_ENABLED",
    "LISTAI_READONLY_MCP_SESSION_TOKEN",
    "LISTAI_READONLY_MCP_SCOPE_ID",
    "LISTAI_TRACING_DIAGNOSTICS",
    "DATABASE_URL",
    "SHOPIFY_ACCESS_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "AZURE_CLIENT_SECRET",
)

#: 通过标准只有这三类，不含任何评测指标阈值（AC3：不得以优化目标充当通过标准）。
PASS_RULES = ("executed", "no_new_failures", "no_hard_violations")

#: CI 定义里禁止出现的片段：上传、发布、密钥引用、外部命令。
FORBIDDEN_CI_SUBSTRINGS = (
    "upload-artifact",
    "actions/upload",
    "artifacts:",
    "deploy",
    "release",
    "publish",
    "secrets.",
    "id-token:",
    "docker push",
    "git push",
    "aws s3",
    "slack",
    "webhook",
    "twine",
)
FORBIDDEN_CI_COMMAND_RE = re.compile(r"(?m)^\s*(?:-\s*)?(?:run:\s*)?(?:gh|curl|wget|scp|rsync|ssh|nc)\s")
REQUIRED_CI_SUBSTRINGS = ("scripts/offline_ci.py", "permissions:", "contents: read")

NODE_LINE_RE = re.compile(
    r"^(FAILED|ERROR) ((?:tests|scripts)/[^\s]+\.py(?:::[^\s]+)?)"
)
COLLECT_LINE_RE = re.compile(r"^((?:tests|scripts)/[^\s]+\.py::[^\s]+)")
TYPECHECK_ERROR_RE = re.compile(r"^(\S+\(\d+,\d+\)): error (TS\d+):")


# --------------------------------------------------------------------------- 脱敏


_SECRET_KEY_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:PASSWORD|SECRET|TOKEN|API_KEY|APIKEY|CREDENTIAL|SALT|HASH|COOKIE)"
    r"[A-Za-z0-9_]*)(\s*[:=]\s*)([^\s,;\"']+)"
)
_URL_CRED_RE = re.compile(r"(?i)\b(postgres(?:ql)?|mysql|mongodb|redis|amqp)://[^\s\"']+")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")
_HOME_RE = re.compile(r"/Users/[^/\s\"']+")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._\-]{8,}")


def _secret_values() -> list[str]:
    values: list[str] = []
    for name, value in os.environ.items():
        upper = name.upper()
        if not value or len(value) < 8:
            continue
        if any(
            token in upper
            for token in ("PASSWORD", "SECRET", "TOKEN", "API_KEY", "APIKEY", "CREDENTIAL")
        ):
            values.append(value)
    return values


def redact(text: str) -> str:
    """把摘要里的凭据、连接串与本机用户路径换成占位符。"""
    if not text:
        return text
    for value in _secret_values():
        text = text.replace(value, "[redacted]")
    text = _SECRET_KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)
    text = _URL_CRED_RE.sub(lambda m: f"{m.group(1)}://[redacted]", text)
    text = _SK_RE.sub("[redacted]", text)
    text = _JWT_RE.sub("[redacted]", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} [redacted]", text)
    text = _HOME_RE.sub("~", text)
    return text


# --------------------------------------------------------------------------- 数据结构


@dataclass
class Check:
    key: str
    category: str
    status: str  # passed / failed / not_run / untested
    detail: str = ""
    pass_rule: str = "executed"


@dataclass
class Context:
    stages: tuple[str, ...]
    inject_failure: bool
    write_baseline: bool
    log_dir: Path
    private_dir: Path
    baseline: dict
    checks: list[Check] = field(default_factory=list)
    new_failures: list[str] = field(default_factory=list)
    known_failures: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    untested: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    netguard_attempts: int = 0
    compose_project: str = ""
    pytest_summary: dict[str, int] = field(default_factory=dict)
    collected_total: int = 0
    collected_by_category: dict[str, int] = field(default_factory=dict)
    typecheck_known: list[str] = field(default_factory=list)
    typecheck_new: list[str] = field(default_factory=list)
    typecheck_errors: list[str] = field(default_factory=list)
    pytest_failed_nodes: list[str] = field(default_factory=list)


def run_command(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 3600,
    log_path: Path | None = None,
) -> tuple[int, str]:
    """跑一条命令，输出写日志文件并返回 (退出码, 合并后的文本)。"""
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd or ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        output = (completed.stdout or "") + (completed.stderr or "")
        code = completed.returncode
    except FileNotFoundError as exc:
        output = f"命令不存在: {exc}\n"
        code = 127
    except subprocess.TimeoutExpired:
        output = f"命令超时（{timeout}s）: {' '.join(command)}\n"
        code = 124
    elapsed = time.monotonic() - started
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(f"\n$ {' '.join(command)}\n")
            handle.write(f"# exit={code} elapsed={elapsed:.1f}s\n")
            handle.write(output)
    return code, output


def sanitized_env(context: Context) -> dict[str, str]:
    """测试阶段使用的环境：清空全部凭据/实测授权，指向一次性私有卷，固定哈希种子。"""
    env = dict(os.environ)
    for name in CREDENTIAL_ENV_VARS:
        env.pop(name, None)
    env["PYTHONHASHSEED"] = "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["LISTAI_PRIVATE_DATA_DIR"] = str(context.private_dir)
    env[NETGUARD_REPORT_ENV] = str(context.log_dir / "netguard.json")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SCRIPTS_DIR}{os.pathsep}{existing}" if existing else str(SCRIPTS_DIR)
    return env


# --------------------------------------------------------------------------- 阶段：后端静态检查


def _python_files() -> list[Path]:
    files: list[Path] = []
    for relative in ("apps/api/app", "apps/api/migrations", "tests", "scripts"):
        directory = ROOT / relative
        if not directory.exists():
            continue
        files.extend(sorted(directory.rglob("*.py")))
    return files


def stage_static_backend(context: Context) -> None:
    problems: list[str] = []
    checked = 0
    for path in _python_files():
        relative = path.relative_to(ROOT)
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            problems.append(f"{relative}: 不是合法 UTF-8（{exc.reason}）")
            continue
        if not source.endswith("\n"):
            problems.append(f"{relative}: 文件末尾缺少换行")
        try:
            tree = ast.parse(source, filename=str(relative))
        except SyntaxError as exc:
            problems.append(f"{relative}:{exc.lineno}: 语法错误 {exc.msg}")
            continue
        checked += 1

        names = [
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        for name, count in collections.Counter(names).items():
            if count > 1:
                problems.append(f"{relative}: 顶层名字重复定义 {name}（{count} 次）")

        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                problems.append(f"{relative}:{node.lineno}: 裸 except（会吞掉 BaseException）")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in {"pdb", "ipdb"}:
                        problems.append(f"{relative}:{node.lineno}: 残留调试导入 {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module in {"pdb", "ipdb"}:
                problems.append(f"{relative}:{node.lineno}: 残留调试导入 {node.module}")
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id in {"eval", "exec", "breakpoint"}:
                    problems.append(f"{relative}:{node.lineno}: 禁用调用 {func.id}()")

    detail = f"扫描 {checked} 个 Python 文件（stdlib AST 规则）"
    if problems:
        context.checks.append(
            Check("static-backend", "static-backend", "failed", detail + f"，{len(problems)} 处问题")
        )
        context.new_failures.extend(f"[静态检查·后端] {item}" for item in problems)
    else:
        context.checks.append(Check("static-backend", "static-backend", "passed", detail))
    context.untested.append(
        "后端 lint（Ruff）与类型检查（Pyright）：仓库未声明这两个依赖，本轮不得新增依赖 → 未测。"
        "本阶段是 stdlib AST 静态检查，不等同于 Ruff。"
    )


# --------------------------------------------------------------------------- 阶段：前端静态检查与类型


def _pnpm() -> str | None:
    return shutil.which("pnpm")


def stage_static_frontend(context: Context) -> None:
    pnpm = _pnpm()
    if pnpm is None:
        context.checks.append(
            Check("static-frontend", "static-frontend", "not_run", "本机找不到 pnpm")
        )
        return
    dist = ROOT / "apps" / "web" / "dist"
    existed = dist.exists()
    code, output = run_command(
        [pnpm, "--filter", "@listai/web", "run", "build"],
        log_path=context.log_dir / "static-frontend.log",
        timeout=900,
    )
    if not existed and dist.exists():
        shutil.rmtree(dist, ignore_errors=True)
    if code == 0:
        context.checks.append(
            Check("static-frontend", "static-frontend", "passed", "vite build 编译通过")
        )
    else:
        context.checks.append(
            Check("static-frontend", "static-frontend", "failed", f"vite build 退出码 {code}")
        )
        context.new_failures.append("[静态检查·前端] vite build 失败，见 static-frontend.log")
        for line in output.splitlines()[-15:]:
            if "error" in line.lower():
                context.new_failures.append(f"[静态检查·前端] {redact(line.strip())[:300]}")
    context.untested.append(
        "前端 lint（ESLint）：仓库未声明该依赖，本轮不得新增依赖 → 未测。"
        "本阶段是 vite build 的 SFC 模板与模块解析编译检查。"
    )


def stage_types_frontend(context: Context) -> None:
    pnpm = _pnpm()
    if pnpm is None:
        context.checks.append(
            Check("types-frontend", "types-frontend", "not_run", "本机找不到 pnpm")
        )
        return
    code, output = run_command(
        [pnpm, "--filter", "@listai/web", "run", "typecheck"],
        log_path=context.log_dir / "types-frontend.log",
        timeout=900,
    )
    errors: list[str] = []
    for line in output.splitlines():
        match = TYPECHECK_ERROR_RE.match(line.strip())
        if match:
            errors.append(f"{match.group(1)}: {match.group(2)}")
    known = set(context.baseline.get("web_typecheck", {}).get("known_errors", []))
    context.typecheck_errors = sorted(errors)
    context.typecheck_known = sorted(item for item in errors if item in known)
    context.typecheck_new = sorted(item for item in errors if item not in known)
    for item in context.typecheck_new:
        context.new_failures.append(f"[类型检查·前端] {item}")
    for item in context.typecheck_known:
        context.known_failures.append(f"[类型检查·前端] {item}")
    if code == 0 and not errors:
        context.checks.append(
            Check("types-frontend", "types-frontend", "passed", "vue-tsc --noEmit 零错误")
        )
    else:
        context.checks.append(
            Check(
                "types-frontend",
                "types-frontend",
                "failed",
                f"vue-tsc 报告 {len(errors)} 个错误"
                f"（新增 {len(context.typecheck_new)} / 已知基线 {len(context.typecheck_known)}）",
            )
        )


# --------------------------------------------------------------------------- 阶段：pytest


def category_of(node_id: str) -> str:
    """按**文件**把用例归类。node_id 形如 ``tests/test_x.py::test_y[参数]``。"""
    file_part = node_id.split("::", 1)[0]
    name = Path(file_part).name
    if not file_part.startswith("tests/"):
        return "injected"
    if name in EVALUATION_FILES:
        return "evaluations"
    if name.endswith("_contract.py"):
        return "contracts"
    if name.endswith("_stack.py"):
        return "stack"
    return "unit"


def _pytest_base_command() -> list[str]:
    return ["uv", "run", "--no-sync", "pytest"]


def _collect(context: Context, env: dict[str, str], paths: list[str], log_name: str) -> list[str]:
    code, output = run_command(
        [*_pytest_base_command(), "--collect-only", "-q", "-p", "no:randomly", *paths],
        env=env,
        log_path=context.log_dir / log_name,
        timeout=900,
    )
    if code not in (0, 5):  # 5 = 没有收集到用例
        return []
    return [match.group(1) for match in (COLLECT_LINE_RE.match(line.strip()) for line in output.splitlines()) if match]


def stage_pytest(context: Context) -> None:
    env = sanitized_env(context)
    paths = ["tests"]
    if context.inject_failure:
        paths.append(str(FIXTURE_DIR.relative_to(ROOT)))
        env[INJECT_ENV] = "1"

    # 固定夹具：收集结果必须可重现（同一仓库两次收集逐字一致）。
    first = _collect(context, env, paths, "collect-1.log")
    second = _collect(context, env, paths, "collect-2.log")
    if not first:
        context.checks.append(
            Check("pytest", "pytest", "not_run", "收集不到任何用例，见 collect-1.log")
        )
        return
    if first != second:
        context.violations.append("固定夹具：两次 --collect-only 的用例清单不一致，无法保证可重现")
    context.collected_total = len(first)
    counts = collections.Counter(category_of(node) for node in first)
    context.collected_by_category = dict(counts)

    code, output = run_command(
        [
            *_pytest_base_command(),
            "-q",
            "-p",
            "no:randomly",
            "-p",
            "offline_ci_netguard",
            *paths,
        ],
        env=env,
        log_path=context.log_dir / "pytest.log",
        timeout=3600,
    )

    failures: list[tuple[str, str]] = []
    for line in output.splitlines():
        match = NODE_LINE_RE.match(line)
        if match:
            failures.append((match.group(1), match.group(2)))

    tail = [line for line in output.splitlines() if line.strip()][-6:]
    summary: dict[str, int] = {"exit_code": code}
    for label, pattern in (
        ("passed", r"(\d+) passed"),
        ("failed", r"(\d+) failed"),
        ("errors", r"(\d+) error"),
        ("skipped", r"(\d+) skipped"),
        ("xfailed", r"(\d+) xfailed"),
        ("xpassed", r"(\d+) xpassed"),
    ):
        found = re.search(pattern, "\n".join(tail))
        if found:
            summary[label] = int(found.group(1))
    context.pytest_summary = summary

    if "passed" not in summary and "failed" not in summary and "errors" not in summary:
        context.checks.append(
            Check("pytest", "pytest", "not_run", f"pytest 未给出汇总（退出码 {code}），见 pytest.log")
        )
        return

    context.pytest_failed_nodes = sorted({node for _kind, node in failures})
    known = set(context.baseline.get("pytest", {}).get("known_failures", []))
    baseline_collected = int(context.baseline.get("pytest", {}).get("collected", 0) or 0)
    new_items: list[str] = []
    known_items: list[str] = []
    for kind, node in failures:
        label = f"[pytest·{kind}] {node}"
        (known_items if node in known else new_items).append(label)
    context.new_failures.extend(new_items)
    context.known_failures.extend(known_items)

    if baseline_collected and context.collected_total < baseline_collected:
        context.new_failures.append(
            f"[pytest] 收集用例数从基线 {baseline_collected} 降到 {context.collected_total}，覆盖缩水"
        )

    by_category_new = collections.Counter(category_of(node) for _kind, node in failures if node not in known)
    by_category_known = collections.Counter(category_of(node) for _kind, node in failures if node in known)

    required = list(PYTEST_CATEGORIES) + (["injected"] if context.inject_failure else [])
    for category in required:
        collected = context.collected_by_category.get(category, 0)
        if collected == 0:
            context.checks.append(
                Check(
                    f"pytest:{category}",
                    category,
                    "not_run",
                    f"{CATEGORY_LABELS[category]}：本次收集到 0 条用例",
                )
            )
            continue
        new_count = by_category_new.get(category, 0)
        known_count = by_category_known.get(category, 0)
        status = "failed" if (new_count or known_count) else "passed"
        context.checks.append(
            Check(
                f"pytest:{category}",
                category,
                status,
                f"收集 {collected} 条，新增失败 {new_count}，已知基线失败 {known_count}",
            )
        )

    context.notes.append(
        "pytest 汇总："
        + "，".join(f"{key}={value}" for key, value in summary.items())
        + f"，收集 {context.collected_total} 条"
    )

    report_path = context.log_dir / "netguard.json"
    if report_path.exists():
        try:
            payload = json.loads(report_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            context.violations.append("零外发：网络守卫报告不是合法 JSON")
            return
        context.netguard_attempts = int(payload.get("blocked_attempts", 0))
        if not payload.get("installed"):
            context.violations.append("零外发：网络守卫未安装，本次运行不受拦截保护")
        if context.netguard_attempts:
            context.violations.append(
                f"零外发：测试阶段共有 {context.netguard_attempts} 次外部请求尝试被拦截"
            )
    else:
        context.violations.append("零外发：缺少网络守卫报告，无法证明测试阶段零外部请求")


# --------------------------------------------------------------------------- 阶段：空库迁移


def _compose(project: str, *args: str, timeout: int = 900) -> tuple[int, str]:
    command = [
        "docker",
        "compose",
        "-p",
        project,
        "-f",
        str(ROOT / "compose.yaml"),
        "-f",
        str(ROOT / "tests" / "compose.test.yaml"),
        *args,
    ]
    return run_command(command, timeout=timeout)


def _psql(project: str, database: str, sql: str) -> tuple[int, str]:
    return _compose(
        project,
        "exec",
        "-T",
        "db",
        "psql",
        "-U",
        "listai",
        "-d",
        database,
        "-Atc",
        sql,
        timeout=120,
    )


def stage_migration(context: Context) -> None:
    if shutil.which("docker") is None:
        context.checks.append(Check("migration", "migration", "not_run", "本机找不到 docker"))
        return
    # 每次运行用**全新**的 Compose 项目名：容器、命名卷与镜像标签都属于本次运行，
    # 既不会碰任何既有栈，结束时也只拆自己建的东西（与 tests/test_bootstrap_stack.py 同惯例）。
    project = context.compose_project
    database = f"listai_ci_{uuid.uuid4().hex[:12]}"
    log = context.log_dir / "migration.log"
    problems: list[str] = []
    detail = ""
    try:
        code, output = _compose(project, "build", "api", timeout=1800)
        if code != 0:
            context.checks.append(
                Check("migration", "migration", "not_run", f"构建 api 镜像失败（退出码 {code}）")
            )
            context.notes.append("migration 构建日志：" + redact(output[-500:]))
            return
        code, output = _compose(project, "up", "-d", "db", timeout=900)
        if code != 0:
            context.checks.append(
                Check("migration", "migration", "not_run", f"启动 db 失败（退出码 {code}）")
            )
            return

        deadline = time.monotonic() + 120
        ready = False
        while time.monotonic() < deadline:
            code, _ = _compose(
                project, "exec", "-T", "db", "pg_isready", "-U", "listai", "-d", "listai", timeout=60
            )
            if code == 0:
                ready = True
                break
            time.sleep(2.0)
        if not ready:
            context.checks.append(Check("migration", "migration", "not_run", "db 120 秒内未就绪"))
            return

        code, output = _psql(project, "postgres", f'CREATE DATABASE "{database}"')
        if code != 0:
            context.checks.append(
                Check("migration", "migration", "not_run", f"创建隔离库失败：{redact(output[-300:])}")
            )
            return

        code, output = _psql(
            project, database, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
        )
        if code != 0 or output.strip().splitlines()[-1:] != ["0"]:
            problems.append(f"迁移前库不是空的：{redact(output.strip()[:200])}")

        code, output = _compose(
            project,
            "run",
            "--rm",
            "--no-deps",
            "-e",
            f"POSTGRES_DB={database}",
            "api",
            "sh",
            "-lc",
            "cd /app && alembic heads",
            timeout=600,
        )
        heads = ""
        if code == 0:
            for line in output.splitlines():
                token = line.strip().split()
                if token:
                    heads = token[0]
                    break
        if not heads:
            context.checks.append(
                Check("migration", "migration", "not_run", "读不到 alembic heads")
            )
            return

        for attempt in (1, 2):
            code, output = _compose(
                project,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                f"POSTGRES_DB={database}",
                "api",
                "sh",
                "-lc",
                "cd /app && alembic upgrade head",
                timeout=900,
            )
            if code != 0:
                problems.append(f"第 {attempt} 次 alembic upgrade head 失败（退出码 {code}）")
                break
            _code, tables = _psql(
                project, database, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
            )
            _code, versions = _psql(project, database, "SELECT count(*) FROM public.alembic_version")
            _code, current = _psql(project, database, "SELECT version_num FROM public.alembic_version")
            _code, vector = _psql(
                project, database, "SELECT count(*) FROM pg_extension WHERE extname = 'vector'"
            )
            table_count = tables.strip().splitlines()[-1:] or ["?"]
            version_rows = versions.strip().splitlines()[-1:] or ["?"]
            current_rev = current.strip().splitlines()[-1:] or ["?"]
            vector_count = vector.strip().splitlines()[-1:] or ["?"]
            if current_rev != [heads]:
                problems.append(f"第 {attempt} 次升级后版本是 {current_rev[0]}，期望 {heads}")
            if version_rows != ["1"]:
                problems.append(f"第 {attempt} 次升级后 alembic_version 行数是 {version_rows[0]}，期望 1")
            if vector_count != ["1"]:
                problems.append("升级后没有 vector 扩展")
            if attempt == 1:
                first_tables = table_count[0]
                if not table_count[0].isdigit() or int(table_count[0]) < 2:
                    problems.append(f"升级后 public 表数量异常：{table_count[0]}")
            elif table_count[0] != first_tables:
                problems.append(
                    f"重复升级后表数量从 {first_tables} 变成 {table_count[0]}，迁移不幂等"
                )
            detail = f"空库 → head {heads}，public 表 {table_count[0]} 张"
            if attempt == 2:
                detail += "，重复升级幂等"
        if not problems:
            context.notes.append(
                f"隔离 PostgreSQL：本次唯一 Compose 项目 {project}、一次性库名 {database}、"
                "一次性私有卷（结束时连同卷一起拆除）"
            )

        code, output = run_command(
            [
                "docker",
                "network",
                "inspect",
                f"{project}_default",
                "--format",
                "{{.Internal}}",
            ],
            log_path=log,
            timeout=120,
        )
        if code != 0 or output.strip().splitlines()[-1:] != ["true"]:
            problems.append("迁移用的 Compose 网络不是 internal，容器可能仍可访问外网")
    finally:
        _compose(project, "down", "-v", "--remove-orphans", timeout=300)

    if problems:
        context.checks.append(
            Check("migration", "migration", "failed", "；".join(problems)[:300])
        )
        context.new_failures.extend(f"[空库迁移] {item}" for item in problems)
    else:
        context.checks.append(Check("migration", "migration", "passed", detail))


# --------------------------------------------------------------------------- 阶段：硬约束


def stage_policy(context: Context) -> None:
    # 1) CI 定义审计：无上传、无发布、无密钥引用，且确实调用同一入口。
    if not CI_WORKFLOW.exists():
        context.violations.append(f"CI 定义缺失：{CI_WORKFLOW.relative_to(ROOT)}")
    else:
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        lowered = text.lower()
        hits: list[str] = []
        for token in FORBIDDEN_CI_SUBSTRINGS:
            index = lowered.find(token)
            if index >= 0:
                line_no = text[:index].count("\n") + 1
                hits.append(f"第 {line_no} 行出现禁止片段 {token!r}")
        for match in FORBIDDEN_CI_COMMAND_RE.finditer(text):
            line_no = text[: match.start()].count("\n") + 1
            hits.append(f"第 {line_no} 行出现禁止的外部命令 {match.group(0).strip()!r}")
        for token in REQUIRED_CI_SUBSTRINGS:
            if token not in text:
                hits.append(f"缺少必需片段 {token!r}")
        if hits:
            context.violations.extend(f"CI 定义审计：{item}" for item in hits)

    # 2) 网络守卫自检：确认拦截真的生效（自检本身不外发任何数据包）。
    code, output = run_command(
        [sys.executable, str(SCRIPTS_DIR / "offline_ci_netguard.py")],
        log_path=context.log_dir / "netguard-selftest.log",
        timeout=120,
    )
    if code != 0:
        context.violations.append(f"零外发：网络守卫自检未通过（退出码 {code}）")

    # 3) 无凭据要求：测试阶段环境里不得残留任何凭据或实测授权变量。
    env = sanitized_env(context)
    leftovers = [name for name in CREDENTIAL_ENV_VARS if name in env]
    if leftovers:
        context.violations.append("凭据：测试阶段环境仍带 " + "、".join(sorted(leftovers)))

    # 4) 私有卷隔离：必须是一次性临时目录，且不在仓库内。
    private = context.private_dir.resolve()
    if not private.exists() or ROOT in private.parents or private == ROOT:
        context.violations.append(f"私有卷未隔离：{private}")

    # 5) 通过标准不得含指标阈值。
    if set(PASS_RULES) != {"executed", "no_new_failures", "no_hard_violations"}:
        context.violations.append("通过标准被改动：只允许「已执行 / 无新增失败 / 无硬性违规」")

    context.checks.append(
        Check(
            "policy",
            "policy",
            "failed" if context.violations else "passed",
            f"硬性违规 {len(context.violations)} 项",
            pass_rule="no_hard_violations",
        )
    )


# --------------------------------------------------------------------------- 阶段：浏览器回归（#52）


def stage_browser(context: Context) -> None:
    """用 Playwright 驱动真实页面跑 #52 的两款背包交付流程。

    只在显式传入 ``--browser`` 时执行；默认阶段列表与默认结论保持不变，
    #54 既有基线不受影响。浏览器回归自带隔离库、隔离私有卷与零外发断言。
    """
    script = SCRIPTS_DIR / "browser_regression.py"
    if not script.exists():
        context.checks.append(
            Check("browser", "browser", "not_run", "缺少 scripts/browser_regression.py")
        )
        return
    code, output = run_command(
        [sys.executable, str(script), "--runs", "1", "--json", str(context.log_dir / "browser.json")],
        env=sanitized_env(context),
        log_path=context.log_dir / "browser.log",
    )
    detail = redact(output[-600:])
    if code == 0:
        context.checks.append(
            Check("browser", "browser", "passed", "浏览器回归全部断言成立（本地校验）")
        )
        return
    if code == 2:
        context.checks.append(Check("browser", "browser", "not_run", detail))
        return
    context.checks.append(Check("browser", "browser", "failed", detail))
    context.new_failures.append("browser：#52 浏览器回归存在未成立的业务断言")


# --------------------------------------------------------------------------- 报告


def load_baseline(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def write_baseline(context: Context, path: Path) -> bool:
    """用本次实跑结果重写已知基线清单。存在违规或必要阶段未跑时拒绝。"""
    if context.violations:
        print("存在硬性违规，拒绝写基线清单", file=sys.stderr)
        return False
    missing = [stage for stage in ("pytest", "types-frontend") if stage not in context.stages]
    if missing:
        print(f"--write-baseline 至少要跑 pytest 与 types-frontend，缺少：{missing}", file=sys.stderr)
        return False
    payload = {
        "schema": 1,
        "generated_by": "scripts/offline_ci.py --write-baseline"
        f"（或 {WRITE_BASELINE_ENV}=1）",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": _git_commit(),
        "pytest": {
            "command": "uv run --no-sync pytest -q -p no:randomly tests",
            "collected": context.collected_total,
            "summary": context.pytest_summary,
            "known_failures": context.pytest_failed_nodes,
        },
        "web_typecheck": {
            "command": "pnpm --filter @listai/web run typecheck",
            "known_errors": context.typecheck_errors,
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"已写入基线清单：{path}", file=sys.stderr)
    return True


def write_baseline_from_logs(log_dir: Path, path: Path) -> bool:
    """从**上一次实跑**留下的日志目录重建已知基线清单。

    清单里的每一条名字都来自真实运行输出，不是手写猜测。缺少日志、缺少网络守卫报告、
    或上一次运行不满足零外发时一律拒绝。
    """
    pytest_log = log_dir / "pytest.log"
    collect_log = log_dir / "collect-1.log"
    typecheck_log = log_dir / "types-frontend.log"
    netguard_log = log_dir / "netguard.json"
    for required in (pytest_log, collect_log, typecheck_log, netguard_log):
        if not required.exists():
            print(f"日志目录不完整，缺少 {required.name}：{log_dir}", file=sys.stderr)
            return False
    try:
        guard = json.loads(netguard_log.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print("网络守卫报告不是合法 JSON，拒绝据此写基线", file=sys.stderr)
        return False
    if not guard.get("installed") or int(guard.get("blocked_attempts", 0)):
        print("上一次运行不满足零外发，拒绝据此写基线", file=sys.stderr)
        return False

    pytest_text = pytest_log.read_text(encoding="utf-8")
    nodes = sorted(
        {
            match.group(2)
            for match in (NODE_LINE_RE.match(line) for line in pytest_text.splitlines())
            if match
        }
    )
    collected = len(
        [
            match
            for match in (
                COLLECT_LINE_RE.match(line.strip())
                for line in collect_log.read_text(encoding="utf-8").splitlines()
            )
            if match
        ]
    )
    tail = "\n".join([line for line in pytest_text.splitlines() if line.strip()][-6:])
    summary: dict[str, int] = {}
    for label, pattern in (
        ("passed", r"(\d+) passed"),
        ("failed", r"(\d+) failed"),
        ("errors", r"(\d+) error"),
        ("skipped", r"(\d+) skipped"),
    ):
        found = re.search(pattern, tail)
        if found:
            summary[label] = int(found.group(1))
    if not collected or not summary:
        print("上一次运行的收集数或汇总缺失，拒绝据此写基线", file=sys.stderr)
        return False

    typecheck_errors = sorted(
        {
            f"{match.group(1)}: {match.group(2)}"
            for match in (
                TYPECHECK_ERROR_RE.match(line.strip())
                for line in typecheck_log.read_text(encoding="utf-8").splitlines()
            )
            if match
        }
    )

    payload = {
        "schema": 1,
        "generated_by": "scripts/offline_ci.py --write-baseline-from <日志目录>",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": _git_commit(),
        "pytest": {
            "command": "uv run --no-sync pytest -q -p no:randomly -p offline_ci_netguard tests",
            "collected": collected,
            "summary": summary,
            "known_failures": nodes,
        },
        "web_typecheck": {
            "command": "pnpm --filter @listai/web run typecheck",
            "known_errors": typecheck_errors,
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"已写入基线清单：{path}（pytest {len(nodes)} 条、类型检查 {len(typecheck_errors)} 条）")
    return True


def _git_commit() -> str:
    code, output = run_command(["git", "rev-parse", "HEAD"], timeout=60)
    return output.strip() if code == 0 else "unknown"


def report(context: Context) -> int:
    out = sys.stdout
    write = lambda text="": out.write(text + "\n")  # noqa: E731 - 报告输出用短别名

    write("=" * 78)
    write("ListAI 离线检查与业务回归（本地校验 · 离线回放）")
    write("=" * 78)
    write(f"提交      : {_git_commit()}")
    write(f"日志目录  : {context.log_dir}")
    write(f"私有卷    : {context.private_dir}")
    write(f"基线清单  : {BASELINE_PATH.relative_to(ROOT)}"
          + ("" if context.baseline else "（缺失：所有失败按新增处理）"))
    write("")

    write("-- 检查结果 " + "-" * 60)
    for check in context.checks:
        label = STAGE_LABELS.get(check.key, CATEGORY_LABELS.get(check.category, check.key))
        write(f"  [{check.status:>8}] {label}：{redact(check.detail)}")
    write("")

    for note in context.notes:
        write(f"  · {redact(note)}")
    if context.notes:
        write("")

    write(f"-- 新增失败（{len(context.new_failures)}）必须修复 " + "-" * 40)
    if context.new_failures:
        for item in context.new_failures:
            write(f"  ! {redact(item)}")
    else:
        write("  （无）")
    write("")

    write(f"-- 已知基线失败（{len(context.known_failures)}）如实列出，不计为通过 " + "-" * 20)
    if context.known_failures:
        for item in context.known_failures:
            write(f"  - {redact(item)}")
    else:
        write("  （无）")
    write("")

    write(f"-- 硬性违规（{len(context.violations)}） " + "-" * 52)
    if context.violations:
        for item in context.violations:
            write(f"  ! {redact(item)}")
    else:
        write("  （无）")
    write("")

    write(f"-- 未测 / 未跑（{len(context.untested)}） " + "-" * 48)
    for item in context.untested:
        write(f"  ? {redact(item)}")
    if not context.untested:
        write("  （无）")
    write("")

    not_run = [check for check in context.checks if check.status in {"not_run", "untested"}]
    write("-- 结论 " + "-" * 68)
    write("  通过标准：必要检查已执行 + 无新增失败 + 无硬性违规 + 无未跑（不含任何评测指标阈值）")
    if context.violations:
        code = EXIT_VIOLATION
        write("  结果：存在硬性违规 → 非成功")
    elif not_run:
        code = EXIT_NOT_RUN
        write(f"  结果：{len(not_run)} 项必要检查未跑/未测 → 非成功")
    elif context.new_failures:
        code = EXIT_NEW_FAILURE
        write(f"  结果：{len(context.new_failures)} 项新增失败 → 非成功")
    elif context.known_failures:
        code = EXIT_KNOWN_BASELINE
        write(
            f"  结果：无新增失败，但存在 {len(context.known_failures)} 项已知基线失败 → 非成功"
            "（基线失败不算通过）"
        )
    else:
        code = EXIT_OK
        write("  结果：全部必要检查通过 → 成功（本地校验，未接入任何真实店铺或外部服务）")
    write(f"  退出码：{code}")
    write("=" * 78)
    return code


# --------------------------------------------------------------------------- 入口


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="ListAI 离线检查与业务回归入口（与 CI 定义跑同一套检查）"
    )
    parser.add_argument(
        "--only",
        default="",
        help="只跑这些阶段（逗号分隔）：" + "、".join(STAGES) + "；其余阶段记为「未跑」并返回非成功",
    )
    parser.add_argument(
        "--inject-failure",
        action="store_true",
        help="额外加载一条故意失败的测试夹具，用于核对失败定位与退出状态",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="额外跑 #52 浏览器回归（Playwright 驱动真实页面；默认阶段列表不含它）",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help=(
            "用本次实跑结果重写 scripts/offline_ci_baseline.json（存在硬性违规时拒绝）；"
            f"等价于把环境变量 {WRITE_BASELINE_ENV} 置 1"
        ),
    )
    parser.add_argument(
        "--write-baseline-from",
        default="",
        help=(
            "从上一次实跑留下的日志目录重建已知基线清单（不重跑检查）；"
            "缺少日志或上一次运行不满足零外发时拒绝"
        ),
    )
    parser.add_argument(
        "--project",
        default="",
        help="空库迁移用的 Compose 项目名（默认每次运行生成唯一名字）",
    )
    parser.add_argument(
        "--baseline",
        default=str(BASELINE_PATH),
        help="已知基线清单路径（读取用；--write-baseline 时也是写入目标）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if os.environ.get(WRITE_BASELINE_ENV) == "1":
        args.write_baseline = True
    if args.write_baseline_from:
        ok = write_baseline_from_logs(Path(args.write_baseline_from), Path(args.baseline))
        return EXIT_OK if ok else EXIT_INTERNAL
    if args.only:
        stages = tuple(item.strip() for item in args.only.split(",") if item.strip())
        unknown = [item for item in stages if item not in STAGES]
        if unknown:
            print(f"未知阶段：{unknown}；可选：{list(STAGES)}", file=sys.stderr)
            return EXIT_INTERNAL
    else:
        stages = STAGES

    log_dir = Path(tempfile.mkdtemp(prefix="listai-offline-ci-"))
    private_dir = Path(tempfile.mkdtemp(prefix="listai-private-"))
    context = Context(
        stages=stages,
        inject_failure=args.inject_failure,
        write_baseline=args.write_baseline,
        log_dir=log_dir,
        private_dir=private_dir,
        baseline=load_baseline(Path(args.baseline)),
        compose_project=args.project or f"listai-offline-ci-{uuid.uuid4().hex[:8]}",
    )

    try:
        if not args.browser:
            context.untested.append(
                "浏览器端到端回归：未测（本轮不含浏览器自动化；前端只做编译与类型检查）"
            )
        context.untested.append(
            "真实模型调用、真实店铺、云对象存储、公开图链与平台发布：未测（默认回放，全程模拟）"
        )
        for stage in STAGES:
            if stage not in stages:
                context.checks.append(
                    Check(stage, stage, "not_run", "未纳入本次 --only 范围")
                )
                if stage == "pytest":
                    for category in PYTEST_CATEGORIES:
                        context.checks.append(
                            Check(
                                f"pytest:{category}",
                                category,
                                "not_run",
                                "未纳入本次 --only 范围",
                            )
                        )
                continue
            if stage == "static-backend":
                stage_static_backend(context)
            elif stage == "static-frontend":
                stage_static_frontend(context)
            elif stage == "types-frontend":
                stage_types_frontend(context)
            elif stage == "pytest":
                stage_pytest(context)
            elif stage == "migration":
                stage_migration(context)
            elif stage == "policy":
                stage_policy(context)

        if args.browser:
            stage_browser(context)

        if args.write_baseline and not write_baseline(context, Path(args.baseline)):
            return EXIT_INTERNAL
        code = report(context)
    finally:
        shutil.rmtree(private_dir, ignore_errors=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
