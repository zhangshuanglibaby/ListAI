"""独立 Worker 进程：领取任务、在锁外执行档案检查并回报状态（任务 20）。

- 任务必须由独立进程执行：入队请求只写记录，不在本进程内完成检查；
- 领取使用短事务行锁并跳过已锁任务，领取后立即提交；检查在锁外进行；
- 执行期间维护心跳（5 秒）与租约（30 秒）；失去租约时不再写回业务结果；
- 结果写回要求任务仍在运行、领取代次匹配、输入修订未变且任务未被取消；
  被拒的结果只留作诊断。
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from typing import Any

from . import products, tasks
from .profile_check import run_profile_check

LOGGER = logging.getLogger("listai.worker")

POLL_INTERVAL_SECONDS = float(os.environ.get("LISTAI_WORKER_POLL_SECONDS", "1"))
IDLE_BACKOFF_SECONDS = float(os.environ.get("LISTAI_WORKER_IDLE_SECONDS", "2"))
WORKER_ID_ENV = "LISTAI_WORKER_ID"


def worker_owner() -> str:
    """当前执行者标识；同一进程内保持稳定，用于租约与写回校验。"""
    configured = (os.environ.get(WORKER_ID_ENV) or "").strip()
    if configured:
        return configured
    return f"worker-{uuid.uuid4().hex[:12]}"


def _heartbeat_loop(
    task_id: str,
    owner: str,
    generation: int,
    stop: threading.Event,
    lost: threading.Event,
) -> None:
    """按心跳间隔续租；续租失败说明已不是当前执行者。"""
    while not stop.wait(tasks.HEARTBEAT_SECONDS):
        try:
            renewed = tasks.heartbeat(task_id, owner, generation)
        except tasks.TaskStoreError:
            LOGGER.warning("heartbeat skipped: task storage unavailable")
            continue
        if not renewed:
            lost.set()
            LOGGER.info("lease lost (task=%s)", task_id)
            return


def _technical_retryable(attempt: int, max_attempts: int) -> bool:
    """技术故障在预算内保持可重试：最多额外重试 2 次，共 3 次尝试。"""
    return int(attempt) < int(max_attempts)


def process_claimed(claimed: tasks.ClaimedTask) -> None:
    """执行一次已领取的任务；写回被拒时只记录诊断。"""
    task = claimed.task
    owner = claimed.owner
    generation = int(task.execution_generation)

    stop = threading.Event()
    lost = threading.Event()
    heartbeat_thread = threading.Thread(
        target=_heartbeat_loop,
        args=(task.task_id, owner, generation, stop, lost),
        name=f"heartbeat-{task.task_id}",
        daemon=True,
    )
    heartbeat_thread.start()

    written = False
    try:
        product = products.get_product(task.scope_id, task.product_id)
        if product is None:
            # 商品不可读时不写入任何业务结果，只把任务收尾为失败
            written = tasks.abandon_task(
                task.task_id, owner, generation, tasks.FAILURE_PRODUCT_MISSING
            )
        elif int(product.revision) != int(task.input_revision):
            # 输入修订已变：结果作废，不得写回当前业务状态
            written = tasks.abandon_task(
                task.task_id, owner, generation, tasks.FAILURE_INPUT_CHANGED
            )
        else:
            result: dict[str, Any] = run_profile_check(product.to_payload())
            written = tasks.complete_task(task.task_id, owner, generation, result)
    except (products.ProductStoreError, tasks.TaskStoreError):
        LOGGER.warning(
            "task execution failed: storage unavailable (task=%s)", task.task_id
        )
        try:
            written = tasks.fail_task(
                task.task_id,
                owner,
                generation,
                tasks.FAILURE_TECHNICAL,
                _technical_retryable(task.attempt, task.max_attempts),
            )
        except tasks.TaskStoreError:
            written = False
    except Exception:  # noqa: BLE001 - 任何未预期故障都按技术故障处理
        LOGGER.error(
            "task execution failed: unexpected error (task=%s)", task.task_id
        )
        try:
            written = tasks.fail_task(
                task.task_id,
                owner,
                generation,
                tasks.FAILURE_TECHNICAL,
                _technical_retryable(task.attempt, task.max_attempts),
            )
        except tasks.TaskStoreError:
            written = False
    finally:
        stop.set()
        heartbeat_thread.join(timeout=tasks.HEARTBEAT_SECONDS + 1)

    if not written:
        # 迟到、被取消或已不是当前执行者：只留诊断，不推进业务状态
        try:
            tasks.record_diagnostic(
                task.task_id,
                task.trace_id,
                "result_rejected",
                {
                    "reason": "not_current_executor",
                    "lease_lost": bool(lost.is_set()),
                    "generation": generation,
                },
            )
        except tasks.TaskStoreError:
            LOGGER.warning("diagnostic write skipped: task storage unavailable")
        LOGGER.info("result rejected (task=%s)", task.task_id)
        return

    LOGGER.info("result committed (task=%s)", task.task_id)


def run_once(owner: str) -> bool:
    """回收过期任务并尝试领取一条；有任务被领取时返回 True。"""
    try:
        tasks.reap_expired()
    except tasks.TaskStoreError:
        LOGGER.warning("expired task reaping skipped: task storage unavailable")
        return False
    try:
        claimed = tasks.claim_task(owner)
    except tasks.TaskStoreError:
        LOGGER.warning("claim skipped: task storage unavailable")
        return False
    if claimed is None:
        return False
    process_claimed(claimed)
    return True


def run_forever() -> None:
    """持续领取任务；数据库不可用时按间隔重试，不退出进程。"""
    owner = worker_owner()
    LOGGER.info("worker started")
    while True:
        try:
            worked = run_once(owner)
        except Exception:  # noqa: BLE001 - 循环必须继续，避免单次故障终止进程
            LOGGER.error("worker iteration failed: unexpected error")
            worked = False
        if not worked:
            time.sleep(IDLE_BACKOFF_SECONDS)
        else:
            time.sleep(POLL_INTERVAL_SECONDS)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    run_forever()


if __name__ == "__main__":
    main()
