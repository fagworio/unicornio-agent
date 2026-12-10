"""Cooperative stop points for the supervised V1 writer only."""

from contextvars import ContextVar
from dataclasses import dataclass
import time


class ApplyDeferred(Exception):
    """The writer did not enter the next phase; this is not a quality failure."""

    def __init__(self, phase: str) -> None:
        super().__init__(phase)
        self.phase = phase


@dataclass(frozen=True)
class ApplyBudget:
    batch_deadline: float
    http_timeout: float
    has_sibling: bool = False

    def require(self, phase: str, *, requests: int = 1) -> None:
        # Leave time for the caller to finish the receipt and release its lock.
        if self.batch_deadline - time.monotonic() <= 5 + requests * self.http_timeout:
            raise ApplyDeferred(phase)

    def media_timeout(self, timeout: float, phase: str, *, calls: int = 1) -> float:
        time_left = self.media_deadline() - time.monotonic()
        if time_left <= 0:
            raise ApplyDeferred(phase)
        return min(timeout, time_left / calls)

    def media_deadline(self) -> float:
        # Prefer to leave enough time for compose/check/write/verify and at
        # least one cheap attempt on an untouched sibling.
        reserve = 5 + self.http_timeout * (3 if self.has_sibling else 2)
        return self.batch_deadline - reserve


current_apply_budget: ContextVar[ApplyBudget | None] = ContextVar(
    "current_apply_budget", default=None,
)
