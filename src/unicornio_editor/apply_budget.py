"""Cooperative stop points for the supervised V1 writer only."""

from contextvars import ContextVar
from dataclasses import dataclass
import time


class ApplyDeferred(Exception):
    """The writer did not enter the next phase; this is not a quality failure."""

    def __init__(self, phase: str, *, observation: dict | None = None) -> None:
        super().__init__(phase)
        self.phase = phase
        self.observation = observation


@dataclass(frozen=True)
class ApplyBudget:
    batch_deadline: float
    http_timeout: float
    has_sibling: bool = False

    def require(self, phase: str, *, requests: int = 1) -> None:
        # Leave time for the caller to finish the receipt and release its lock.
        remaining = self.batch_deadline - time.monotonic()
        required = 5 + requests * self.http_timeout
        if remaining <= required:
            raise ApplyDeferred(phase, observation=self.observation(remaining, required, "writer_phase"))

    def media_timeout(self, timeout: float, phase: str, *, calls: int = 1) -> float:
        time_left = self.media_deadline() - time.monotonic()
        if time_left <= 0:
            raise ApplyDeferred(phase, observation=self.observation(time_left, 0, "media_window"))
        return min(timeout, time_left / calls)

    def media_deadline(self) -> float:
        # Leave slack beyond the strict next-phase guard, and reserve for
        # staged write/readback (four requests). A sibling keeps an extra
        # request worth of margin. The later phase guards remain authoritative.
        reserve = 10 + self.http_timeout * (5 if self.has_sibling else 4)
        return self.batch_deadline - reserve

    def observation(self, remaining: float, required: float, kind: str) -> dict:
        return {
            "kind": kind, "remaining_ms": round(remaining * 1000),
            "required_ms": round(required * 1000),
            "http_timeout_ms": round(self.http_timeout * 1000),
        }

    def media_observation(self) -> dict:
        return self.observation(self.media_deadline() - time.monotonic(), 0, "media_window")


current_apply_budget: ContextVar[ApplyBudget | None] = ContextVar(
    "current_apply_budget", default=None,
)
