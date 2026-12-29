#!/usr/bin/env python3
"""Check whether saved vacancies are still open and record the result.

Usage:
  python3 scripts/check_closed.py            # check open-ish jobs, write results via tracker
  python3 scripts/check_closed.py --dry-run  # only print, change nothing
  python3 scripts/check_closed.py --doc-id ID [--doc-id ID2]  # check named jobs (any status)

Scope: jobs with status new / later / applied that are not marked closed yet.
A job is marked closed only after two «closed» results on different days
(closed_suspect, then closed). Errors, timeouts and HTTP 429 are «unknown» and never close a job.
Prints a JSON summary: checked / closed / suspect / unknown / open.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deadline  # noqa: E402
import tracker  # noqa: E402

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SCOPE_STATUSES = {"new", "later", "applied"}
LINKEDIN_ID_RE = re.compile(r"linkedin\.com/jobs/view/(?:[^/?#]*-)?(\d+)")
LEVER_RE = re.compile(r"jobs\.lever\.co/([\w-]+)/([0-9a-f-]{36})")


def fetch(url: str, timeout: int = 20) -> tuple[int, str]:
    """Return (status, body). status 0 = network error/timeout."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=deadline.timeout(timeout)) as resp:
            return resp.status, resp.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except Exception:
        return 0, ""


def check_url(url: str) -> str:
    """Return one of: open, closed, unknown."""
    m = LINKEDIN_ID_RE.search(url)
    if m:
        status, body = fetch(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}")
        if status in (404, 410):
            return "closed"
        if status == 200:
            if "No longer accepting applications" in body:
                return "closed"
            return "open" if "show-more-less-html" in body or "top-card" in body else "unknown"
        return "unknown"  # 429, 5xx, network

    m = LEVER_RE.search(url)
    if m:
        status, _ = fetch(f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}")
        return {200: "open", 404: "closed", 410: "closed"}.get(status, "unknown")

    m = re.search(r"greenhouse\.io/([\w-]+)/jobs/(\d+)", url)
    if m:
        status, _ = fetch(f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}")
        return {200: "open", 404: "closed", 410: "closed"}.get(status, "unknown")

    if "linkedin.com" in url:
        return "unknown"  # a LinkedIn link we cannot parse: never judge it by a plain GET
    status, _ = fetch(url)
    if status in (404, 410):
        return "closed"
    if status == 200:
        return "open"
    return "unknown"


def main() -> None:
    parser = argparse.ArgumentParser(description="Check vacancies for closure")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--doc-id", action="append", default=[])
    parser.add_argument("--budget", type=float, default=0, help="stop after this many seconds and print what is found")
    args = parser.parse_args()
    deadline.start(args.budget)

    jobs = tracker.load_json(tracker.JOBS_PATH)
    if args.doc_id:
        targets = [j for j in jobs if j.get("doc_id") in args.doc_id]
    else:
        targets = [j for j in jobs if j.get("url") and j.get("status") in SCOPE_STATUSES and not j.get("closed")]

    results: list[dict[str, str]] = []
    not_checked = 0
    for i, job in enumerate(targets):
        if deadline.expired():
            not_checked = len(targets) - i  # left as they are, checked next run
            break
        outcome = check_url(job.get("url", ""))
        if outcome == "unknown":  # retry once after a pause: LinkedIn rate limits
            time.sleep(3)
            outcome = check_url(job.get("url", ""))
        state = "suspect" if outcome == "closed" else outcome
        results.append({"doc_id": job["doc_id"], "state": state, "raw": outcome})
        time.sleep(0.5)

    summary: dict[str, Any] = {
        "checked": len(results),
        "not_checked": not_checked,
        "open": [r["doc_id"] for r in results if r["raw"] == "open"],
        "closed_now": [r["doc_id"] for r in results if r["raw"] == "closed"],
        "unknown": [r["doc_id"] for r in results if r["raw"] == "unknown"],
    }
    if not args.dry_run:
        # Only jobs not already closed may be (re)marked; open results clear stale suspects.
        applied = tracker.set_closed([{"doc_id": r["doc_id"], "state": r["state"]} for r in results])
        summary["marked_closed"] = applied["closed"]
        summary["marked_suspect"] = applied["suspect"]
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
