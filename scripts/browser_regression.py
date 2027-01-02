#!/usr/bin/env python3
"""ListAI 浏览器回归入口 —— 用 Playwright 驱动真实页面跑完两款背包的交付流程。

    uv run --no-sync python scripts/browser_regression.py              # 跑一轮
    uv run --no-sync python scripts/browser_regression.py --runs 2     # 连续两轮干净环境
    uv run --no-sync python scripts/browser_regression.py --recon      # 只登录并导出页面结构（调试用）
    uv run --no-sync python scripts/browser_regression.py --keep-stack # 结束后保留栈（调试用）

覆盖的验收（issue #52）：

  AC1  隔离数据库 / 隔离私有目录 / 回放 / 阻止外部请求；只用可见文本、交互与下载内容判定。
  AC2  A 款有重量争议且缺一个售价；修正前的夸大声明被拒；旧预检失效后重新审批；确认无图。
  AC3  B 的文件里没有 A；随后 A 的文件五条规格、同一个 handle、金额正确、带草稿标志；
       失败步骤被记录，但**不落盘任何截图**，记录里**不含凭据明文**。
  AC4  连续在干净环境执行两次，结果可重现、零外部请求、上一轮的演示文件与会话不影响下一轮。

硬约束：

  * Shopify 全程模拟 —— 只用本地私有文件与无图草稿 CSV，不接入任何真实店铺、
    云对象存储、公开图链或平台发布；成功文案必须是「本地校验」。
  * 默认回放 —— 不调用任何付费模型，不发起任何真实外发。
  * 浏览器侧：Playwright 拦截**全部**请求，只放行本机页面来源，其余一律中止并计数，
    结束时断言「外部请求尝试数 == 0 且被放行的外部请求 == 0」。
  * 容器侧：db 与 api 留在 ``internal: true`` 的网络里（``docker network inspect`` 实测），
    结构性无法外发；只有 web 额外接一个桥接网络，用来把页面发布到 127.0.0.1 的一次性端口。
  * 每次运行用**全新**的 Compose 项目名（``listai-browser-<8hex>``），容器、命名卷与
    镜像标签都属于本次运行；结束时只拆自己建的东西。
  * admin 凭据在进程内生成、只经环境变量传给容器与驱动脚本，**从不写入日志、报告或磁盘**。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
DRIVER_DIR = SCRIPTS_DIR / "browser_regression"
DRIVER = DRIVER_DIR / "driver.mjs"
OVERRIDE = DRIVER_DIR / "compose.browser.yaml"

# 复用 #54 的网络守卫（不另写一套）：装上之后，本编排进程自身的任何非回环连接
# 与域名解析都会在系统调用之前被拒绝，并逐条计数；结束时断言计数为 0。
# 浏览器进程与容器不在本进程内，由驱动侧的路由拦截与 internal 网络各自覆盖。
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import offline_ci_netguard  # noqa: E402 - 需要先把 scripts/ 放进 sys.path

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_RUN = 2
EXIT_INTERNAL = 9

PBKDF2_ITERATIONS = 600_000

#: 与 #54 一致：驱动阶段必须清空的环境变量（付费模型凭据、实测授权、外发授权等）。
CREDENTIAL_ENV_VARS = (
    "LISTAI_ARK_API_KEY",
    "LISTAI_ARK_BASE_URL",
    "LISTAI_ARK_MODEL",
    "LISTAI_ASSISTANT_MODEL",
    "LISTAI_ASSISTANT_LIVE_AUTHORIZED",
    "LISTAI_MODEL_LIVE_SCOPE",
    "LISTAI_MODEL_LIVE_BUDGET_CALLS",
    "LISTAI_MODEL_API_KEY",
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
    "SHOPIFY_ACCESS_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "AZURE_CLIENT_SECRET",
)

_SECRET_KEY_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:PASSWORD|SECRET|TOKEN|API_KEY|APIKEY|CREDENTIAL|SALT|HASH|COOKIE)"
    r"[A-Za-z0-9_]*)(\s*[:=]\s*)([^\s,;\"']+)"
)
_URL_CRED_RE = re.compile(r"(?i)\b(postgres(?:ql)?|mysql|mongodb|redis|amqp)://[^\s\"']+")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")
_HOME_RE = re.compile(r"/Users/[^/\s\"']+")


def redact(text: str) -> str:
    """把输出里的凭据、连接串与本机用户路径换成占位符。"""
    if not text:
        return text
    text = _SECRET_KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)
    text = _URL_CRED_RE.sub(lambda m: f"{m.group(1)}://[redacted]", text)
    text = _SK_RE.sub("[redacted]", text)
    text = _JWT_RE.sub("[redacted]", text)
    text = _HOME_RE.sub("~", text)
    return text


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _run(command: list[str], *, env: dict[str, str], timeout: int = 900) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            command,
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        return 127, f"命令不存在: {exc}\n"
    except subprocess.TimeoutExpired:
        return 124, f"命令超时（{timeout}s）: {' '.join(command)}\n"
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


def _compose(project: str, env: dict[str, str], *args: str, timeout: int = 900) -> tuple[int, str]:
    return _run(
        [
            "docker",
            "compose",
            "-p",
            project,
            "-f",
            str(ROOT / "compose.yaml"),
            "-f",
            str(OVERRIDE),
            *args,
        ],
        env=env,
        timeout=timeout,
    )


def _http(url: str, timeout: float = 5.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - 仅回环
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001 - 探活阶段要区分「还没起来」与「别的错」
        return 0, f"{type(exc).__name__}: {exc}"


def _derive_password_hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS
    ).hex()


def _diagnose(project: str, env: dict[str, str]) -> str:
    """失败时把容器状态与尾部日志并进步骤详情（已脱敏）。"""
    parts: list[str] = []
    for args in (("ps",), ("logs", "--no-color", "--tail", "40", "api", "web")):
        code, output = _compose(project, env, *args, timeout=120)
        parts.append(f"$ docker compose {' '.join(args)} (exit={code})\n{output[-2500:]}")
    return redact("\n".join(parts))


CONTENT_TYPES_PART = "[Content_Types].xml"

#: API 进程自己在启动时把内置夹具字节写到这个容器内路径（见 compose.browser.yaml）。
FIXTURE_DUMP_PATH = "/tmp/listai-browser-fixtures/fixtures.json"


def ensure_xlsx_content_types(data: bytes) -> bytes:
    """给演示报价表补上 ``[Content_Types].xml``，让上传接口的内容探测能通过。

    ``demo_samples.build_xlsx`` 只写 ``xl/workbook.xml``、``xl/_rels/workbook.xml.rels``
    与工作表部件，**不写** ``[Content_Types].xml``；而 ``assets._looks_like_xlsx`` 要求
    必须有该部件，因此内置演示报价表走不通 ``POST /api/v1/assets``（返回
    ASSET_FORMAT_REJECTED），只能走服务端演示装载。

    这里只**追加**一个内容类型声明部件：工作簿部件、工作表部件与单元格内容逐字不变，
    ``mapping.parse_workbook`` 读到的表头与数据行完全一致。
    """
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        if CONTENT_TYPES_PART in names:
            return data
        parts = [(info.filename, archive.read(info.filename)) for info in archive.infolist()]

    overrides = "".join(
        f'<Override PartName="/{name}" ContentType="application/vnd.openxmlformats-'
        'officedocument.spreadsheetml.worksheet+xml"/>'
        for name, _ in parts
        if name.startswith("xl/worksheets/") and name.endswith(".xml")
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.spreadsheetml.sheet.main+xml"/>'
        f"{overrides}"
        "</Types>"
    ).encode("utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(CONTENT_TYPES_PART, content_types)
        for name, payload in parts:
            archive.writestr(name, payload)
    return buffer.getvalue()


def extract_fixtures(project: str, env: dict[str, str], target: Path) -> tuple[bool, str]:
    """把 API 进程自己导出的内置回放夹具与演示样例字节复制到宿主机一次性目录。

    字节**必须**由 API 进程自己导出：内置夹具的 XLSX 由 ``zipfile.ZipFile.writestr``
    生成，字符串条目名会把当前时间写进 ``ZipInfo.date_time``，因此**不可跨进程复现**。
    若改用 ``docker compose exec`` 起新进程重建，上传的报价表摘要就会与回放证据的
    ``source_digest`` 不同，表格来源的候选会被整组判成 EVIDENCE_NOT_IN_SCOPE。
    """
    dump = target / "fixtures.json"
    code, output = _compose(
        project, env, "cp", f"api:{FIXTURE_DUMP_PATH}", str(dump), timeout=300
    )
    if code != 0 or not dump.exists():
        return False, redact(output[-800:]) or "容器里没有夹具导出文件"
    try:
        payload = json.loads(dump.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"夹具导出文件不可读：{type(exc).__name__}"
    dump.unlink(missing_ok=True)
    if not payload:
        return False, "容器没有返回夹具字节"
    import base64

    for group in ("samples", "demo"):
        for key, items in payload.get(group, {}).items():
            directory = target / group / key
            directory.mkdir(parents=True, exist_ok=True)
            for item in items:
                raw = base64.b64decode(item["b64"])
                if group == "demo" and item["name"].endswith(".xlsx"):
                    raw = ensure_xlsx_content_types(raw)
                (directory / item["name"]).write_bytes(raw)
    return True, ""


def preflight() -> list[str]:
    problems: list[str] = []
    if shutil.which("docker") is None:
        problems.append("本机找不到 docker")
    if shutil.which("node") is None:
        problems.append("本机找不到 node")
    if not (ROOT / "node_modules" / "playwright").exists():
        problems.append("根目录没有安装 playwright（先跑 `npm install --no-package-lock`）")
    if not DRIVER.exists():
        problems.append(f"驱动脚本缺失：{DRIVER.relative_to(ROOT)}")
    return problems


def run_once(index: int, *, recon: bool, keep_stack: bool, verbose: bool) -> dict:
    """在**全新**的干净环境里跑一轮，返回结构化结果。"""
    project = f"listai-browser-{uuid.uuid4().hex[:8]}"
    web_port = _free_port()
    password = "br-" + secrets.token_urlsafe(24)
    salt = secrets.token_hex(16)
    base_url = f"http://127.0.0.1:{web_port}"

    env = dict(os.environ)
    for name in CREDENTIAL_ENV_VARS:
        env.pop(name, None)
    env["PYTHONHASHSEED"] = "0"
    env["LISTAI_BROWSER_WEB_PORT"] = str(web_port)
    env["LISTAI_ADMIN_USERNAME"] = "admin"
    env["LISTAI_ADMIN_PASSWORD_SALT"] = salt
    env["LISTAI_ADMIN_PASSWORD_HASH"] = _derive_password_hash(password, salt)
    env["LISTAI_ALLOWED_ORIGIN"] = f"{base_url},http://localhost:{web_port}"

    steps: list[dict[str, str]] = []
    fixture_dir: Path | None = None
    result: dict = {
        "run_index": index,
        "project": project,
        "web_port": web_port,
        "steps": steps,
        "ok": False,
    }

    def step(name: str, ok: bool, detail: str = "") -> None:
        steps.append({"name": name, "status": "passed" if ok else "failed", "detail": detail})
        if verbose or not ok:
            print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)

    try:
        code, output = _compose(project, env, "build", "api", "web", timeout=1800)
        step("构建 api / web 镜像", code == 0, redact(output[-400:]) if code else "")
        if code:
            return result

        code, output = _compose(project, env, "up", "-d", "db", "api", "web", timeout=900)
        step("启动 db / api / web", code == 0, redact(output[-400:]) if code else "")
        if code:
            return result

        ready = False
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            code, output = _compose(
                project,
                env,
                "exec",
                "-T",
                "db",
                "psql",
                "-U",
                "listai",
                "-d",
                "listai",
                "-Atc",
                "SELECT count(*) FROM pg_extension WHERE extname = 'vector'",
                timeout=60,
            )
            # 初始化脚本建好 vector 扩展之前 pg_isready 已经返回成功；必须等到扩展就绪。
            if code == 0 and output.strip().splitlines()[-1:] == ["1"]:
                ready = True
                break
            time.sleep(2.0)
        step("等待 db 与 vector 扩展就绪", ready)
        if not ready:
            return result

        code, output = _compose(
            project,
            env,
            "run",
            "--rm",
            "--no-deps",
            "api",
            "sh",
            "-lc",
            "cd /app && alembic upgrade head",
            timeout=900,
        )
        step("空库 alembic upgrade head", code == 0, redact(output[-400:]) if code else "")
        if code:
            return result

        healthy = False
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            status, body = _http(f"{base_url}/api/v1/health")
            if status == 200 and '"ok"' in body:
                healthy = True
                break
            time.sleep(2.0)
        step("经 web 代理探活 /api/v1/health", healthy, "" if healthy else _diagnose(project, env))
        if not healthy:
            return result

        fixture_dir = Path(tempfile.mkdtemp(prefix="listai-browser-fixtures-"))
        ok, detail = extract_fixtures(project, env, fixture_dir)
        step("从容器取回内置回放夹具与演示样例字节", ok, detail)
        if not ok:
            return result

        code, output = _run(
            [
                "docker",
                "network",
                "inspect",
                f"{project}_default",
                "--format",
                "{{.Internal}}",
            ],
            env=env,
            timeout=120,
        )
        internal = code == 0 and output.strip().splitlines()[-1:] == ["true"]
        step("容器默认网络是 internal（结构性零外发）", internal, redact(output[-200:]))

        driver_env = dict(env)
        driver_env["LISTAI_BROWSER_BASE_URL"] = base_url
        driver_env["LISTAI_BROWSER_ADMIN_USER"] = "admin"
        driver_env["LISTAI_BROWSER_ADMIN_PASSWORD"] = password
        driver_env["LISTAI_BROWSER_MODE"] = "recon" if recon else "flow"
        driver_env["LISTAI_BROWSER_RUN_INDEX"] = str(index)
        driver_env["LISTAI_BROWSER_FIXTURE_DIR"] = str(fixture_dir)
        code, output = _run(["node", str(DRIVER)], env=driver_env, timeout=1800)
        report: dict = {}
        marker = "LISTAI_BROWSER_REPORT_JSON:"
        for line in output.splitlines():
            if line.startswith(marker):
                report = json.loads(line[len(marker) :])
        step(
            "Playwright 驱动真实页面完成流程",
            code == 0 and bool(report),
            redact(output[-600:]) if (code or not report) else "",
        )
        result["driver_exit_code"] = code
        result["report"] = report
        if not report:
            return result

        result["external_requests"] = report.get("external_requests", -1)
        result["external_blocked"] = report.get("external_blocked", -1)
        result["assertions"] = report.get("assertions", [])
        result["failed_steps"] = report.get("failed_steps", [])
        result["digest"] = report.get("digest", "")
        result["artifacts"] = report.get("artifacts", {})

        step("零外部请求（浏览器侧计数为 0）", report.get("external_requests") == 0)
        step("零被拦外部请求（没有任何越界尝试）", report.get("external_blocked") == 0)
        blocked = offline_ci_netguard.blocked_attempts()
        result["netguard_blocked"] = len(blocked)
        step(
            "零外部请求（编排进程复用 #54 网络守卫，拦截计数为 0）",
            not blocked,
            "；".join(f"{item['kind']}→{item['target']}" for item in blocked)[:300],
        )
        failed = [item for item in report.get("assertions", []) if not item.get("ok")]
        step("全部业务断言成立", not failed, "；".join(item.get("name", "?") for item in failed)[:400])
        result["ok"] = (
            code == 0
            and report.get("external_requests") == 0
            and report.get("external_blocked") == 0
            and not blocked
            and not failed
        )
        return result
    finally:
        if fixture_dir is not None:
            shutil.rmtree(fixture_dir, ignore_errors=True)
        if not keep_stack:
            _compose(project, env, "down", "-v", "--remove-orphans", timeout=600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ListAI 浏览器回归（Playwright 驱动真实页面）")
    parser.add_argument("--runs", type=int, default=1, help="连续执行的轮数（每轮都是全新干净环境）")
    parser.add_argument("--recon", action="store_true", help="只登录并导出页面结构")
    parser.add_argument("--keep-stack", action="store_true", help="结束后保留 Compose 栈")
    parser.add_argument("--verbose", action="store_true", help="打印每一步")
    parser.add_argument("--json", dest="json_out", default="", help="把汇总写成 JSON 文件")
    args = parser.parse_args(argv)

    problems = preflight()
    if problems:
        for item in problems:
            print(f"[未跑] {item}")
        return EXIT_NOT_RUN

    offline_ci_netguard.install()

    results: list[dict] = []
    for index in range(1, args.runs + 1):
        print(f"== 第 {index} 轮（全新隔离库 / 全新私有卷 / 全新会话）==", flush=True)
        started = time.monotonic()
        results.append(run_once(index, recon=args.recon, keep_stack=args.keep_stack, verbose=args.verbose))
        print(f"   用时 {time.monotonic() - started:.1f}s", flush=True)

    summary = {
        "runs": [
            {
                "run_index": item["run_index"],
                "ok": item["ok"],
                "external_requests": item.get("external_requests"),
                "external_blocked": item.get("external_blocked"),
                "netguard_blocked": item.get("netguard_blocked"),
                "digest": item.get("digest", ""),
                "assertions": item.get("assertions", []),
                "failed_steps": item.get("failed_steps", []),
                "driver_steps": (item.get("report") or {}).get("steps", []),
                "artifacts": item.get("artifacts", {}),
            }
            for item in results
        ],
        "reproducible": len({item.get("digest", "") for item in results}) == 1
        and all(item.get("digest") for item in results),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")

    if not all(item["ok"] for item in results):
        return EXIT_FAILED
    if args.runs > 1 and not summary["reproducible"]:
        print("[失败] 两轮结果不可重现")
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - 入口层兜底
        print(f"[内部错误] {type(exc).__name__}: {redact(str(exc))}")
        raise SystemExit(EXIT_INTERNAL)
