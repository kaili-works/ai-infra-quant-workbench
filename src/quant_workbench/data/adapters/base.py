"""适配器公共设施：限速、重试退避、熔断与原始响应留存（ADR-009）。

所有外部调用都必须经过 ``call_with_policy``，禁止裸调第三方接口。
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import pandas as pd

T = TypeVar("T")


class AdapterError(RuntimeError):
    """外部数据源调用失败。"""


class CircuitOpenError(AdapterError):
    """连续失败后熔断，避免继续触发限流。"""


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0

    def delay_for(self, attempt: int) -> float:
        return min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))


class RateLimiter:
    """保证两次调用之间的最小间隔，避免触发数据源限流。"""

    def __init__(
        self,
        min_interval: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if min_interval < 0:
            raise ValueError("min_interval 不能为负")
        self._min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._last: float | None = None
        self._lock = threading.Lock()

    def wait(self) -> float:
        with self._lock:
            now = self._clock()
            delay = 0.0
            if self._last is not None:
                delay = max(0.0, self._last + self._min_interval - now)
                if delay > 0:
                    self._sleep(delay)
            self._last = self._clock()
            return delay


class CircuitBreaker:
    """连续失败达到阈值后打开，冷却期内拒绝调用。"""

    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold 至少为 1")
        self._threshold = failure_threshold
        self._cooldown = cooldown
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if self._clock() - self._opened_at >= self._cooldown:
            self._opened_at = None
            self._failures = 0
            return False
        return True

    def before_call(self) -> None:
        if self.is_open:
            remaining = self._cooldown - (self._clock() - (self._opened_at or 0.0))
            raise CircuitOpenError(f"熔断未恢复，请等待约 {max(remaining, 0):.0f} 秒")

    def on_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def on_failure(self) -> None:
        self._failures += 1
        if self._failures >= self._threshold:
            self._opened_at = self._clock()


class NullBreaker:
    def before_call(self) -> None:
        return None

    def on_success(self) -> None:
        return None

    def on_failure(self) -> None:
        return None


class RawStore:
    """保存适配器返回的原始表格，供审计与重新清洗。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def save_frame(self, source: str, frame: pd.DataFrame) -> Path:
        directory = self.root / source
        directory.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(
            pd.util.hash_pandas_object(frame, index=True).to_numpy().tobytes()
        ).hexdigest()[:8]
        existing = next(directory.glob(f"*_{digest}.csv"), None)
        if existing is not None:
            return existing
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        path = directory / f"{stamp}_{digest}.csv"
        frame.to_csv(path, index=False, encoding="utf-8-sig")
        return path


def call_with_policy(
    func: Callable[[], T],
    *,
    policy: RetryPolicy | None = None,
    limiter: RateLimiter | None = None,
    breaker: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """按重试策略调用外部函数；失败时保留最后一次异常。"""
    active_policy = policy or RetryPolicy()
    active_breaker = breaker or NullBreaker()
    last_error: Exception | None = None

    for attempt in range(1, active_policy.attempts + 1):
        active_breaker.before_call()
        if limiter is not None:
            limiter.wait()
        try:
            result = func()
        except Exception as exc:  # noqa: BLE001 - 适配器需要统一包装
            active_breaker.on_failure()
            last_error = exc
            if attempt >= active_policy.attempts:
                break
            sleep(active_policy.delay_for(attempt))
            continue
        active_breaker.on_success()
        return result

    raise AdapterError(
        f"调用失败，已尝试 {active_policy.attempts} 次：{type(last_error).__name__}: {last_error}"
    ) from last_error
