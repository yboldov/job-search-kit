#!/usr/bin/env python3
"""Fetch relevant product openings from accessible remote job boards.

Usage: python3 scripts/fetch_aggregators.py --since 2026-11-15
"""

from __future__ import annotations

import argparse
import html
import json
import re
import urllib.request
from datetime import datetime, timezone
from typing import Any

import search_config
from fetch_mandatory_ats import EU_COUNTRIES, is_target_title

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TARGET_RE = re.compile(
    r"\b(?:cpo|chief product officer|head of product|vp,? (?:of )?product|vice president,? (?:of )?product|"
    r"product director|director,? (?:of )?product|product lead|group product manager|group pm|"
    r"(?:senior|sr\.?|lead|principal|staff) (?:technical )?product manager)\b"
    r"(?!\s*(?:marketing|design|engineering|support|security|analy))",
    re.I,
)


def http_get(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/html"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def check_remoteok(since: str) -> list[dict[str, Any]]:
    data = json.loads(http_get("https://remoteok.com/api"))
    out: list[dict[str, Any]] = []
    for item in data[1:]:
        if not isinstance(item, dict):
            continue
        title = item.get("position", "")
        if not TARGET_RE.search(title):
            continue
        posted = str(item.get("date", ""))[:10]
        if posted and posted < since:
            continue
        loc = item.get("location", "") or "Remote"
        out.append(
            {
                "title": title,
                "company": item.get("company", ""),
                "location": loc,
                "posted": posted,
                "url": item.get("url", ""),
                "source": "RemoteOK",
            }
        )
    return out


def check_himalayas(since: str) -> list[dict[str, Any]]:
    data = json.loads(http_get("https://himalayas.app/jobs/api?limit=100"))
    out: list[dict[str, Any]] = []
    for item in data.get("jobs", []):
        title = item.get("title", "")
        if not TARGET_RE.search(title):
            continue
        pub_ts = item.get("pubDate")
        posted = ""
        if isinstance(pub_ts, (int, float)):
            posted = datetime.fromtimestamp(pub_ts, tz=timezone.utc).date().isoformat()
        elif isinstance(pub_ts, str):
            posted = pub_ts[:10]
        if posted and posted < since:
            continue
        locs = ", ".join(item.get("locationRestrictions") or []) or "Remote"
        out.append(
            {
                "title": title,
                "company": item.get("companyName", ""),
                "location": locs,
                "posted": posted,
                "url": item.get("applicationLink") or item.get("guid") or "",
                "source": "Himalayas",
            }
        )
    return out


def check_workingnomads(since: str) -> list[dict[str, Any]]:
    data = json.loads(http_get("https://www.workingnomads.com/api/exposed_jobs/"))
    out: list[dict[str, Any]] = []
    for item in data:
        title = item.get("title", "")
        if not TARGET_RE.search(title):
            continue
        posted = str(item.get("pub_date", ""))[:10]
        if posted and posted < since:
            continue
        out.append(
            {
                "title": title,
                "company": item.get("company_name", ""),
                "location": item.get("location", "") or "Remote",
                "posted": posted,
                "url": item.get("url", ""),
                "source": "WorkingNomads",
            }
        )
    return out


# Remote feeds often list "USA only" or "China": keep only places workable from the target geography.
GEO_OK = (
    "anywhere", "worldwide", "global", "emea", "europe", "european",
    "united kingdom", "uk", "switzerland",
) + EU_COUNTRIES
_GEO_WORD_RE = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(g) for g in GEO_OK), re.I)


def geo_ok(location: str) -> bool:
    if not location.strip():
        return True
    return bool(_GEO_WORD_RE.search(location))


def check_jobicy(since: str) -> list[dict[str, Any]]:
    """Jobicy: free API, must credit Jobicy and link to the original job URL."""
    data = json.loads(http_get("https://jobicy.com/api/v2/remote-jobs?count=100&industry=management"))
    out: list[dict[str, Any]] = []
    for item in data.get("jobs", []):
        title = html.unescape(item.get("jobTitle", ""))
        geo = item.get("jobGeo", "")
        if isinstance(geo, list):
            geo = ", ".join(geo)
        if not is_target_title(title) or not geo_ok(geo):
            continue
        posted = str(item.get("pubDate", ""))[:10]
        if posted and posted < since:
            continue
        out.append(
            {
                "title": title,
                "company": html.unescape(item.get("companyName", "")),
                "location": geo or "Remote",
                "posted": posted,
                "url": item.get("url", ""),
                "source": "Jobicy",
            }
        )
    return out


def check_remotive(since: str) -> list[dict[str, Any]]:
    """Remotive: free feed is tiny and delayed; one call a day, credit Remotive, link back."""
    data = json.loads(http_get("https://remotive.com/api/remote-jobs"))
    out: list[dict[str, Any]] = []
    for item in data.get("jobs", []):
        title = html.unescape(item.get("title", ""))
        geo = item.get("candidate_required_location", "")
        if not is_target_title(title) or not geo_ok(geo):
            continue
        posted = str(item.get("publication_date", ""))[:10]
        if posted and posted < since:
            continue
        out.append(
            {
                "title": title,
                "company": html.unescape(item.get("company_name", "")),
                "location": geo or "Remote",
                "posted": posted,
                "url": item.get("url", ""),
                "source": "Remotive",
            }
        )
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", default="2026-11-15")
    args = parser.parse_args()

    sources_checked: list[str] = []
    sources_failed: list[str] = []
    all_jobs: list[dict[str, Any]] = []

    checks = [
        ("RemoteOK", lambda: check_remoteok(args.since)),
        ("Himalayas", lambda: check_himalayas(args.since)),
        ("WorkingNomads", lambda: check_workingnomads(args.since)),
        ("Jobicy", lambda: check_jobicy(args.since)),
        ("Remotive", lambda: check_remotive(args.since)),
    ]

    disabled = set(search_config.load()["disabled"])  # switched off on the site («Поиск»)
    for name, fn in checks:
        if name in disabled:
            continue
        try:
            items = fn()
            sources_checked.append(name)
            all_jobs.extend(items)
        except Exception as exc:
            sources_failed.append(f"{name}: {exc}")

    print(
        json.dumps(
            {
                "since": args.since,
                "sources_checked": sources_checked,
                "sources_failed": sources_failed,
                "count": len(all_jobs),
                "jobs": all_jobs,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
