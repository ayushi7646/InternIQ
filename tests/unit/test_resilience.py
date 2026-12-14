import pytest

from llm.base import CircuitOpenError
from llm.resilience import BreakerState, CircuitBreaker, backoff_delay


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_opens_after_threshold_consecutive_failures() -> None:
    breaker = CircuitBreaker(3, 30, Clock())
    for _ in range(2):
        breaker.before_call()
        breaker.record_failure()
    assert breaker.state == BreakerState.CLOSED
    breaker.before_call()
    breaker.record_failure()
    assert breaker.state == BreakerState.OPEN
    with pytest.raises(CircuitOpenError):
        breaker.before_call()


def test_success_resets_failure_count() -> None:
    breaker = CircuitBreaker(2, 30, Clock())
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    assert breaker.state == BreakerState.CLOSED


def test_half_open_allows_single_trial_then_closes_on_success() -> None:
    clock = Clock()
    breaker = CircuitBreaker(1, 30, clock)
    breaker.record_failure()
    clock.now = 31
    assert breaker.state == BreakerState.HALF_OPEN
    breaker.before_call()
    with pytest.raises(CircuitOpenError, match="trial"):
        breaker.before_call()
    breaker.record_success()
    assert breaker.state == BreakerState.CLOSED


def test_half_open_failure_reopens_for_full_cooldown() -> None:
    clock = Clock()
    breaker = CircuitBreaker(1, 30, clock)
    breaker.record_failure()
    clock.now = 31
    breaker.before_call()
    breaker.record_failure()
    assert breaker.state == BreakerState.OPEN
    assert breaker.remaining_cooldown() == pytest.approx(30)


def test_backoff_is_exponential_capped_and_jittered() -> None:
    assert backoff_delay(0, 1.0, 20, rng=lambda: 1.0) == 1.0
    assert backoff_delay(3, 1.0, 20, rng=lambda: 1.0) == 8.0
    assert backoff_delay(10, 1.0, 20, rng=lambda: 1.0) == 20.0
    assert backoff_delay(3, 1.0, 20, rng=lambda: 0.25) == 2.0
