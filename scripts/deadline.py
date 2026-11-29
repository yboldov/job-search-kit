"""Time budget shared by the scripts of the daily run.

The agent's command runner kills `run_sources.py` after 10 minutes, so every slow script stops on its own
earlier and prints what it already has. Without `start()` there is no limit (interactive runs).
"""

from __future__ import annotations

import time

_end: float | None = None


def start(seconds: float | None) -> None:
    """Set the budget of this process; None or 0 removes it."""
    global _end
    _end = time.monotonic() + seconds if seconds else None


def left() -> float:
    return float("inf") if _end is None else max(0.0, _end - time.monotonic())


def expired(margin: float = 3) -> bool:
    """True when there is no time for another request."""
    return left() <= margin


def timeout(default: float) -> float:
    """A request timeout that does not run past the budget (never under 3 seconds)."""
    return max(3.0, min(default, left()))


def sleep(seconds: float) -> None:
    time.sleep(min(seconds, left()))
