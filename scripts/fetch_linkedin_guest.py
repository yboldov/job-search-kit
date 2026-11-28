#!/usr/bin/env python3
"""Fetch recent LinkedIn job postings via public jobs-guest endpoint.

Usage: python3 scripts/fetch_linkedin_guest.py --seconds 345600
"""

from __future__ import annotations

import argparse
import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Example profile (product management): adjust keywords and locations to yours.
LEADERS = "Chief Product Officer OR Head of Product OR Product Director"
MANAGERS = "Group Product Manager OR Senior Product Manager"

QUERIES: list[tuple[str, str, int]] = [
    # (keywords, location, tier)
    (LEADERS, "Germany", 1),
    (MANAGERS, "Germany", 1),
    (LEADERS, "Netherlands", 2),
    (MANAGERS, "Netherlands", 2),
    (LEADERS, "Spain", 2),
    (MANAGERS, "Spain", 2),
    (LEADERS, "Portugal", 2),
    (MANAGERS, "Portugal", 2),
    (LEADERS, "European Union", 3),
    (MANAGERS, "European Union", 3),
    (LEADERS, "Remote", 3),
    (LEADERS, "United Kingdom", 4),
    (MANAGERS, "United Kingdom", 4),
    (LEADERS, "Switzerland", 4),
    (MANAGERS, "Switzerland", 4),
]

# US state codes and "US"/"USA" count only while "united states" is excluded.
# "DE" (Delaware) is left out on purpose: job boards write "Berlin, DE" for Germany.
US_STATE_RE = re.compile(
    r",\s*(?:AL|AK|AZ|AR|CA|CO|CT|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|"
    r"MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|"
    r"TX|UT|VT|VA|WA|WV|WI|WY|DC)\b"
)

# Only these are dropped before the agent sees a job: every other country may fit.
# Configure to taste (lowercase substrings); the United States is the example.
EXCLUDED_LOCATIONS: tuple[str, ...] = ("united states",)
US_ABBR_RE = re.compile(r"\bUSA?\b")


def _excluded_part(part: str) -> bool:
    low = part.lower()
    if "united states" in EXCLUDED_LOCATIONS and (US_STATE_RE.search(part) or US_ABBR_RE.search(part)):
        return True
    return any(excl in low for excl in EXCLUDED_LOCATIONS)


def is_excluded_location(location: str) -> bool:
    """True when every listed place is excluded (`EU/US`, `Amsterdam; United States` stay)."""
    parts = [p for p in re.split(r"[;|/]| or ", location) if p.strip()]
    return bool(parts) and all(_excluded_part(p) for p in parts)


def fetch_page(keywords: str, location: str, seconds: int) -> str:
    """Fetch LinkedIn jobs-guest HTML with backoff on HTTP 429."""
    params = urllib.parse.urlencode(
        {
            "keywords": keywords,
            "location": location,
            "f_TPR": f"r{seconds}",
            "start": 0,
        }
    )
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?{params}"
    backoffs = [2, 4, 8]
    for attempt in range(len(backoffs) + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < len(backoffs):
                time.sleep(backoffs[attempt])
                continue
            raise
    raise RuntimeError("Unreachable backoff exit")


def parse_cards(raw_html: str, default_tier: int, search_loc: str) -> list[dict[str, Any]]:
    """Parse job cards from jobs-guest HTML and apply location sanity filter."""
    cards = raw_html.split("<li>")
    results: list[dict[str, Any]] = []
    strip = lambda s: html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s))).strip()

    for card in cards[1:]:
        m_url = re.search(r'href="(https://[^"]*linkedin\.com/jobs/view/[^"]+)"', card)
        if not m_url:
            continue
        base_url = m_url.group(1).split("?")[0]
        m_id = re.search(r"-(\d+)$", base_url) or re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", base_url)
        if not m_id:
            continue
        job_id = m_id.group(1)
        clean_url = f"https://www.linkedin.com/jobs/view/{job_id}/"

        m_title = re.search(r"base-search-card__title[^>]*>(.*?)</h3>", card, re.S)
        m_comp = re.search(r"base-search-card__subtitle[^>]*>.*?<a[^>]*>(.*?)</a>", card, re.S)
        if not m_comp:
            m_comp = re.search(r"base-search-card__subtitle[^>]*>(.*?)</h4>", card, re.S)
        m_loc = re.search(r"job-search-card__location[^>]*>(.*?)</span>", card, re.S)
        m_date = re.search(r'datetime="(\d{4}-\d{2}-\d{2})"', card)

        title = strip(m_title.group(1)) if m_title else ""
        company = strip(m_comp.group(1)) if m_comp else ""
        location = strip(m_loc.group(1)) if m_loc else search_loc

        if is_excluded_location(location):
            continue

        results.append(
            {
                "job_id": job_id,
                "title": title,
                "company": company,
                "location": location,
                "posted": m_date.group(1) if m_date else "",
                "tier_hint": default_tier,
                "url": clean_url,
                "source": "LinkedIn",
            }
        )
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=345600)
    args = parser.parse_args()

    all_jobs: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for idx, (kw, loc, tier) in enumerate(QUERIES):
        if idx > 0:
            time.sleep(1.2)
        try:
            raw = fetch_page(kw, loc, args.seconds)
            for item in parse_cards(raw, tier, loc):
                all_jobs.setdefault(item["url"], item)
        except Exception as exc:
            errors.append(f"{loc} ({kw[:24]}): {exc}")

    print(
        json.dumps(
            {
                "count": len(all_jobs),
                "errors": errors,
                "jobs": list(all_jobs.values()),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
