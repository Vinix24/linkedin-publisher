"""One writer at a time: an exclusive lock on the lock file, taken before anything that writes to LinkedIn.

A scheduled post job and a comment job share one token. Two of them writing together is the failure this
prevents. The lock is ``fcntl.flock`` on ``cfg.lock_file``, so the kernel decides who holds it and drops it
when the holder ends, also when it is killed. There is no age check and no stale lock to remove.

The file itself is never deleted: removing a file that others may have open lets two runs lock two different
files. The pid in it is for a person who wonders who holds the lock. It decides nothing.

A run that does not get the lock tries again until ``WAIT_SECONDS`` have passed and then raises
``LockBusy``. By then it has sent nothing, claimed nothing and refreshed no token."""
from __future__ import annotations

import contextlib
import math
import os
import time
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:         # Windows has no flock; there the lock is not held and runs are not serialized
    fcntl = None            # type: ignore[assignment]

WAIT_SECONDS = 300.0
MAX_WAIT_SECONDS = 3600.0
POLL_SECONDS = 0.1


class Budget:
    """The time one run may spend waiting for the lock, shared by every acquisition in that run. The clock
    starts at the first wait, so work done before the lock does not eat into it, and a free lock is always
    taken at once, however much of the budget is gone."""

    def __init__(self, seconds: float | None = None):
        self.seconds = WAIT_SECONDS if seconds is None else seconds
        if not math.isfinite(self.seconds) or self.seconds < 0:     # nan would make a wait that never ends
            raise ValueError("the wait for the write lock must be a finite number of seconds, 0 or more")
        self.deadline: float | None = None

    def left(self) -> float:
        if self.deadline is None:
            self.deadline = time.monotonic() + self.seconds
        return self.deadline - time.monotonic()


def wait_of(value: object) -> float:
    """A wait given by a person or a caller (a number or its text) as seconds: finite, 0 to ``MAX_WAIT_SECONDS``.
    Anything else raises ValueError."""
    try:
        seconds = float(value) if isinstance(value, (int, float, str)) and not isinstance(value, bool) else math.nan
    except ValueError:
        seconds = math.nan
    if not 0 <= seconds <= MAX_WAIT_SECONDS:                # false for nan, inf and a negative number
        raise ValueError(f"the wait for the write lock must be a number of seconds from 0 to {int(MAX_WAIT_SECONDS)}")
    return seconds


class LockBusy(Exception):
    """Another run held the write lock for the whole wait."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        super().__init__(f"lock busy after {int(seconds)} s, nothing sent")


@contextlib.contextmanager
def write_lock(path: Path, wait: float | None = None, budget: Budget | None = None) -> Iterator[None]:
    """Hold the exclusive write lock on ``path`` for the length of the block.

    ``wait`` is how long to keep trying, in seconds (default ``WAIT_SECONDS``). A run that takes the lock
    more than once passes one ``budget`` instead, so the waits together stay within it. Raises ``LockBusy``
    when the time is up. The lock is released when the block ends and by the system when the process dies."""
    budget = budget or Budget(wait)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    held = False
    try:
        if fcntl is not None:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    left = budget.left()
                    if left <= 0:
                        raise LockBusy(budget.seconds) from None
                    time.sleep(min(POLL_SECONDS, max(left, 0.001)))
        held = True
        _write_pid(fd)
        yield
    finally:
        if held:
            try:
                os.ftruncate(fd, 0)     # the pid goes with the holder; the file stays
            except OSError:
                pass
        os.close(fd)                # closing the descriptor releases the lock


def _write_pid(fd: int) -> None:
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()}\n".encode("ascii"), 0)
    except OSError:
        pass                        # diagnostic only
