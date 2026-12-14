import random
import time
from collections.abc import Callable
from enum import StrEnum

from llm.base import CircuitOpenError


class BreakerState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreaker:
    """Opens after N consecutive failures; after the cooldown one trial call is let through
    (half-open). Success closes it, failure re-opens it for another cooldown."""

    def __init__(self, failure_threshold: int, cooldown_seconds: float,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._trial_in_flight = False

    @property
    def state(self) -> BreakerState:
        if self._opened_at is None:
            return BreakerState.CLOSED
        if self._clock() - self._opened_at >= self._cooldown:
            return BreakerState.HALF_OPEN
        return BreakerState.OPEN

    def remaining_cooldown(self) -> float:
        if self._opened_at is None:
            return 0.0
        return max(0.0, self._cooldown - (self._clock() - self._opened_at))

    def before_call(self) -> None:
        state = self.state
        if state == BreakerState.OPEN:
            raise CircuitOpenError(f"circuit open for {self.remaining_cooldown():.0f}s more")
        if state == BreakerState.HALF_OPEN:
            if self._trial_in_flight:
                raise CircuitOpenError("circuit half-open, trial call already in flight")
            self._trial_in_flight = True

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._trial_in_flight = False

    def record_failure(self) -> None:
        self._trial_in_flight = False
        if self.state == BreakerState.HALF_OPEN:
            self._opened_at = self._clock()
            return
        self._failures += 1
        if self._failures >= self._threshold:
            self._opened_at = self._clock()


def backoff_delay(attempt: int, base: float, cap: float, rng: Callable[[], float] = random.random) -> float:
    """Exponential backoff with full jitter: uniform(0, min(cap, base * 2**attempt)).
    Jitter stops many workers that failed together from retrying in lockstep."""
    return rng() * min(cap, base * (2**attempt))
