#!/usr/bin/env python3
"""Job search APIs as sources: SerpApi (Google Jobs, main), JSearch (reserve), Jooble and Careerjet (free extras).

Output has the same shape as fetch_aggregators.py plus `sources_skipped` (no key / switched off / not needed).
Keys are read from environment variables or from a KEY=value file outside the repository:
  SERPAPI_KEY, JSEARCH_KEY (RapidAPI), JOOBLE_KEY, CAREERJET_KEY
  file: $JOB_SEARCH_KEYS_FILE (default ~/.config/job-search/keys.env). Keys never go into the repository.
SerpApi follows its own plan (scripts/serpapi_plan.py): Google Jobs where it has data, Google search of the job-board
sites, and finding the boards of companies that have none; at most --max-queries a day (default: `limits.serpapi_queries`,
8) and never more than the quota left allows (0 means no SerpApi and no JSearch searches).
The enabled searches of data/search.json, in their order on the site (top first), go to Careerjet and Jooble (all of
them) and to JSearch (searches with a place, at most --max-reserve per run, default `limits.jsearch_reserve`;
--all: up to --max-queries).
Careerjet wants a Referer header: set JOB_SEARCH_SITE_URL to the address of your site.

Usage: python3 scripts/fetch_api_jobs.py --since 2026-11-26 [--max-queries 9] [--max-reserve 4] [--all]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import deadline
import search_config
import serpapi_plan
from detect_ats import save_results
from ats_common import in_window, is_excluded_location, is_target_title

KEY_NAMES = {"SerpApi": "SERPAPI_KEY", "JSearch": "JSEARCH_KEY", "Jooble": "JOOBLE_KEY", "Careerjet": "CAREERJET_KEY"}
KEYS_FILE_DEFAULT = str(Path.home() / ".config" / "job-search" / "keys.env")
SITE_URL_DEFAULT = "https://example.com/"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def load_keys() -> dict[str, str]:
    keys = {k: os.environ[k].strip() for k in ("SERPAPI_KEY", "JSEARCH_KEY", "JOOBLE_KEY", "CAREERJET_KEY") if os.environ.get(k, "").strip()}
    path = Path(os.environ.get("JOB_SEARCH_KEYS_FILE", KEYS_FILE_DEFAULT))
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                v = v.strip().strip("'\"")
                if v:  # an empty `KEY=` line is a placeholder, not a key
                    keys.setdefault(k.strip(), v)
    except OSError:
        pass
    return keys


def http_json(url: str, headers: dict[str, str] | None = None, body: dict[str, Any] | None = None, timeout: int = 25) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    if data:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=deadline.timeout(timeout)) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def ago_to_date(text: str) -> str:
    """'3 days ago' / '5 hours ago' -> YYYY-MM-DD; '' when unreadable."""
    m = re.match(r"\s*(\d+)\s*(hour|day|week|month)", text or "")
    if not m:
        return ""
    n, unit = int(m.group(1)), m.group(2)
    delta = {"hour": timedelta(hours=n), "day": timedelta(days=n), "week": timedelta(weeks=n), "month": timedelta(days=30 * n)}[unit]
    return (datetime.now(timezone.utc) - delta).date().isoformat()


def job(title: str, company: str, location: str, posted: str, url: str, source: str) -> dict[str, str]:
    c = lambda x: str(x or "").strip()  # APIs send null for missing fields
    return {"title": c(title), "company": c(company), "location": c(location), "posted": c(posted), "url": c(url), "source": source}


def iso_date(v: Any) -> str:
    """YYYY-MM-DD from an ISO or RFC-822 date; '' when unreadable (then the job is not cut by the window)."""
    t = str(v or "").strip()
    if re.match(r"\d{4}-\d{2}-\d{2}", t):
        return t[:10]
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(t).date().isoformat()
    except (TypeError, ValueError):
        return ""


# Country codes for the search location text (example geography: adjust to yours).
COUNTRY = [("germany", "de"), ("berlin", "de"), ("munich", "de"), ("netherlands", "nl"), ("amsterdam", "nl"),
           ("spain", "es"), ("madrid", "es"), ("barcelona", "es"), ("portugal", "pt"), ("lisbon", "pt"),
           ("united kingdom", "gb"), ("london", "gb"), ("switzerland", "ch"), ("zurich", "ch")]
SERP_TIMEOUT = 90  # an uncached Google Jobs search can take more than a minute
SERP_PARALLEL = 3
SERP_GL = {"de", "nl", "es", "pt", "gb", "ch"}  # countries where Google Jobs has data and SerpApi takes `gl`; check yours by hand: some countries are refused or empty


def country_of(location: str) -> str:
    low = location.lower()
    return next((c for name, c in COUNTRY if name in low), "")


def place_text(location: str) -> str:
    """The place for a query; "Worldwide" means no place."""
    return "" if search_config.is_worldwide(location) else location


def serp_fetch(url: str) -> Any:
    return http_json(url, timeout=SERP_TIMEOUT)


def has_jobs_data(location: str) -> bool:
    return country_of(location) in SERP_GL


def serpapi(key: str, s: dict[str, Any]) -> list[dict[str, str]]:
    params = {"engine": "google_jobs", "q": f"{s['keywords']} {place_text(s['location'])}".strip(), "chips": "date_posted:week", "hl": "en", "api_key": key}
    if country_of(s["location"]) in SERP_GL:
        params.update(location=s["location"], gl=country_of(s["location"]))
    d = serp_fetch("https://serpapi.com/search.json?" + urllib.parse.urlencode(params))
    if d.get("error") and "hasn't returned any results" not in str(d["error"]):
        raise RuntimeError(str(d["error"])[:150])
    out = []
    for r in d.get("jobs_results") or []:
        # the employer's or job site's page first: the Google share link is 600+ characters and opens only a Google card
        link = next((o.get("link") for o in r.get("apply_options") or [] if o.get("link")), "") or r.get("share_link") or ""
        posted = ago_to_date(str((r.get("detected_extensions") or {}).get("posted_at", "")))
        out.append(job(r.get("title", ""), r.get("company_name", ""), r.get("location", ""), posted, link, "Google Jobs (SerpApi)"))
    return out


def jsearch(key: str, s: dict[str, Any]) -> list[dict[str, str]]:
    """JSearch /search-v2 (the old /search is gone). Without `country` it searches the US only."""
    loc = place_text(s["location"])
    params = {"query": f"{s['keywords']} in {loc}" if loc else s["keywords"], "date_posted": "week"}
    if country_of(s["location"]):
        params["country"] = country_of(s["location"])
    d = http_json("https://jsearch.p.rapidapi.com/search-v2?" + urllib.parse.urlencode(params),
                  {"X-RapidAPI-Key": key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"})
    if d.get("status") not in (None, "OK") or d.get("error"):
        raise RuntimeError(str(d.get("error") or d.get("message") or d.get("status"))[:150])
    data = d.get("data") or {}
    rows = data.get("jobs", []) if isinstance(data, dict) else data
    out = []
    for r in rows or []:
        # job_country can be wrong: take the readable location
        loc = r.get("job_location") or ", ".join(x for x in (r.get("job_city"), r.get("job_state")) if x)
        posted = str(r.get("job_posted_at_datetime_utc") or "")[:10] or ago_to_date(str(r.get("job_posted_at") or ""))
        out.append(job(r.get("job_title", ""), r.get("employer_name", ""), loc, posted, r.get("job_apply_link", ""), "JSearch"))
    return out


def jooble(key: str, kw: str, loc: str) -> list[dict[str, str]]:
    d = http_json(f"https://jooble.org/api/{urllib.parse.quote(key, safe='')}", body={"keywords": kw, "location": place_text(loc), "page": 1})
    return [job(r.get("title", ""), r.get("company", ""), r.get("location", ""), str(r.get("updated", ""))[:10],
                r.get("link", ""), "Jooble") for r in d.get("jobs") or []]


def careerjet(key: str, kw: str, loc: str) -> list[dict[str, str]]:
    url = "https://search.api.careerjet.net/v4/query?" + urllib.parse.urlencode(
        {"locale_code": "en_GB", "keywords": kw, "location": place_text(loc), "sort": "date", "page_size": 50,
         "user_ip": "127.0.0.1", "user_agent": UA})
    auth = base64.b64encode(f"{key}:".encode()).decode()
    d = http_json(url, {"Authorization": f"Basic {auth}",
                       "Referer": os.environ.get("JOB_SEARCH_SITE_URL", "").strip() or SITE_URL_DEFAULT})  # Referer is required
    return [job(r.get("title", ""), r.get("company", ""), r.get("locations", ""), iso_date(r.get("date", "")),
                r.get("url", ""), "Careerjet") for r in d.get("jobs") or []]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-15")
    ap.add_argument("--max-queries", type=int, help="SerpApi searches a day; 0 also stops JSearch (default: set on the site)")
    ap.add_argument("--max-reserve", type=int, help="searches per run that JSearch may take over (default: set on the site)")
    ap.add_argument("--all", action="store_true", help="run JSearch for every search, not only as a reserve")
    ap.add_argument("--budget", type=float, default=0, help="stop after this many seconds and print what is found")
    args = ap.parse_args()
    deadline.start(args.budget)

    cfg = search_config.load()
    if args.max_queries is None:
        args.max_queries = cfg["limits"]["serpapi_queries"]
    if args.max_reserve is None:
        args.max_reserve = cfg["limits"]["jsearch_reserve"]
    disabled = set(cfg["disabled"])
    keys = load_keys()
    all_searches = [s for s in cfg["searches"] if s["enabled"] and s["where"] in ("both", "google")]  # page order = priority
    # SerpApi and JSearch have monthly quotas and are empty or US-only without a place: «Worldwide» goes to Careerjet and Jooble only
    searches = [s for s in all_searches if not search_config.is_worldwide(s["location"])][: args.max_queries]  # JSearch
    checked: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    cut: list[str] = []  # searches not run because of the time budget
    jobs: list[dict[str, str]] = []

    api_stats: dict[str, dict[str, Any]] = {}  # per API: requests, errors, raw results, and the same per search

    def search_id(q: dict[str, Any]) -> str:
        label = f"{serpapi_plan.LABELS[q['strategy']]}: " if q.get("strategy") in ("jobs", "boards") else ""
        return f"{label}{q['location']} | {q['keywords'][:40]}"

    lock = threading.Lock()  # the APIs run in parallel threads

    def bump(name: str, q: dict[str, Any], **kw: int) -> None:
        with lock:
            rows = [api_stats.setdefault(name, {})]
            if q.get("strategy") != "scout":  # one row per company would bury the searches
                rows.append(api_stats[name].setdefault("by_search", {}).setdefault(search_id(q), {}))
            if q.get("strategy"):
                rows.append(api_stats[name].setdefault("by_strategy", {}).setdefault(q["strategy"], {}))
            for d in rows:
                for k, v in kw.items():
                    d[k] = d.get(k, 0) + v

    def has(name: str, key_name: str) -> bool:
        if name in disabled:
            skipped.append(f"{name}: выключен на сайте")
            return False
        if key_name not in keys:
            skipped.append(f"{name}: нет ключа {key_name}")
            return False
        return True

    def call(name: str, key_name: str, fn: Any, s: dict[str, Any], stat: dict[str, Any]) -> list[dict[str, str]] | None:
        """One query; None on error. Errors never contain the key. Out of quota stops the source."""
        if stat.get("stop"):
            return None
        if deadline.expired():
            with lock:
                stat["cut"] = stat.get("cut", 0) + 1
            return None
        try:
            r = fn(keys[key_name], s)
            with lock:
                stat["worked"] = stat.get("worked", 0) + 1
            bump(name, s, requests=1, results=len(r))
            for j in r:
                j["_api"], j["_q"] = name, s  # removed before printing
            return r
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).replace(keys[key_name], "***").replace(urllib.parse.quote(keys[key_name], safe=""), "***")[:150]
            stat.setdefault("errors", []).append(msg)
            bump(name, s, requests=1, errors=1)
            if "429" in msg or "quota" in msg.lower() or "limit" in msg.lower():
                stat["stop"] = True
            return None

    def finish(name: str, stat: dict[str, Any], total: int) -> None:
        if stat.get("cut"):
            cut.append(f"{name}: не успели {stat['cut']} из {total} поисков (лимит времени)")
        if stat.get("worked", 0) == 0 and stat.get("errors"):
            failed.append(f"{name}: {stat['errors'][0]}")
        elif stat.get("worked", 0):
            checked.append(name)
            if stat.get("errors"):
                skipped.append(f"{name}: часть запросов не прошла ({stat['errors'][0]})")

    # SerpApi follows its plan (serpapi_plan.py); JSearch takes the searches with a place (at most --max-reserve,
    # or up to --max-queries with --all). SerpApi searches are slow, so a few run at once; the rest run beside them.
    serp_on, js_on = has("SerpApi", "SERPAPI_KEY") and args.max_queries > 0, has("JSearch", "JSEARCH_KEY")
    st_serp: dict[str, Any] = {}
    st_js: dict[str, Any] = {}
    today = datetime.now(timezone.utc).date()  # the day of the daily run (UTC)
    serp_info: dict[str, Any] = {}
    serp_queries: list[dict[str, Any]] = []
    companies: list[dict[str, Any]] = []
    if serp_on:
        rotation, spent_today = serpapi_plan.read_state(serpapi_plan.STATE_PATH, today.isoformat())
        try:
            acc = serpapi_plan.account(keys["SERPAPI_KEY"])
        except Exception as exc:  # noqa: BLE001  (the plan then trusts the site's limit only)
            acc = None
            skipped.append("SerpApi: остаток квоты не узнали (" + str(exc).replace(keys["SERPAPI_KEY"], "***")[:80] + ")")
        try:
            companies = json.loads(serpapi_plan.COMPANIES_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            companies = []
        budget = serpapi_plan.day_budget(args.max_queries, spent_today, acc, today)
        serp_queries = serpapi_plan.plan(cfg, budget, rotation, companies if isinstance(companies, list) else [], today, has_jobs_data)
        serp_info = {"budget": budget, "spent_today_before": spent_today, "account": acc, "rotation": {}, "scouted": [],
                     "boards_found": [], "new_boards": []}
        if not serp_queries:
            skipped.append("SerpApi: на сегодня запросов не осталось" if not budget else "SerpApi: нечего искать")
    serp_state = {"spent": serp_info.get("spent_today_before", 0), "rotation": dict(rotation) if serp_on else {}}
    board_cache: dict[tuple[str, str], Any] = {}

    def count_search() -> None:
        """Saved before the search: a killed run still counts what it spent, so the next run does not spend it again."""
        with lock:
            serp_state["spent"] += 1
            try:
                serpapi_plan.save_state(serpapi_plan.STATE_PATH, today, serp_state["spent"], serp_state["rotation"])
            except OSError as exc:
                skipped.append(f"SerpApi: состояние не сохранилось ({exc})")
    scout_results: dict[str, dict[str, Any]] = {}

    def serp_run(key: str, q: dict[str, Any]) -> list[dict[str, str]]:
        count_search()
        if q["strategy"] == "jobs":
            r = serpapi(key, q)
        elif q["strategy"] == "boards":
            r = serpapi_plan.board_jobs(key, q, serp_fetch, board_cache)
        else:
            found = serpapi_plan.scout(key, q, serp_fetch)
            with lock:
                scout_results[q["key"]] = found
            bump("SerpApi", q, boards_found=1 if found else 0)
            r = []
        with lock:  # a search that found nothing waits a week longer for its next turn
            later = today + timedelta(days=0 if r or q["strategy"] == "scout" else serpapi_plan.EMPTY_WAIT_DAYS)
            serp_info["rotation"][q["key"]] = serp_state["rotation"][q["key"]] = later.isoformat()
            try:
                serpapi_plan.save_state(serpapi_plan.STATE_PATH, today, serp_state["spent"], serp_state["rotation"])
            except OSError:
                pass  # count_search already said so
        return r

    free = [(name, key_name, fn, {}) for name, key_name, fn in (
        ("Careerjet", "CAREERJET_KEY", lambda k, q: careerjet(k, q["keywords"], q["location"])),
        ("Jooble", "JOOBLE_KEY", lambda k, q: jooble(k, q["keywords"], q["location"])),
    ) if has(name, key_name)]

    def run_all(name: str, key_name: str, fn: Any, stat: dict[str, Any]) -> list[dict[str, str]]:
        return [j for s in all_searches for j in call(name, key_name, fn, s, stat) or []]

    serp_jobs: list[dict[str, str]] = []
    js_jobs: list[dict[str, str]] = []
    js_used = 0
    with ThreadPoolExecutor(max_workers=SERP_PARALLEL) as serp_pool, ThreadPoolExecutor(max_workers=3) as free_pool:
        free_runs = [free_pool.submit(run_all, *args_) for args_ in free]
        serp_runs = [serp_pool.submit(call, "SerpApi", "SERPAPI_KEY", serp_run, q, st_serp) for q in serp_queries]
        cap = len(searches) if (args.all or not serp_on) else args.max_reserve
        for s in searches[:cap] if js_on else []:  # in page order: the reserve goes to the most important searches
            if st_js.get("stop"):
                break
            if not deadline.expired():
                js_used += 1
            js_jobs.extend(call("JSearch", "JSEARCH_KEY", jsearch, s, st_js) or [])
        for run_ in serp_runs:
            serp_jobs.extend(run_.result() or [])
        free_jobs = [r.result() for r in free_runs]
    if serp_on:
        finish("SerpApi", st_serp, len(serp_queries))
    finish("JSearch", st_js, len(searches))
    if js_on and not js_used and not st_js.get("cut"):
        skipped.append("JSearch: 0 поисков за запуск (настройка)" if args.max_queries <= 0 or args.max_reserve <= 0 else "JSearch: нет поисков с местом")
    info_reserve = js_used
    jobs.extend(serp_jobs + js_jobs)
    for (name, _, _, stat), found in zip(free, free_jobs):
        finish(name, stat, len(all_searches))
        jobs.extend(found)

    if scout_results:  # boards found by Google: read for free from now on (fetch_company_ats.py)
        changed = []
        for q in serp_queries:
            if q["strategy"] != "scout" or q["key"] not in scout_results:
                continue
            c, found = {"doc_id": q["company"].get("doc_id"), "ats_scouted": today.isoformat()}, scout_results[q["key"]]
            if found:
                c.update(ats=found["ats"], ats_slug=found["slug"], ats_note=found["note"], ats_checked=today.isoformat())
                serp_info["boards_found"].append(f"{q['company']['name']}: {found['ats']}/{found['slug']}")
            serp_info["scouted"].append(q["company"]["name"])
            changed.append(c)
        # only the fields this run decided: nothing found -> only the date, so edits made meanwhile on the site stay
        found_rows = [c for c in changed if "ats" in c]
        if found_rows:
            save_results(found_rows, serpapi_plan.COMPANIES_PATH, ("ats_scouted", "ats_checked", "ats", "ats_slug", "ats_note"))
        if len(found_rows) < len(changed):
            save_results([c for c in changed if "ats" not in c], serpapi_plan.COMPANIES_PATH, ("ats_scouted",))
    known = {(str(c.get("ats")), str(c.get("ats_slug", "")).lower()) for c in companies if isinstance(c, dict)}
    for j in serp_jobs:
        b = j.pop("_board", "")
        ats, _, slug_ = b.partition("/")
        if b and (ats, slug_.lower()) not in known and is_target_title(j["title"]) and not is_excluded_location(j["location"]):
            known.add((ats, slug_.lower()))
            serp_info["new_boards"].append(f"{j['company']} ({b})")

    seen: dict[str, dict[str, str]] = {}
    for j in jobs:
        if not j["url"] or not is_target_title(j["title"]) or is_excluded_location(j["location"]):
            continue
        if j["posted"] and not in_window(j["posted"], args.since):
            continue
        if j["url"] not in seen:
            seen[j["url"]] = j
            bump(j["_api"], j["_q"], relevant=1)
    for j in seen.values():
        j.pop("_api", None)
        j.pop("_q", None)
    print(json.dumps({"since": args.since, "queries": len(searches), "free_queries": len(all_searches), "reserve_queries": info_reserve, "serpapi": serp_info, "sources_checked": checked, "sources_failed": failed,
                      "sources_skipped": skipped, "sources_cut": cut, "api_stats": api_stats, "keys_set": {n: k in keys for n, k in KEY_NAMES.items()}, "count": len(seen), "jobs": list(seen.values())}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
