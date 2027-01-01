"""离线检查用的 pytest 插件：测试阶段禁止任何非回环网络连接，并统计尝试次数。

本模块只做一件事 —— 在 pytest 会话内把「发起外部服务请求」变成**可判定的运行时状态**：

- ``socket.socket.connect`` / ``connect_ex`` / ``socket.create_connection`` /
  ``socket.getaddrinfo`` 被替换成守卫版本；
- 目标是回环地址（``127.0.0.0/8``、``::1``、``localhost``）或非 IP 地址
  （``AF_UNIX``，例如 Docker 的 ``/var/run/docker.sock``）时**原样放行**；
- 其余目标在**系统调用之前**抛 :class:`OutboundBlocked`，因此不会有任何数据包离开本机；
- 每一次被拦下的尝试都会记进 ``_attempts``，会话结束时写成 JSON 报告。

报告路径由环境变量 ``LISTAI_OFFLINE_CI_NETGUARD_REPORT`` 指定；未设置时不写文件。
报告里的 ``blocked_attempts`` 必须为 0 才算「回放零外发」。

单独运行 ``python scripts/offline_ci_netguard.py`` 会执行一次自检：确认外部地址确实被拦、
回环地址确实可用。自检不对外发任何数据包（拦截发生在 connect 之前）。
"""

from __future__ import annotations

import atexit
import ipaddress
import json
import os
import socket
import sys

REPORT_ENV = "LISTAI_OFFLINE_CI_NETGUARD_REPORT"

#: 允许直连的主机名（回环）。其余一律拦截。
ALLOWED_HOST_NAMES = frozenset({"", "localhost", "ip6-localhost"})

_attempts: list[dict[str, str]] = []
_original: dict[str, object] = {}
_installed = False
_report_written = False


class OutboundBlocked(OSError):
    """测试阶段禁止外部服务请求：连接在系统调用之前被拒绝。"""


def _host_allowed(host: object) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("utf-8", errors="replace")
    if not isinstance(host, str):
        return False
    name = host.strip().lower()
    if name in ALLOWED_HOST_NAMES:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _address_allowed(address: object) -> bool:
    # AF_UNIX 等非 IP 地址（str / bytes / None）放行；IP 地址必须是回环。
    if isinstance(address, tuple) and address:
        return _host_allowed(address[0])
    return True


def _record(kind: str, target: object) -> None:
    if isinstance(target, tuple) and target:
        shown = str(target[0])
    else:
        shown = str(target)
    _attempts.append({"kind": kind, "target": shown[:200]})


def _guard_connect(original):
    def connect(self, address, *args, **kwargs):  # noqa: ANN001 - 透传 socket 签名
        if not _address_allowed(address):
            _record("connect", address)
            raise OutboundBlocked("离线检查：测试阶段禁止外部服务请求（connect 已被拦截）")
        return original(self, address, *args, **kwargs)

    return connect


def _guard_connect_ex(original):
    def connect_ex(self, address, *args, **kwargs):  # noqa: ANN001 - 透传 socket 签名
        if not _address_allowed(address):
            _record("connect_ex", address)
            raise OutboundBlocked("离线检查：测试阶段禁止外部服务请求（connect_ex 已被拦截）")
        return original(self, address, *args, **kwargs)

    return connect_ex


def _guard_create_connection(original):
    def create_connection(address, *args, **kwargs):  # noqa: ANN001 - 透传 socket 签名
        if not _address_allowed(address):
            _record("create_connection", address)
            raise OutboundBlocked("离线检查：测试阶段禁止外部服务请求（create_connection 已被拦截）")
        return original(address, *args, **kwargs)

    return create_connection


def _guard_getaddrinfo(original):
    def getaddrinfo(host=None, port=None, *args, **kwargs):  # noqa: ANN001 - 透传 socket 签名
        if not _host_allowed(host):
            _record("getaddrinfo", host)
            raise OutboundBlocked("离线检查：测试阶段禁止外部服务请求（域名解析已被拦截）")
        return original(host, port, *args, **kwargs)

    return getaddrinfo


def install() -> None:
    """装上守卫。重复调用是幂等的。"""
    global _installed
    if _installed:
        return
    _original["connect"] = socket.socket.connect
    _original["connect_ex"] = socket.socket.connect_ex
    _original["create_connection"] = socket.create_connection
    _original["getaddrinfo"] = socket.getaddrinfo
    socket.socket.connect = _guard_connect(_original["connect"])  # type: ignore[assignment]
    socket.socket.connect_ex = _guard_connect_ex(_original["connect_ex"])  # type: ignore[assignment]
    socket.create_connection = _guard_create_connection(_original["create_connection"])  # type: ignore[assignment]
    socket.getaddrinfo = _guard_getaddrinfo(_original["getaddrinfo"])  # type: ignore[assignment]
    _installed = True
    atexit.register(write_report)


def blocked_attempts() -> list[dict[str, str]]:
    return list(_attempts)


def write_report() -> None:
    """把拦截统计写成 JSON 报告（会话结束或进程退出时写一次）。"""
    global _report_written
    if _report_written:
        return
    path = os.environ.get(REPORT_ENV, "").strip()
    if not path:
        return
    payload = {
        "installed": _installed,
        "blocked_attempts": len(_attempts),
        "attempts": _attempts[:200],
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    _report_written = True


def pytest_configure(config) -> None:  # noqa: ANN001 - pytest 钩子签名
    install()


def pytest_sessionfinish(session, exitstatus) -> None:  # noqa: ANN001 - pytest 钩子签名
    write_report()


def _selftest() -> int:
    """自检：外部目标必须被拦下，回环目标必须仍然可用。"""
    install()
    problems: list[str] = []

    def expect_blocked(label: str, call) -> None:  # noqa: ANN001 - 本地闭包
        try:
            call()
        except OutboundBlocked:
            return
        except Exception as exc:  # noqa: BLE001 - 自检要区分「拦下」与「别的错」
            problems.append(f"{label}: 期望 OutboundBlocked，实际 {type(exc).__name__}")
            return
        problems.append(f"{label}: 外部请求没有被拦截")

    # 用字面 IP，不触发任何真实域名解析；拦截发生在 connect 之前，不会有数据包外发。
    expect_blocked(
        "connect 外部地址",
        lambda: socket.create_connection(("93.184.216.34", 80), timeout=1),
    )
    expect_blocked(
        "getaddrinfo 外部域名",
        lambda: socket.getaddrinfo("example.invalid", 80),
    )

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port), timeout=2)
        client.close()
    except Exception as exc:  # noqa: BLE001 - 回环必须可用
        problems.append(f"回环连接被误拦: {type(exc).__name__}: {exc}")
    finally:
        listener.close()

    payload = {
        "installed": _installed,
        "blocked_attempts": len(_attempts),
        "problems": problems,
        "ok": not problems,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(_selftest())
