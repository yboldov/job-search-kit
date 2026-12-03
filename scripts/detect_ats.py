#!/usr/bin/env python3
"""Find which hiring system (ATS) each company uses and the name of its public job board.

Fills `ats`, `ats_slug`, `ats_checked` (and `ats_note`) in data/companies.json.

Usage:
  python3 scripts/detect_ats.py                 # companies never checked (new ones)
  python3 scripts/detect_ats.py --all           # everyone again
  python3 scripts/detect_ats.py --company gitlab      # one company by doc_id
  python3 scripts/detect_ats.py --dry-run       # print only, write nothing
Output: JSON {"found": [...], "not_found": [...], "errors": [...]}.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
from datetime import date
from pathlib import Path
from typing import Any

import deadline
from ats_common import NO_GUESS, find_links, http_get, verify_board

COMPANIES = Path(__file__).resolve().parent.parent / "data" / "companies.json"
PAUSE = 0.5
# Guessing is allowed only here (see NO_GUESS in ats_common).
GUESS_ORDER = ("greenhouse", "lever", "ashby", "recruitee", "personio")


def slug_variants(name: str) -> list[str]:
    base = re.sub(r"\(.*?\)|[®™]", "", name).strip().lower()
    words = re.findall(r"[a-z0-9]+", base)
    if not words:
        return []
    out = ["".join(words)]
    if len(words) > 1:
        out.append("-".join(words))
    return out


def pause() -> None:
    time.sleep(PAUSE)


def detect(company: dict[str, Any]) -> tuple[str, str, str, bool]:
    """Return (ats, slug, note, transient); ats == "none" when nothing verified.

    transient = some request failed for a reason other than «no such board» (429, timeout, 5xx):
    the result must not be remembered as final."""
    transient = False
    name = company["name"]
    errors: list[str] = []
    # Step 1: links on the careers page(s)
    for key in ("careers_url", "careers_url_2"):
        if deadline.expired():
            return "none", "", "не успели: лимит времени", True
        url = company.get(key)
        if not url:
            continue
        try:
            page = http_get(url)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{key}: {exc}")
            pause()
            continue
        pause()
        for ats, slug in find_links(page):
            try:
                ok, note = verify_board(ats, slug, name, trusted=True)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{ats}/{slug}: {exc}")
                pause()
                continue
            pause()
            if ok:
                return ats, slug, note, False
    # Step 2: guess from the name (never on Workable / SmartRecruiters)
    for slug in slug_variants(name):
        for ats in GUESS_ORDER:
            assert ats not in NO_GUESS
            if deadline.expired():
                return "none", "", "не успели: лимит времени", True
            try:
                ok, note = verify_board(ats, slug, name, trusted=False)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    transient = True
                    errors.append(f"{ats}/{slug}: HTTP {exc.code}")
                ok, note = False, ""
            except ValueError:
                ok, note = False, ""  # not a board (e.g. HTML instead of XML)
            except Exception as exc:  # noqa: BLE001
                transient = True
                errors.append(f"{ats}/{slug}: {exc}")
                ok, note = False, ""
            pause()
            if ok:
                return ats, slug, note, False
    note = "board not found" + (f" ({'; '.join(errors[:2])})" if errors else "")
    return "none", "", note, transient


FIELDS = ("ats_checked", "ats", "ats_slug", "ats_note")


def save_results(checked: list[dict[str, Any]], path: Path, fields: tuple[str, ...] = FIELDS) -> None:
    """Write only the ATS fields onto a fresh read of the file: the site may edit it while the boards are checked."""
    by_id = {c.get("doc_id"): c for c in checked}
    companies = json.loads(path.read_text(encoding="utf-8"))
    for row in companies:
        new = by_id.get(row.get("doc_id"))
        if not new:
            continue
        for key in fields:
            if key in new:
                row[key] = new[key]
            else:
                row.pop(key, None)
    tmp = path.with_name(path.name + ".tmp")  # the site reads this file at any moment: replace it in one step
    tmp.write_text(json.dumps(companies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--company")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--budget", type=float, default=0, help="stop after this many seconds and print what is found")
    args = ap.parse_args()
    deadline.start(args.budget)

    companies = json.loads(COMPANIES.read_text(encoding="utf-8"))
    today = date.today().isoformat()
    result: dict[str, list[Any]] = {"found": [], "not_found": [], "errors": []}
    checked: list[dict[str, Any]] = []
    for c in companies:
        if (c.get("ats_manual") or c.get("skip_ats")) and not args.company:
            continue  # set by hand (wrong board found earlier); never redone automatically
        if args.company:
            if c.get("doc_id") != args.company:
                continue
        elif not args.all and c.get("ats_checked"):
            continue
        if deadline.expired(10):
            result["errors"].append(f"{c['name']}: не успели, проверим в следующий раз")
            continue
        try:
            ats, slug, note, transient = detect(c)
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"{c['name']}: {exc}")
            continue
        if ats == "none" and deadline.expired(10):
            transient = True  # cut by the time budget: not a final answer
        if transient and ats == "none":
            result["errors"].append(f"{c['name']}: request failed, will retry next run ({note})")
            continue
        c["ats_checked"] = today
        c["ats"] = ats
        if ats == "none":
            c.pop("ats_slug", None)
            result["not_found"].append(c["name"])
        else:
            c["ats_slug"] = slug
            result["found"].append(f"{c['name']}: {ats}/{slug}")
        c["ats_note"] = note
        checked.append(c)
    if checked and not args.dry_run:
        save_results(checked, COMPANIES)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    print()


if __name__ == "__main__":
    main()
