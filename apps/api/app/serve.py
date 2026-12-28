"""单服务启动器：API 与独立 Worker 进程同容器运行（任务 20 返工）。

compose 中只能有一个构建自 apps/api 的服务，因此 Worker 不再声明为独立服务；
但任务仍必须由独立进程执行：入队请求只写记录，检查由本启动器拉起的
`python -m app.worker` 子进程完成，API 进程内不执行任何检查。

- Worker 是独立的操作系统进程，与 API 进程各自持有自己的数据库连接；
- 子进程意外退出后按间隔重启，保证任务不会长期无人领取；
- `LISTAI_WORKER_ENABLED=0` 时不拉起子进程（仅用于需要人工控制 Worker 的场景）。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading

LOGGER = logging.getLogger("listai.serve")

WORKER_ENABLED_ENV = "LISTAI_WORKER_ENABLED"
WORKER_RESTART_SECONDS = float(os.environ.get("LISTAI_WORKER_RESTART_SECONDS", "5"))
WORKER_WATCH_SECONDS = 1.0
WORKER_STOP_TIMEOUT_SECONDS = 10.0

DISABLED_VALUES = frozenset({"0", "false", "no", "off"})


def worker_enabled() -> bool:
    """默认拉起 Worker 子进程；显式关闭时由人工启动。"""
    raw = (os.environ.get(WORKER_ENABLED_ENV) or "").strip().lower()
    return raw not in DISABLED_VALUES


def _worker_command() -> list[str]:
    return [sys.executable, "-m", "app.worker"]


def _stop_process(process: "subprocess.Popen[bytes]") -> None:
    """先请求正常退出，超时再强制结束；不留下孤儿进程。"""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=WORKER_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=WORKER_STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            LOGGER.warning("worker process did not exit after kill")


def _supervise_worker(stop: threading.Event) -> None:
    """拉起并守护 Worker 子进程；子进程退出后按间隔重启。"""
    while not stop.is_set():
        try:
            process = subprocess.Popen(_worker_command())
        except OSError:
            LOGGER.error("worker process could not be started")
            if stop.wait(WORKER_RESTART_SECONDS):
                return
            continue
        LOGGER.info("worker process started")
        while not stop.is_set() and process.poll() is None:
            stop.wait(WORKER_WATCH_SECONDS)
        if stop.is_set():
            _stop_process(process)
            return
        LOGGER.warning("worker process exited; restarting")
        if stop.wait(WORKER_RESTART_SECONDS):
            return


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    stop = threading.Event()
    supervisor: threading.Thread | None = None
    if worker_enabled():
        supervisor = threading.Thread(
            target=_supervise_worker,
            args=(stop,),
            name="worker-supervisor",
            daemon=True,
        )
        supervisor.start()
    else:
        LOGGER.info("worker process disabled by %s", WORKER_ENABLED_ENV)

    import uvicorn

    try:
        uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
    finally:
        stop.set()
        if supervisor is not None:
            supervisor.join(timeout=WORKER_STOP_TIMEOUT_SECONDS * 2)


if __name__ == "__main__":
    main()
