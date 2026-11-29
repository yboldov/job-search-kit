#!/usr/bin/env python3
"""Read the public job boards of the regular companies (must_check false) and print matching jobs.

Mandatory companies stay in fetch_mandatory_ats.py. Companies with `ats` "none"/missing or
`skip_ats: true` are skipped. Output has the same shape as fetch_aggregators.py.

Usage: python3 scripts/fetch_company_ats.py --since 2026-11-15
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

import deadline
from ats_common import ADAPTERS, ATS_LABELS, in_window, is_excluded_location, is_target_title

COMPANIES = Path(__file__).resolve().parent.parent / "data" / "companies.json"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-15")
    ap.add_argument("--budget", type=float, default=0, help="stop after this many seconds and print what is found")
    args = ap.parse_args()
    deadline.start(args.budget)

    companies = json.loads(COMPANIES.read_text(encoding="utf-8"))
    checked: list[str] = []
    failed: list[str] = []
    jobs: list[dict[str, Any]] = []
    for c in companies:
        ats = c.get("ats")
        if c.get("must_check") or c.get("skip_ats") or ats not in ADAPTERS or not c.get("ats_slug"):
            continue
        if deadline.expired():
            failed.append(f"{c['name']}: не успели: лимит времени")
            continue
        try:
            raw = ADAPTERS[ats](c["ats_slug"])
        except Exception as exc:  # noqa: BLE001  one broken board never stops the others
            failed.append(f"{c['name']}: {exc}")
            continue
        checked.append(c["name"])
        for j in raw:
            if not is_target_title(j["title"]) or is_excluded_location(j["location"]):
                continue
            if not in_window(j["posted"], args.since):
                continue
            jobs.append(
                {
                    "title": j["title"],
                    "company": c["name"],
                    "location": j["location"],
                    "posted": j["posted"],
                    "url": j["url"],
                    "source": f"сайт компании ({ATS_LABELS[ats]})",
                }
            )
        time.sleep(0.2)

    print(
        json.dumps(
            {
                "since": args.since,
                "sources_checked": checked,
                "sources_failed": failed,
                "count": len(jobs),
                "jobs": jobs,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
