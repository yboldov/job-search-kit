#!/usr/bin/env python3
"""Shared code for detect_ats.py and fetch_company_ats.py: public job boards of 7 ATS.

ATS = the hiring system a company uses. Each one has a free public list of open jobs.
Python stdlib only. Every adapter returns jobs as dicts: title, location, posted (YYYY-MM-DD or ""), url.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Callable

import deadline
from fetch_linkedin_guest import is_excluded_location  # noqa: F401  (re-exported)
from fetch_mandatory_ats import in_window, parse_iso_date  # noqa: F401
from search_config import is_target_title  # noqa: F401

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ATS_LABELS = {
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "workable": "Workable",
    "smartrecruiters": "SmartRecruiters",
    "recruitee": "Recruitee",
    "personio": "Personio",
}
# Systems where a wrong request is punished (Workable blocks after a few 404, SmartRecruiters
# answers 200 for any name): the slug is taken only from a link on the careers page.
NO_GUESS = ("workable", "smartrecruiters")

SLUG = r"([A-Za-z0-9][A-Za-z0-9_-]{0,60})"
# (ats, regex over page HTML). First group = slug.
LINK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?" + SLUG, re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/" + SLUG, re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/" + SLUG, re.I)),
    ("workable", re.compile(r"apply\.workable\.com/" + SLUG, re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/" + SLUG, re.I)),
    ("recruitee", re.compile(r"//" + SLUG + r"\.recruitee\.com", re.I)),
    ("personio", re.compile(r"//" + SLUG + r"\.jobs\.personio\.(?:de|com)", re.I)),
]
NOT_SLUGS = {"j", "oneclick-ui", "embed", "api", "v1", "www", "static", "assets", "jobs", "careers", "widget", "company", "careers-page"}


def http_get(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/html,*/*"})
    with urllib.request.urlopen(req, timeout=deadline.timeout(timeout)) as resp:
        return resp.read().decode("utf-8", errors="replace")


def http_json(url: str, timeout: int = 20) -> Any:
    return json.loads(http_get(url, timeout))


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def ms_to_date(ms: Any) -> str:
    if isinstance(ms, (int, float)) and ms > 0:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat()
    return ""


# ---------- adapters: slug -> list of jobs ----------

def greenhouse_jobs(slug: str) -> list[dict[str, Any]]:
    data = http_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    return [
        {
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "posted": parse_iso_date(j.get("first_published") or j.get("updated_at")),
            "url": j.get("absolute_url", ""),
        }
        for j in data.get("jobs", [])
    ]


def lever_raw(slug: str) -> list[dict[str, Any]]:
    data = http_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    return data if isinstance(data, list) else []


def lever_jobs(slug: str) -> list[dict[str, Any]]:
    return [
        {
            "title": j.get("text", ""),
            "location": (j.get("categories") or {}).get("location", "") or "",
            "posted": ms_to_date(j.get("createdAt")),
            "url": j.get("hostedUrl", ""),
        }
        for j in lever_raw(slug)
    ]


def ashby_raw(slug: str) -> list[dict[str, Any]]:
    return http_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").get("jobs", [])


def ashby_jobs(slug: str) -> list[dict[str, Any]]:
    return [
        {
            "title": j.get("title", ""),
            "location": j.get("location", "") or "",
            "posted": parse_iso_date(j.get("publishedAt")),
            "url": j.get("jobUrl", ""),
        }
        for j in ashby_raw(slug)
        if j.get("isListed", True)
    ]


def workable_jobs(slug: str) -> list[dict[str, Any]]:
    data = http_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    out = []
    for j in data.get("jobs", []):
        loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
        out.append(
            {
                "title": j.get("title", ""),
                "location": loc,
                "posted": parse_iso_date(j.get("published_on") or j.get("created_at")),
                "url": j.get("url") or j.get("shortlink", ""),
            }
        )
    return out


def smartrecruiters_jobs(slug: str) -> list[dict[str, Any]]:
    data = http_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")
    out = []
    for j in data.get("content", []):
        loc = j.get("location") or {}
        place = ", ".join(x for x in (loc.get("city"), str(loc.get("country", "")).upper()) if x)
        if loc.get("remote"):
            place = (place + ", Remote").strip(", ")
        out.append(
            {
                "title": j.get("name", ""),
                "location": place,
                "posted": parse_iso_date(j.get("releasedDate")),
                "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id', '')}",
            }
        )
    return out


def recruitee_raw(slug: str) -> list[dict[str, Any]]:
    return http_json(f"https://{slug}.recruitee.com/api/offers/").get("offers", [])


def recruitee_jobs(slug: str) -> list[dict[str, Any]]:
    return [
        {
            "title": j.get("title", ""),
            "location": j.get("location", "") or ", ".join(x for x in (j.get("city"), j.get("country")) if x),
            "posted": parse_iso_date(j.get("published_at") or j.get("created_at")),
            "url": j.get("careers_url", ""),
        }
        for j in recruitee_raw(slug)
    ]


def personio_raw(slug: str) -> list[ET.Element]:
    raw = http_get(f"https://{slug}.jobs.personio.de/xml")
    if "<workzag-jobs" not in raw:
        raise ValueError("not a Personio XML board")
    return list(ET.fromstring(raw).findall("position"))


def personio_jobs(slug: str) -> list[dict[str, Any]]:
    out = []
    for p in personio_raw(slug):
        offices = [p.findtext("office") or ""] + [o.text or "" for o in p.findall("additionalOffices/office")]
        out.append(
            {
                "title": p.findtext("name") or "",
                "location": "; ".join(o for o in offices if o),
                "posted": parse_iso_date(p.findtext("createdAt")),
                "url": f"https://{slug}.jobs.personio.de/job/{p.findtext('id') or ''}",
            }
        )
    return out


ADAPTERS: dict[str, Callable[[str], list[dict[str, Any]]]] = {
    "greenhouse": greenhouse_jobs,
    "lever": lever_jobs,
    "ashby": ashby_jobs,
    "workable": workable_jobs,
    "smartrecruiters": smartrecruiters_jobs,
    "recruitee": recruitee_jobs,
    "personio": personio_jobs,
}


# ---------- verification: is this board really this company's? ----------

LEGAL_RE = re.compile(r"\b(?:inc|ltd|llc|gmbh|ag|sa|plc|limited|corp|corporation|group|co)\b\.?", re.I)


def name_matches(company: str, found: str) -> bool:
    """Same name after dropping legal suffixes; containment only for longer names (>=6 letters)."""
    a, b = norm(LEGAL_RE.sub("", company)), norm(LEGAL_RE.sub("", found))
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 6 and short in long_


def verify_board(ats: str, slug: str, company: str, trusted: bool) -> tuple[bool, str]:
    """Check that the board exists and belongs to `company`.

    `trusted` = the slug came from a link on the company's own careers page (only existence is checked,
    plus a name check where the API gives the name). Guessed slugs must pass a name check.
    Returns (ok, note).
    """
    how = "slug from careers page" if trusted else "slug guessed, name matched"
    if ats == "greenhouse":
        name = http_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}").get("name", "")
        if name_matches(company, name) or (trusted and not name):
            return True, how
        return (trusted, how + f"; board name «{name}»") if trusted else (False, f"board name «{name}» differs")
    if ats == "recruitee":
        offers = recruitee_raw(slug)
        name = offers[0].get("company_name", "") if offers else ""
        if name and name_matches(company, name):
            return True, how
        if trusted:
            return True, how + ("" if offers else "; board empty")
        return False, f"board name «{name or 'empty board'}» differs"
    if ats == "personio":
        pos = personio_raw(slug)
        name = (pos[0].findtext("subcompany") or "") if pos else ""
        if name and name_matches(company, name):
            return True, how
        if trusted:
            return True, how + ("" if pos else "; board empty")
        return False, f"board name «{name or 'empty board'}» differs"
    if ats in ("lever", "ashby"):
        raw = lever_raw(slug) if ats == "lever" else ashby_raw(slug)
        if not raw:
            return (True, how + "; board empty") if trusted else (False, "board empty, owner unknown")
        key = "descriptionPlain"
        rx = re.compile(r"\b" + re.escape(company) + r"\b", re.I)
        hits = sum(1 for j in raw[:10] if rx.search(str(j.get(key, ""))))
        if hits >= (1 if trusted else 2):
            return True, how if trusted else "slug guessed, name found in job text"
        return (True, how) if trusted else (False, "company name not found in job text")
    if ats == "workable":
        data = http_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
        return bool(data.get("name") or data.get("jobs")), how
    if ats == "smartrecruiters":
        data = http_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1")
        return data.get("totalFound", 0) > 0, how
    return False, "unknown ATS"


def find_links(html_text: str) -> list[tuple[str, str]]:
    """Board links found in a careers page: [(ats, slug)], first occurrence of each pair."""
    seen: list[tuple[str, str]] = []
    for ats, rx in LINK_PATTERNS:
        for m in rx.finditer(html_text):
            slug = m.group(1)
            if slug.lower() in NOT_SLUGS:
                continue
            if (ats, slug) not in seen:
                seen.append((ats, slug))
    return seen
