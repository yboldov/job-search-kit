#!/usr/bin/env python3
"""Check the mandatory companies (`must_check` in data/companies.json) via ATS APIs, HTML pages, and
LinkedIn jobs-guest fallbacks. A company with its own method is listed in `custom_checks`; any other one is
read from its public job board (`ats` + `ats_slug`) or, without one, searched on LinkedIn.
Edited on the site («Поиск» → «Компании»): `search_places` of a company (LinkedIn locations), NVIDIA's
`max_age_days`, and `mandatory_query` in data/search.json.

Usage: python3 scripts/fetch_mandatory_ats.py --since 2026-11-15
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
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import deadline
import search_config
from fetch_linkedin_guest import is_excluded_location
from search_config import is_target_title  # one title list for every source (data/search.json)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

EU_COUNTRIES = (
    "austria", "belgium", "bulgaria", "croatia", "cyprus", "czech", "czechia",
    "denmark", "estonia", "finland", "france", "germany", "greece", "hungary",
    "ireland", "italy", "latvia", "lithuania", "luxembourg", "malta",
    "netherlands", "poland", "portugal", "romania", "slovakia", "slovenia",
    "spain", "sweden", "europe", "eu", "berlin", "munich", "amsterdam",
    "dublin", "paris", "warsaw", "krakow", "prague", "vienna", "madrid",
    "barcelona", "stockholm", "bucharest", "sofia", "lisbon", "milan",
)

def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> str:
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=deadline.timeout(timeout)) as resp:
        return resp.read().decode("utf-8", errors="replace")


def http_post_json(url: str, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=deadline.timeout(timeout)) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def parse_iso_date(val: str | None) -> str:
    if not val:
        return ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", val)
    return m.group(1) if m else ""


def in_window(posted: str, since: str) -> bool:
    if not posted:
        return True
    return posted >= since


def fetch_linkedin_company(company: str, location: str, seconds: int) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode(
        {
            "keywords": f'"{company}" ({search_config.load()["mandatory_query"]})',
            "location": location,
            "f_TPR": f"r{seconds}",
            "start": 0,
        }
    )
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?{params}"
    backoffs = [2, 4]
    raw = ""
    for attempt in range(len(backoffs) + 1):
        try:
            raw = http_get(url)
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < len(backoffs) and not deadline.expired(backoffs[attempt] + 3):
                deadline.sleep(backoffs[attempt])
                continue
            raise
    strip = lambda s: html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s))).strip()
    out: list[dict[str, Any]] = []
    for card in raw.split("<li>")[1:]:
        m_url = re.search(r'href="(https://[^"]*linkedin\.com/jobs/view/[^"]+)"', card)
        if not m_url:
            continue
        base_url = m_url.group(1).split("?")[0]
        m_id = re.search(r"-(\d+)$", base_url) or re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", base_url)
        if not m_id:
            continue
        m_title = re.search(r"base-search-card__title[^>]*>(.*?)</h3>", card, re.S)
        m_comp = re.search(r"base-search-card__subtitle[^>]*>.*?<a[^>]*>(.*?)</a>", card, re.S)
        if not m_comp:
            m_comp = re.search(r"base-search-card__subtitle[^>]*>(.*?)</h4>", card, re.S)
        m_loc = re.search(r"job-search-card__location[^>]*>(.*?)</span>", card, re.S)
        m_date = re.search(r'datetime="(\d{4}-\d{2}-\d{2})"', card)
        title = strip(m_title.group(1)) if m_title else ""
        comp = strip(m_comp.group(1)) if m_comp else ""
        loc = strip(m_loc.group(1)) if m_loc else location
        if company.lower() not in comp.lower():
            continue
        if not is_target_title(title) or is_excluded_location(loc):  # the places are editable, the ban is not
            continue
        out.append(
            {
                "title": title,
                "company": comp,
                "location": loc,
                "posted": m_date.group(1) if m_date else "",
                "url": f"https://www.linkedin.com/jobs/view/{m_id.group(1)}/",
                "source": "LinkedIn (fallback)",
            }
        )
    return out


class OutOfTime(RuntimeError):
    """The time budget ran out in the middle of a check: `jobs` holds what was found before that."""

    def __init__(self, jobs: list[dict[str, Any]]) -> None:
        super().__init__("не успели: лимит времени")
        self.jobs = jobs


def linkedin_lookup(company: str, places: list[str] | tuple[str, ...], seconds: int,
                    found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """LinkedIn search of one company in each of its places, added to `found`."""
    for i, place in enumerate(places):
        if i and deadline.expired():
            raise OutOfTime(found)
        deadline.sleep(0.8)
        found.extend(fetch_linkedin_company(company, place, seconds))
    return found


def in_places(location: str, places: list[str] | tuple[str, ...]) -> bool:
    """Country filter of the NVIDIA site: «European Union» means any EU country, any other place is matched
    by the text before its first comma, as whole words."""
    low = location.lower()
    for place in places:
        name = place.split(",")[0].strip().lower()
        if name == "european union":
            if any(k in low for k in EU_COUNTRIES):
                return True
        elif name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", low):
            return True
    return False


NVIDIA_PLACES = ("European Union", "United Kingdom", "Switzerland")
NVIDIA_MAX_AGE_DAYS = 4


def check_nvidia(since: str, places: list[str] | tuple[str, ...] = NVIDIA_PLACES,
                 max_age_days: int = NVIDIA_MAX_AGE_DAYS) -> list[dict[str, Any]]:
    url = "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs"
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    # Workday is behind Cloudflare. A 429 on the FIRST query is its bot check (retries never helped,
    # 2026-11-22..24), so fail fast and let the caller fall back to LinkedIn. A 429 later in the run
    # is a burst limit: space queries out, one retry, tolerate partial failure.
    terms = ("Product Manager", "Product Management", "Product Director", "Head of Product")
    failed: list[str] = []
    for i, term in enumerate(terms):
        if i:
            deadline.sleep(12)
            if deadline.expired():
                failed.extend(terms[i:])
                break
        data = None
        for wait in ((None,) if i == 0 else (30, None)):
            try:
                data = http_post_json(url, {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term})
                break
            except urllib.error.HTTPError as exc:
                if i == 0:
                    raise RuntimeError(f"Workday API HTTP {exc.code} (Cloudflare)") from exc
                if exc.code != 429 or wait is None or deadline.expired(wait + 3):
                    break
                deadline.sleep(wait)
        if data is None:
            failed.append(term)
            continue
        for p in data.get("jobPostings", []):
            ext = p.get("externalPath", "")
            if ext in seen:
                continue
            seen.add(ext)
            title = p.get("title", "")
            loc = p.get("locationsText", "")
            posted_on = (p.get("postedOn") or "").lower()
            if not is_target_title(title):
                continue
            if not in_places(loc, places) or is_excluded_location(loc):
                continue
            # Workday returns "Posted Today", "Posted Yesterday", "Posted 2 Days Ago", etc.
            if "30+" in posted_on:
                continue
            m_days = re.search(r"(\d+)\s+day", posted_on)
            if m_days and int(m_days.group(1)) > max_age_days:
                continue
            out.append(
                {
                    "title": title,
                    "company": "NVIDIA",
                    "location": loc,
                    "posted": posted_on,
                    "url": f"https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite{ext}",
                    "source": "сайт компании",
                }
            )
    if failed and deadline.expired():
        raise OutOfTime(out)
    if len(failed) == len(terms):
        raise RuntimeError("Workday API HTTP 429 after retries (rate limit)")
    return out


def check_google(seconds: int, places: list[str] | tuple[str, ...] = ()) -> list[dict[str, Any]]:
    base = "https://www.google.com/about/careers/applications/"
    query = urllib.parse.urlencode({"q": '"Product Manager"', "location": "Europe"})
    raw = http_get(f"{base}jobs/results/?{query}")
    found: list[dict[str, Any]] = []
    # Each job card: an <h3> with the title, then a link "jobs/results/<id>-<slug>".
    start = 0
    for m in re.finditer(r'href="(jobs/results/\d+-[^"?]*)', raw):
        titles = re.findall(r"<h3[^>]*>(.*?)</h3>", raw[start:m.start()], re.S)
        start = m.end()
        if not titles:
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", titles[-1])).strip()
        if is_target_title(title):
            found.append(
                {
                    "title": title,
                    "company": "Google",
                    "location": "Europe",
                    "posted": "",
                    "url": f"{base}{m.group(1)}",
                    "source": "сайт компании",
                }
            )
    return linkedin_lookup("Google", places or ("European Union",), seconds, found)


def check_revolut(seconds: int, places: list[str] | tuple[str, ...] = ()) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    try:
        raw = http_get("https://www.revolut.com/api/careers/positions")
        data = json.loads(raw)
        items = data if isinstance(data, list) else data.get("positions", [])
        for job in items:
            title = job.get("text") or job.get("title") or ""
            if is_target_title(title):
                found.append(
                    {
                        "title": title,
                        "company": "Revolut",
                        "location": str(job.get("location") or job.get("office") or "Remote"),
                        "posted": "",
                        "url": job.get("url") or f"https://www.revolut.com/careers/position/{job.get('id', '')}/",
                        "source": "сайт компании",
                    }
                )
    except Exception:
        pass
    return linkedin_lookup("Revolut", places or ("European Union", "United Kingdom"), seconds, found)


COMPANIES = Path(__file__).resolve().parent.parent / "data" / "companies.json"
FALLBACK_LOCATIONS = ("European Union",)


def mandatory_companies(path: Path | None = None) -> list[dict[str, Any]]:
    return [c for c in json.loads((path or COMPANIES).read_text(encoding="utf-8")) if c.get("must_check")]


def search_places(company: dict[str, Any]) -> list[str]:
    """The company's LinkedIn locations from data/companies.json ([] when not set)."""
    raw = company.get("search_places")
    return [p.strip() for p in raw if isinstance(p, str) and p.strip()] if isinstance(raw, list) else []


def custom_checks(since: str, seconds: int, companies: list[dict[str, Any]] | None = None) -> dict[str, tuple[str, Any]]:
    """Companies that need their own way of reading, cheapest first (this is also the order of the run).
    NVIDIA has no function here: see `run_check_nvidia`. A check that uses LinkedIn takes the places of its
    company in `companies`, or its built-in ones when there are none."""
    places = {c["name"]: search_places(c) for c in companies or []}
    return {
        "NVIDIA": ("workday-api", None),
        "Google": ("html+linkedin", lambda: check_google(seconds, places.get("Google", []))),
        "Revolut": ("api+linkedin", lambda: check_revolut(seconds, places.get("Revolut", []))),
    }


def generic_check(company: dict[str, Any], since: str, seconds: int) -> tuple[str, Any]:
    """(method, function) for a mandatory company without its own method."""
    from ats_common import ADAPTERS, ATS_LABELS  # ats_common imports this module

    name, ats, slug = company["name"], company.get("ats"), company.get("ats_slug")
    if ats in ADAPTERS and slug:
        def board() -> list[dict[str, Any]]:
            return [{**j, "company": name, "source": "сайт компании"} for j in ADAPTERS[ats](slug)
                    if is_target_title(j["title"]) and not is_excluded_location(j["location"]) and in_window(j["posted"], since)]
        return f"{ATS_LABELS[ats]}-api", board

    def linkedin() -> list[dict[str, Any]]:
        return linkedin_lookup(name, search_places(company) or FALLBACK_LOCATIONS, seconds, [])
    return "linkedin-fallback", linkedin


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", default="2026-11-15")
    parser.add_argument("--budget", type=float, default=0, help="stop after this many seconds and print what is found")
    args = parser.parse_args()
    deadline.start(args.budget)

    since_dt = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
    seconds = max(86400, int((datetime.now(timezone.utc) - since_dt).total_seconds()))

    checked: list[dict[str, Any]] = []
    all_jobs: list[dict[str, Any]] = []

    def out_of_time(name: str, method: str) -> bool:
        if not deadline.expired():
            return False
        checked.append({"name": name, "status": "failed", "method": method, "found_count": 0, "error": "не успели: лимит времени"})
        return True

    def run_check(name: str, method: str, fn: Any) -> None:
        if out_of_time(name, method):
            return
        try:
            items = fn()
            checked.append({"name": name, "status": "checked", "method": method, "found_count": len(items), "error": ""})
            all_jobs.extend(items)
        except OutOfTime as exc:  # what was found before the budget ended still counts
            checked.append({"name": name, "status": "failed", "method": method, "found_count": len(exc.jobs), "error": str(exc)})
            all_jobs.extend(exc.jobs)
        except Exception as exc:
            checked.append({"name": name, "status": "failed", "method": method, "found_count": 0, "error": str(exc)})

    def run_check_nvidia(company: dict[str, Any]) -> None:
        # Workday first; if Cloudflare blocks it, LinkedIn public search .
        # "method"/"error" record which path worked so the run notes show it.
        if out_of_time("NVIDIA", "workday-api"):
            return
        places = search_places(company) or list(NVIDIA_PLACES)
        max_age = company.get("max_age_days")
        if not isinstance(max_age, int):
            max_age = NVIDIA_MAX_AGE_DAYS
        try:
            items = check_nvidia(args.since, places, max_age)
            checked.append({"name": "NVIDIA", "status": "checked", "method": "workday-api", "found_count": len(items), "error": ""})
            all_jobs.extend(items)
            return
        except OutOfTime as exc:  # no time for the LinkedIn fallback either
            checked.append({"name": "NVIDIA", "status": "failed", "method": "workday-api", "found_count": len(exc.jobs), "error": str(exc)})
            all_jobs.extend(exc.jobs)
            return
        except Exception as exc:
            workday_err = str(exc)
        try:
            items = linkedin_lookup("NVIDIA", places, seconds, [])
        except Exception as exc:
            partial = exc.jobs if isinstance(exc, OutOfTime) else []
            checked.append({"name": "NVIDIA", "status": "failed", "method": "workday-api, linkedin-fallback",
                            "found_count": len(partial), "error": f"workday: {workday_err}; linkedin: {exc}"})
            all_jobs.extend(partial)
            return
        checked.append({"name": "NVIDIA", "status": "checked", "method": "linkedin-fallback (workday blocked)",
                        "found_count": len(items), "error": f"workday: {workday_err}"})
        all_jobs.extend(items)

    companies = mandatory_companies()
    custom = custom_checks(args.since, seconds, companies)
    order = list(custom)
    companies.sort(key=lambda c: order.index(c["name"]) if c["name"] in order else len(order))
    for company in companies:
        name = company["name"]
        if name == "NVIDIA":
            run_check_nvidia(company)
            continue
        method, fn = custom[name] if name in custom else generic_check(company, args.since, seconds)
        run_check(name, method, fn)

    # Deduplicate by URL
    unique: dict[str, dict[str, Any]] = {}
    for j in all_jobs:
        unique.setdefault(j["url"], j)

    print(
        json.dumps(
            {
                "since": args.since,
                "checked_companies": checked,
                "count": len(unique),
                "jobs": list(unique.values()),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
