#!/usr/bin/env python3
"""Check the mandatory companies via ATS APIs, HTML pages, and LinkedIn jobs-guest fallbacks.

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
from typing import Any

from fetch_linkedin_guest import is_excluded_location

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TARGET_RE = re.compile(
    r"\b(?:cpo|chief product officer|head of product|vp,? (?:of )?product|vice president,? (?:of )?product|"
    r"product director|director,? (?:of )?product|product lead|group product manager|group pm|"
    r"(?:senior|sr\.?|lead|principal|staff) (?:technical )?product manager)\b",
    re.I,
)

# Junior roles and neighbouring functions that share the words above.
EXCLUDE_RE = re.compile(
    r"\b(?:intern|internship|trainee|junior|apprentice|assistant|coordinator|"
    r"product marketing|product design(?:er)?|product engineer(?:ing)?|product analy\w+|"
    r"product support|product security|program manager|project manager)\b",
    re.I,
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

# Places kept from boards that list every office in the world (Workday).
PLACES_RE = re.compile(
    r"\b(?:%s)\b" % "|".join(EU_COUNTRIES + ("united kingdom", "uk", "london", "switzerland", "zurich")),
    re.I,
)


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> str:
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def is_target_title(title: str) -> bool:
    # exclusions apply to the role itself, not to the team named after a comma, dash or bracket
    role = re.split(r"\s[-–—|]\s|,|\(", title)[0]
    return bool(TARGET_RE.search(title)) and not EXCLUDE_RE.search(role)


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
            "keywords": f'"{company}" ("Product Manager" OR "Head of Product" OR "Product Director" OR CPO)',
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
            if exc.code == 429 and attempt < len(backoffs):
                time.sleep(backoffs[attempt])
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
        if not is_target_title(title):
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


def check_greenhouse(board: str, company: str, since: str) -> list[dict[str, Any]]:
    data = json.loads(http_get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"))
    out: list[dict[str, Any]] = []
    for job in data.get("jobs", []):
        title = job.get("title", "")
        if not is_target_title(title):
            continue
        loc = (job.get("location") or {}).get("name", "")
        if is_excluded_location(loc):
            continue
        posted = parse_iso_date(job.get("first_published") or job.get("updated_at"))
        if not in_window(posted, since):
            continue
        out.append(
            {
                "title": title,
                "company": company,
                "location": loc,
                "posted": posted,
                "url": job.get("absolute_url", ""),
                "source": "сайт компании",
            }
        )
    return out


def check_nvidia(since: str) -> list[dict[str, Any]]:
    url = "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs"
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    # Workday is behind Cloudflare. A 429 on the FIRST query is its bot check (retries do not help),
    # so fail fast and let the caller fall back to LinkedIn. A 429 later in the run is a burst limit:
    # space queries out, one retry, tolerate partial failure.
    terms = ("Product Manager", "Product Management", "Product Director", "Head of Product")
    failed: list[str] = []
    for i, term in enumerate(terms):
        if i:
            time.sleep(12)
        data = None
        for wait in ((None,) if i == 0 else (30, None)):
            try:
                data = http_post_json(url, {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term})
                break
            except urllib.error.HTTPError as exc:
                if i == 0:
                    raise RuntimeError(f"Workday API HTTP {exc.code} (Cloudflare)") from exc
                if exc.code != 429 or wait is None:
                    break
                time.sleep(wait)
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
            if not PLACES_RE.search(loc):
                continue
            # Workday returns "Posted Today", "Posted Yesterday", "Posted 2 Days Ago", etc.
            if "30+" in posted_on:
                continue
            m_days = re.search(r"(\d+)\s+day", posted_on)
            if m_days and int(m_days.group(1)) > 4:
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
    if len(failed) == len(terms):
        raise RuntimeError("Workday API HTTP 429 after retries (rate limit)")
    return out


def check_google(seconds: int) -> list[dict[str, Any]]:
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
    time.sleep(0.8)
    found.extend(fetch_linkedin_company("Google", "European Union", seconds))
    return found


def check_revolut(seconds: int) -> list[dict[str, Any]]:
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
    time.sleep(0.8)
    found.extend(fetch_linkedin_company("Revolut", "European Union", seconds))
    time.sleep(0.8)
    found.extend(fetch_linkedin_company("Revolut", "United Kingdom", seconds))
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", default="2026-11-15")
    args = parser.parse_args()

    since_dt = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
    seconds = max(86400, int((datetime.now(timezone.utc) - since_dt).total_seconds()))

    checked: list[dict[str, Any]] = []
    all_jobs: list[dict[str, Any]] = []

    def run_check(name: str, method: str, fn: Any) -> None:
        try:
            items = fn()
            checked.append({"name": name, "status": "checked", "method": method, "found_count": len(items), "error": ""})
            all_jobs.extend(items)
        except Exception as exc:
            checked.append({"name": name, "status": "failed", "method": method, "found_count": 0, "error": str(exc)})

    def run_check_nvidia() -> None:
        # Workday first; if Cloudflare blocks it, LinkedIn public search.
        # "method"/"error" record which path worked so the run notes show it.
        try:
            items = check_nvidia(args.since)
            checked.append({"name": "NVIDIA", "status": "checked", "method": "workday-api", "found_count": len(items), "error": ""})
            all_jobs.extend(items)
            return
        except Exception as exc:
            workday_err = str(exc)
        try:
            items = fetch_linkedin_company("NVIDIA", "European Union", seconds)
        except Exception as exc:
            checked.append({"name": "NVIDIA", "status": "failed", "method": "workday-api, linkedin-fallback", "found_count": 0,
                            "error": f"workday: {workday_err}; linkedin: {exc}"})
            return
        checked.append({"name": "NVIDIA", "status": "checked", "method": "linkedin-fallback (workday blocked)",
                        "found_count": len(items), "error": f"workday: {workday_err}"})
        all_jobs.extend(items)

    run_check("GitLab", "greenhouse-api", lambda: check_greenhouse("gitlab", "GitLab", args.since))
    run_check("Figma", "greenhouse-api", lambda: check_greenhouse("figma", "Figma", args.since))
    run_check_nvidia()
    run_check("Google", "html+linkedin", lambda: check_google(seconds))
    run_check("Revolut", "api+linkedin", lambda: check_revolut(seconds))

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
