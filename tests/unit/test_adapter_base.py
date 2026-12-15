"""适配器基类：限速、重试、熔断、原始留存。"""

from __future__ import annotations

import pandas as pd
import pytest

from quant_workbench.data.adapters.base import (
    AdapterError,
    CircuitBreaker,
    CircuitOpenError,
    RateLimiter,
    RawStore,
    RetryPolicy,
    call_with_policy,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_rate_limiter_enforces_min_interval():
    fake = FakeClock()
    limiter = RateLimiter(2.0, clock=fake.clock, sleep=fake.sleep)

    assert limiter.wait() == 0.0
    assert limiter.wait() == pytest.approx(2.0)
    assert fake.now == pytest.approx(2.0)


def test_retry_succeeds_after_transient_failures():
    calls = {"n": 0}
    fake = FakeClock()

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("boom")
        return "ok"

    result = call_with_policy(
        flaky, policy=RetryPolicy(attempts=3, base_delay=1.0), sleep=fake.sleep
    )

    assert result == "ok"
    assert calls["n"] == 3
    assert fake.sleeps == [1.0, 2.0]


def test_retry_exhausted_raises_adapter_error():
    def always_fail():
        raise TimeoutError("slow")

    with pytest.raises(AdapterError, match="已尝试 2 次"):
        call_with_policy(always_fail, policy=RetryPolicy(attempts=2), sleep=lambda _: None)


def test_circuit_breaker_opens_after_threshold():
    fake = FakeClock()
    breaker = CircuitBreaker(failure_threshold=2, cooldown=60.0, clock=fake.clock)

    def always_fail():
        raise RuntimeError("down")

    for _ in range(2):
        with pytest.raises(AdapterError):
            call_with_policy(always_fail, policy=RetryPolicy(attempts=1), breaker=breaker)

    with pytest.raises(CircuitOpenError):
        call_with_policy(always_fail, policy=RetryPolicy(attempts=1), breaker=breaker)

    fake.now = 61.0
    with pytest.raises(AdapterError):
        call_with_policy(always_fail, policy=RetryPolicy(attempts=1), breaker=breaker)


def test_raw_store_writes_csv(tmp_path):
    store = RawStore(tmp_path / "raw")
    frame = pd.DataFrame({"证券代码": ["600000"], "证券简称": ["浦发银行"]})

    path = store.save_frame("akshare.sh_main", frame)

    assert path.is_file()
    assert path.parent.name == "akshare.sh_main"
    assert "600000" in path.read_text(encoding="utf-8-sig")
