#!/usr/bin/env python3
"""How the SerpApi quota is spent (free plan: 250 searches a month, about 8 a day). Used by fetch_api_jobs.py.

Checked on the real API:
- Google Jobs (engine=google_jobs) has data only for some countries (listed in `SERP_GL` of fetch_api_jobs.py; check your
  own places before adding them: for some countries it is empty or `gl` is refused), and a query without a place goes to the US.
- Google search (engine=google) of the job-board sites with titles and `tbs=qdr:w` returns fresh postings with dates.
- Google search of the job-board sites with a company name finds its board when it has one (Kraken, Deel), among noise.

Strategies, in the order they take the day's budget:
  jobs   - Google Jobs for the places where it has data (`SERP_GL` countries), title group x place, in rotation (JOBS_PER_DAY);
  boards - Google search of the job-board sites for a title group and a place, past week, in rotation (at least BOARDS_MIN);
  scout  - Google search for the public board of a company that has none (one company per search, mandatory ones first);
           a verified board goes into companies.json and is read for free every day after (fetch_company_ats.py).
           What is left after `jobs` and BOARDS_MIN goes here while companies are left to scout, then to `boards`.
Budget of a run = min(the site's limit minus what was spent today, searches left / days until the quota renews).
Rotation state: data/serpapi-state.json, "rotation" {query key: last run date, a week later when it found
nothing}. The key is the query content, so editing places or titles on the site does not reset it. The same file counts today's searches ("today"); it is saved
before every search, so a run that is killed still counts what it spent. Scouting state: `ats_scouted` date on the company.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from ats_common import ADAPTERS, LEGAL_RE, LINK_PATTERNS, NO_GUESS, NOT_SLUGS, http_json as ats_json, name_matches, norm, verify_board

REPO_ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = REPO_ROOT / "data" / "serpapi-state.json"  # written by fetch_api_jobs.py after every search
COMPANIES_PATH = REPO_ROOT / "data" / "companies.json"

JOBS_PER_DAY = 2
BOARDS_MIN = 2
SCOUT_AGAIN_DAYS = 90
ROTATION_KEEP_DAYS = 60
EMPTY_WAIT_DAYS = 7  # a rotation query that found nothing is recorded as run this many days later, so it comes round less often
SITES = ("boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io", "jobs.lever.co", "jobs.eu.lever.co", "jobs.ashbyhq.com", "apply.workable.com",
         "jobs.smartrecruiters.com", "recruitee.com", "jobs.personio.com", "jobs.personio.de")
SITE_FILTER = "(" + " OR ".join(f"site:{s}" for s in SITES) + ")"
# place on the site -> words for a Google query (Google treats them as a hint only: the board says where the job is)
PLACE_WORDS = {"european union": ["Europe", "EU"], "remote": ["Remote"]}
LABELS = {"jobs": "Google Jobs", "boards": "Доски вакансий", "scout": "Разведка досок"}
BOARD_SOURCE = "Google: доски вакансий (SerpApi)"


# ---------- quota ----------

def account(key: str) -> dict[str, Any]:
    """SerpApi account: searches left in this plan period and the day it renews. Free: not counted as a search."""
    d = ats_json("https://serpapi.com/account.json?" + urllib.parse.urlencode({"api_key": key}), 20)
    left = d.get("plan_searches_left", d.get("total_searches_left"))
    return {"left": left if isinstance(left, int) else None, "per_month": d.get("searches_per_month"),
            "used": d.get("this_month_usage"), "renews": str(d.get("plan_renewal_date") or "")[:10]}


def day_budget(limit: int, spent_today: int, acc: dict[str, Any] | None, today: date) -> int:
    """Searches this run may spend. Without account data only the site's limit counts."""
    day = limit
    if acc and isinstance(acc.get("left"), int):
        try:
            renews = date.fromisoformat(acc["renews"])
            days = max(1, (renews - today).days)
        except (KeyError, TypeError, ValueError):
            days = 30 - today.day + 1 if today.day <= 30 else 1
        day = min(day, (max(0, acc["left"]) + spent_today) // days)  # the day's share counts what today already spent
    return max(0, day - spent_today)


def read_state(path: Path = STATE_PATH, today: str = "") -> tuple[dict[str, str], int]:
    """(rotation {key: last run date}, searches already spent today)."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, 0
    if not isinstance(d, dict):
        return {}, 0
    rot = d.get("rotation") if isinstance(d.get("rotation"), dict) else {}
    day = d.get("today") if isinstance(d.get("today"), dict) else {}
    spent = int(day.get("requests", 0) or 0) if day.get("date") == today else 0
    return {str(k): str(v) for k, v in rot.items()}, spent


def save_state(path: Path, today: date, spent: int, rotation: dict[str, str]) -> None:
    """Replace the state file in one step; rotation entries older than ROTATION_KEEP_DAYS are dropped."""
    cutoff = (today - timedelta(days=ROTATION_KEEP_DAYS)).isoformat()
    data = {"today": {"date": today.isoformat(), "requests": spent},
            "rotation": dict(sorted((k, v) for k, v in rotation.items() if v >= cutoff))}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


# ---------- the plan of a run ----------

def title_words(keywords: str) -> str:
    """'Head of Product OR Product Director' -> '("Head of Product" OR "Product Director")'."""
    parts = [p.strip().strip('"') for p in re.split(r"\s+OR\s+", keywords) if p.strip().strip('"')]
    return "(" + " OR ".join(f'"{p}"' for p in parts) + ")"


def place_words(location: str) -> str:
    words = PLACE_WORDS.get(location.strip().lower()) or [w.strip() for w in location.split(",") if w.strip()]
    return "(" + " OR ".join(f'"{w}"' if " " in w else w for w in words) + ")"


def alias(company: dict[str, Any]) -> str:
    """A Latin name for a company named in another alphabet (Бета -> betacorp), from its careers site."""
    if str(company.get("name", "")).isascii():
        return ""
    host = urllib.parse.urlparse(str(company.get("careers_url") or "")).hostname or ""
    labels = [x for x in host.split(".") if x not in ("www", "careers", "career", "jobs")]
    return labels[0] if len(labels) >= 2 and len(labels[0]) >= 3 else ""


def scout_pool(companies: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Companies without a readable board that were not scouted lately, mandatory ones first."""
    out = []
    for c in companies:
        if not isinstance(c, dict) or c.get("ats") not in (None, "", "none") or c.get("ats_manual") or c.get("skip_ats"):
            continue
        name = str(c.get("name", "")).strip()
        if not c.get("doc_id") or len(name) < 2 or not (name.isascii() or alias(c)):
            continue
        try:
            if (today - date.fromisoformat(str(c.get("ats_scouted")))).days < SCOUT_AGAIN_DAYS:
                continue
        except ValueError:
            pass
        out.append(c)
    return sorted(out, key=lambda c: not c.get("must_check"))  # stable: file order inside each group


def plan(cfg: dict[str, Any], budget: int, rotation: dict[str, str], companies: list[dict[str, Any]], today: date,
         has_jobs_data: Callable[[str], bool]) -> list[dict[str, Any]]:
    """Queries for this run: dicts with strategy, keywords, location, key (+ company for scouting)."""
    groups = [g["keywords"] for g in cfg.get("search_titles", []) if g.get("enabled")]
    places = [p["location"] for p in cfg.get("places", []) if p.get("enabled") and p.get("where") in ("both", "google")]

    def oldest(rows: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
        order = sorted(range(len(rows)), key=lambda i: (rotation.get(rows[i]["key"], ""), i))  # never run first, then page order
        return [rows[i] for i in order[:max(0, n)]]

    jobs = [{"strategy": "jobs", "keywords": g, "location": p, "key": f"jobs|{p}|{g}"} for p in places if has_jobs_data(p) for g in groups]
    boards = [{"strategy": "boards", "keywords": g, "location": p, "key": f"boards|{p}|{g}"} for p in places for g in groups]
    pool = scout_pool(companies, today)
    out = oldest(jobs, min(JOBS_PER_DAY, budget))
    rest = budget - len(out)
    n_scout = min(len(pool), max(0, rest - min(BOARDS_MIN, len(boards))))
    out += oldest(boards, rest - n_scout)
    out += [{"strategy": "scout", "keywords": c["name"], "location": "", "key": f"scout|{c.get('doc_id') or c['name']}",
             "company": c} for c in pool[:n_scout]]
    return out


# ---------- Google search (engine=google) ----------

def google(key: str, q: str, fetch: Callable[..., Any], **extra: str) -> list[dict[str, Any]]:
    params = {"engine": "google", "q": q, "hl": "en", "num": "20", "api_key": key, **extra}
    d = fetch("https://serpapi.com/search.json?" + urllib.parse.urlencode(params))
    if d.get("error") and "hasn't returned any results" not in str(d["error"]):
        raise RuntimeError(str(d["error"])[:150])
    return [r for r in d.get("organic_results") or [] if isinstance(r, dict) and r.get("link")]


ASHBY_SLUG = re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9][A-Za-z0-9._-]{0,60})", re.I)  # Ashby names may hold a dot: kraken.com
EU_LEVER = re.compile(r"jobs\.eu\.lever\.co/([A-Za-z0-9][A-Za-z0-9_-]{0,60})", re.I)


def board_of(link: str) -> tuple[str, str] | None:
    """(ats, slug) of a job-board link, or None."""
    m = ASHBY_SLUG.search(link)
    if m:
        return "ashby", m.group(1).rstrip(".")
    m = EU_LEVER.search(link)  # the EU board is read through the same Lever API
    if m:
        return "lever", m.group(1)
    for ats, rx in LINK_PATTERNS:
        m = rx.search(link)
        if m and m.group(1).lower() not in NOT_SLUGS:
            return ats, m.group(1)
    return None


def posting_id(link: str) -> str:
    """The part of a posting link that the board's own job URL also holds (job number, UUID or short code)."""
    path = [p for p in urllib.parse.urlparse(link).path.split("/") if p and p not in ("apply", "application")]
    if len(path) < 2:
        return ""
    m = re.match(r"(\d{6,})-", path[-1])  # SmartRecruiters: 744000012345678-head-of-product -> the number
    pid = m.group(1) if m else path[-1]
    # a posting id holds a digit (job number, UUID, short code); recruitee uses a title slug after /o/
    return pid if re.search(r"\d", pid) or (len(path) >= 2 and path[-2] == "o") else ""


def company_from(google_title: str, job_title: str, slug: str) -> str:
    """'Head of Product @ Orbit Labs' / 'Jobgether - Product Director' -> the company; else the board name."""
    t = re.sub(r"\s*[-|]\s*(Jobs|Application)\s*$", "", google_title.strip(), flags=re.I)
    t = re.sub(r"^Job Application for .+? at ", "", t, flags=re.I)
    if " @ " in t:
        return t.split(" @ ", 1)[1].strip()
    jt = norm(job_title)
    rest = [p.strip() for p in re.split(r"\s+[-–|]\s+", t)
            if p.strip() and norm(p) and not (norm(p) in jt or jt in norm(p))]  # «Head of Product (Remote)» is the title, not the company
    if rest and len(rest[0]) <= 60:
        return rest[0]
    return re.sub(r"[-_.]+", " ", slug).strip().title()


def board_jobs(key: str, q: dict[str, Any], fetch: Callable[..., Any], board_cache: dict[tuple[str, str], Any]) -> list[dict[str, str]]:
    """Postings found by Google, confirmed on the board itself: real title, place and date; closed ones drop out."""
    query = f"{title_words(q['keywords'])} {place_words(q['location'])} {SITE_FILTER}"
    out = []
    for r in google(key, query, fetch, tbs="qdr:w"):
        b, pid = board_of(r["link"]), posting_id(r["link"])
        if not b or not pid or len(pid) < 4:
            continue
        if b not in board_cache:
            try:
                board_cache[b] = ADAPTERS[b[0]](b[1])
            except Exception:  # noqa: BLE001  (board gone or not public: the posting is not confirmed)
                board_cache[b] = []
        hit = next((j for j in board_cache[b] if pid in str(j.get("url", ""))), None)
        if not hit:
            continue
        out.append({"title": str(hit["title"]).strip(), "company": company_from(str(r.get("title", "")), str(hit["title"]), b[1]),
                    "location": str(hit.get("location") or ""), "posted": str(hit.get("posted") or ""), "url": str(hit["url"]),
                    "source": BOARD_SOURCE, "_board": f"{b[0]}/{b[1]}"})
    return out


def slug_is_name(slug: str, names: list[str]) -> bool:
    s = norm(slug.split(".")[0])
    return any(s and s == norm(LEGAL_RE.sub("", n)) for n in names)


def verify_found(ats: str, slug: str, names: list[str]) -> tuple[bool, str]:
    """Is this board (found by Google, not linked from the company's site) really the company's?
    Same checks as a guessed board in detect_ats.py; a board named exactly like the company also passes."""
    if ats in NO_GUESS:  # Workable punishes wrong names, SmartRecruiters answers for any: only the exact name
        if not slug_is_name(slug, names):
            return False, "name differs"
        if ats == "workable":
            d = ats_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
            return bool(d.get("name") or d.get("jobs")), "board named like the company"
        d = ats_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1")
        return d.get("totalFound", 0) > 0, "board named like the company"
    for n in names:
        try:
            ok, note = verify_board(ats, slug, n, trusted=False)
        except Exception:  # noqa: BLE001
            ok, note = False, ""
        if ok:
            return True, note
    # Greenhouse, Recruitee and Personio name the board's owner: a different name there is a different company
    # (boards.greenhouse.io/bolt may be «Bolt Financial»). Lever and Ashby name nobody: an exact name is enough.
    if ats in ("lever", "ashby") and slug_is_name(slug, names):
        ADAPTERS[ats](slug)  # raises when there is no such board
        return True, "board named like the company"
    return False, "name differs"


def scout(key: str, q: dict[str, Any], fetch: Callable[..., Any]) -> dict[str, Any]:
    """Find the public board of one company. Returns {"ats", "slug", "note"} or {} when none is verified."""
    c = q["company"]
    names = [str(c["name"])] + ([alias(c)] if alias(c) else [])
    query = "(" + " OR ".join(f'"{n}"' for n in names) + f") {SITE_FILTER}"
    tried: list[tuple[str, str]] = []
    for r in google(key, query, fetch):
        b = board_of(r["link"])
        if not b or b in tried:
            continue
        tried.append(b)
        if len(tried) > 3:
            break
        try:
            ok, note = verify_found(b[0], b[1], [n for n in names if n.isascii()])
        except Exception:  # noqa: BLE001
            continue
        if ok:
            return {"ats": b[0], "slug": b[1], "note": f"found via Google (SerpApi): {note}"}
    return {}
