"""Bring data/runs.json entries to one shape for display.

The daily search writes `new_found`, `sources_checked` and `window_from/to`; the first run (and older
code) used `new_count`, `linkedin` and `summary`. The data file is not rewritten: only what is shown.
"""

from __future__ import annotations

import re
from typing import Any

_LINKEDIN = re.compile(r"^LinkedIn\b")
_BRACKETED = re.compile(r"LinkedIn\s*\(((?:[^()]|\([^()]*\))*)\)")  # the whole value is "LinkedIn (...)"


def _items(value: Any) -> list[str]:
    if not value:
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def _linkedin_detail(source: str) -> str:
    bracketed = _BRACKETED.fullmatch(source)
    detail = bracketed.group(1) if bracketed else re.sub(r"^LinkedIn\s*:\s*", "", source)
    return detail or source


def normalize_run(run: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with `new_count`, `linkedin`, `summary` filled and `must_checked` as a string."""
    checked = _items(run.get("sources_checked"))
    linkedin = [s for s in checked if _LINKEDIN.match(s)]
    other = [s for s in checked if s not in linkedin]

    summary = run.get("summary")
    if not summary:
        parts = []
        if run.get("window_from") and run.get("window_to"):
            parts.append(f"Период поиска: {run['window_from']} — {run['window_to']}.")
        if other:
            parts.append(f"Проверено: {', '.join(other)}.")
        summary = " ".join(parts)

    new_count = run.get("new_count")
    if new_count is None:
        new_count = run.get("new_found") or 0

    return {
        **run,
        "new_count": new_count,
        "linkedin": run.get("linkedin") or "; ".join(_linkedin_detail(s) for s in linkedin),
        "summary": summary,
        "must_checked": "; ".join(_items(run.get("must_checked"))),
    }
