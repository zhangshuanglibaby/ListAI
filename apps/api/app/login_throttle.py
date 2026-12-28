"""按来源限制连续登录失败。

同一来源连续失败达到上限后，窗口内的后续登录请求一律拒绝（429），
成功登录会清空该来源的失败计数。
"""

from __future__ import annotations

import time
from collections import deque
from threading import Lock

LOGIN_FAILURE_LIMIT = 5


class LoginThrottle:
    def __init__(self, limit: int = LOGIN_FAILURE_LIMIT) -> None:
        self._limit = limit
        self._failures: dict[str, deque[float]] = {}
        self._lock = Lock()

    def is_blocked(self, source: str, window_seconds: int) -> bool:
        with self._lock:
            self._prune(source, window_seconds)
            return len(self._failures.get(source, ())) >= self._limit

    def record_failure(self, source: str, window_seconds: int) -> int:
        with self._lock:
            self._prune(source, window_seconds)
            bucket = self._failures.setdefault(source, deque())
            bucket.append(time.monotonic())
            return len(bucket)

    def reset(self, source: str) -> None:
        with self._lock:
            self._failures.pop(source, None)

    def reset_all(self) -> None:
        with self._lock:
            self._failures.clear()

    def _prune(self, source: str, window_seconds: int) -> None:
        bucket = self._failures.get(source)
        if not bucket:
            return
        cutoff = time.monotonic() - max(1, int(window_seconds))
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()


login_throttle = LoginThrottle()
