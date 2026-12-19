"""The job queue the scheduler reads from. `MemoryQueue` is the only one for now; anything
with these four methods can replace it (a database table, Redis, a message broker), and
the scheduler does not change."""
from __future__ import annotations

import threading
from collections import deque
from typing import Any, Protocol


class Queue(Protocol):
    def put(self, job: Any) -> None:
        """Add a job at the end."""

    def get(self) -> Any | None:
        """Take the next job, or None when none is waiting."""

    def done(self, job: Any) -> None:
        """The job taken with get() has ended, well or not: it will not be handed out again."""

    def __len__(self) -> int:
        """Jobs waiting."""


class MemoryQueue:
    """First in, first out, in this process: a stopped run loses what was still waiting."""

    def __init__(self) -> None:
        self._waiting: deque = deque()
        self._lock = threading.Lock()

    def put(self, job: Any) -> None:
        with self._lock:
            self._waiting.append(job)

    def get(self) -> Any | None:
        with self._lock:
            return self._waiting.popleft() if self._waiting else None

    def done(self, job: Any) -> None:
        pass  # nothing to acknowledge: a job taken is already out of memory

    def __len__(self) -> int:
        return len(self._waiting)
