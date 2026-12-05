#!/usr/bin/env python3
"""One entry point for the daily run: collects candidates from every source and keeps source health.

Subcommands (all print compact JSON / lines; none of them needs a model):

  collect [--since YYYY-MM-DD] [--page N]
      Runs every collector (LinkedIn alerts from Gmail, LinkedIn public search, mandatory companies,
      aggregators, career sites of the other companies), merges the results, drops jobs already in
      data/jobs.json, saves the candidate list to a temp file and prints a summary plus page 1 of the
      candidates. Updates data/source-health.json (last success per source, consecutive failures).
      Collectors run in parallel (the two that read LinkedIn one after the other) inside one time budget
      (--budget seconds, default below the agent's 10-minute command limit). A slow script stops early and
      keeps what it found; results and health are saved after every collector. `info.seconds` has the
      duration of each collector.
  show --page N
      Prints another page of the saved candidate list (no new requests).
  describe URL_OR_ID [...]   (or --stdin with a JSON list)
      Full description text of shortlisted jobs (scripts/describe_jobs.py): LinkedIn jobs-guest API with
      backoff on HTTP 429, up to 5000 characters printed per job, status ok / truncated / fetch_failed.
  record [--web-queries N --web-results M --web-failed]
      Writes today's data/runs.json entry from the collect summary and data/jobs.json (new_jobs,
      must_checked, sources_checked / failed incl. the web search). Run it after add-jobs, before finish.
  finish
      After the agent has saved jobs and companies: detect_ats.py (new companies only),
      check_closed.py, build_tracker.py, then `git add` + `git commit` of the data files.
      Never pulls or pushes (publishing the commits is set up separately). Also prints `notification`:
      the fixed lines of the final message (scripts/daily_report.py).
  prefilter-report [--days 7]
      Shadow mode of the title pre-filter: what the script would have rejected vs what the agent saved.

`collect` and `finish` hold a lock: a second one started while one runs exits at once with an error.

Source health file (data/source-health.json) is read by the site's «Поиск» section.
Stdlib only. Usage: python3 scripts/run_sources.py collect
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import daily_report  # noqa: E402
import deadline  # noqa: E402
import describe_jobs  # noqa: E402
import search_config  # noqa: E402
import serpapi_plan  # noqa: E402
import tracker  # noqa: E402

REPO_ROOT = tracker.REPO_ROOT
HEALTH_PATH = tracker.DATA_DIR / "source-health.json"
CANDIDATES_PATH = Path(tempfile.gettempdir()) / "job-search-candidates.json"
LOCK_PATH = Path(tempfile.gettempdir()) / "job-search-run.lock"
PAGE_SIZE = 50
ALERT_AFTER = 3  # consecutive failed runs before a Telegram line
REMIND_EVERY = 7  # then a reminder once a week
COLLECT_BUDGET = 480  # seconds for all collectors together; the agent's command limit is 600
GRACE = 20  # a script with --budget stops this much before it would be killed, to print its results
MIN_SECONDS = 5  # with less than this left a collector is not started
FINISH_BUDGETS = {"detect_ats": 150, "check_closed": 240}  # `finish` has to fit into the same 600 seconds
FINISH_GRACE = 45  # detect_ats may need this long to finish the company it is on
LOCK = threading.Lock()  # held by a collector except while its script runs: health and summary are shared
DATA_FILES = ["data/jobs.json", "data/runs.json", "data/companies.json", "data/source-health.json", "data/serpapi-state.json",
              "TRACKER.md", "docs/index.html"]


def run_cmd(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    # own process group: on timeout the script's children (node -> gog) die too and cannot hold the pipes
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=REPO_ROOT, start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except BaseException as exc:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.communicate()
        if not isinstance(exc, subprocess.TimeoutExpired):
            raise
        return 124, "", f"timeout after {int(timeout)}s"
    return p.returncode, out, err


def run_json(cmd: list[str], timeout: float) -> dict[str, Any]:
    code, out, err = run_cmd(cmd, timeout)
    if code != 0:
        raise RuntimeError((err or out).strip()[-300:] or f"exit {code}")
    return json.loads(out)


def slug(name: str) -> str:
    """Stable source id: lowercase, non-letters to dashes ("Сайт компании: Example" -> "сайт-компании-example")."""
    return re.sub(r"[^\w]+", "-", name.lower()).strip("-")


class Health:
    """Per-source record in data/source-health.json: {source_id: {label, group, last_success, last_attempt,
    fails_in_row, last_error}}; timestamps are ISO. Read by the site's «Поиск» section."""

    def __init__(self, today: str) -> None:
        self.today = today
        self.sources: dict[str, dict[str, Any]] = {}
        if HEALTH_PATH.exists():
            try:
                self.sources = json.loads(HEALTH_PATH.read_text(encoding="utf-8"))
            except ValueError:
                self.sources = {}
        self.alerts: list[str] = []
        self.checked: list[str] = []
        self.failed: list[str] = []

    def _now(self) -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def ok(self, name: str, group: str, sid: str | None = None, quiet: bool = False) -> None:
        s = self.sources.setdefault(sid or slug(name), {})
        now = self._now()
        s.update(label=name, group=group, last_success=now, last_attempt=now, fails_in_row=0, last_error="")
        if not quiet:
            self.checked.append(name)

    def fail(self, name: str, group: str, error: str, sid: str | None = None, quiet: bool = False) -> None:
        s = self.sources.setdefault(sid or slug(name), {})
        n = int(s.get("fails_in_row", 0))
        if str(s.get("last_attempt", ""))[:10] != self.today:  # a second run on the same day is not a new failure
            n += 1
        s.update(label=name, group=group, last_attempt=self._now(), fails_in_row=n, last_error=error[:200])
        s.setdefault("last_success", "")
        if not quiet:
            self.failed.append(f"{name}: {error[:120]}")
        if n >= ALERT_AFTER and (n - ALERT_AFTER) % REMIND_EVERY == 0 and str(s.get("alerted", ""))[:10] != self.today:
            s["alerted"] = self.today
            since = str(s.get("last_success") or "")[:10] or "никогда"
            self.alerts.append(f"{name}: не работает {n} запусков подряд, последний успех {since} ({error[:80]})")

    def note(self, message: str) -> None:
        """A line for the report about a source that worked only partly."""
        self.failed.append(message)

    def save(self) -> None:
        HEALTH_PATH.write_text(json.dumps(dict(sorted(self.sources.items())), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def norm(job: dict[str, Any], source: str = "") -> dict[str, str]:
    return {
        "title": str(job.get("title") or job.get("subject") or ""),
        "company": str(job.get("company") or ""),
        "location": str(job.get("location") or ""),
        "posted": str(job.get("posted") or ""),
        "url": str(job.get("url") or ""),
        "source": str(job.get("source") or source),
    }


class Ctx:
    """What a collector gets: the window, helpers and the health/summary recorders."""

    def __init__(self, since: str, today: str, seconds: int, new_must: list[str], health: Health) -> None:
        self.since, self.today, self.seconds, self.new_must = since, today, seconds, new_must
        self.health = health
        self.info: dict[str, Any] = {}
        self.py = sys.executable
        self.api_stats: dict[str, Any] = {}
        self.detail: dict[str, tuple[int, str]] = {}  # source id -> (found this run, short text for the site)
        self.handled = False  # collector already wrote its own health record
        self.deadline = float("inf")  # time.monotonic() value by which this collector's scripts must end

    def run(self, cmd: list[str], cap: float = COLLECT_BUDGET, budget: bool = True) -> dict[str, Any]:
        """Run a fetch script within the time left. `budget=True` also tells the script to stop by itself."""
        left = min(cap, self.deadline - time.monotonic())
        if left < MIN_SECONDS:
            raise RuntimeError("не запущен: лимит времени исчерпан")
        if budget:
            cmd = [*cmd, "--budget", str(int(max(left - GRACE, left / 2)))]
        LOCK.release()
        try:
            return run_json(cmd, left)
        finally:
            LOCK.acquire()


# Source registry. To add a new source type (e.g. public Telegram channels):
#   1. write scripts/fetch_<type>.py that prints {"jobs": [...], "sources_checked": [...], "sources_failed": [...]};
#   2. add a function below decorated with @collector(id, group, label) that runs it and returns normalised jobs;
#   3. add the same id to search_config.KNOWN_SOURCES so the site shows its toggle and health.
# Health, the on/off switch, error isolation, merge and dedupe are handled here for every collector.
COLLECTORS: list[dict[str, Any]] = []


def collector(sid: str, group: str, label: str, toggle: bool = True, lane: str = "", cap: float = COLLECT_BUDGET) -> Any:
    """Register a collector. `toggle=False` means the function honours per-source switches itself
    (aggregators, search APIs: one script, many switchable sources) and reports its own health.
    Collectors with the same `lane` run one after another (smaller `cap` first), the others in parallel."""
    def deco(fn: Any) -> Any:
        COLLECTORS.append({"id": sid, "group": group, "label": label, "toggle": toggle, "fn": fn, "lane": lane or sid, "cap": cap})
        return fn
    return deco


@collector("gmail_alerts", "linkedin", "LinkedIn (алерты Gmail)")
def c_gmail(ctx: Ctx) -> list[dict[str, str]]:
    page, pages, out = 1, 1, []
    while page <= pages:
        try:
            d = ctx.run(["node", str(SCRIPTS / "fetch_gmail_alerts.mjs"), "--since", ctx.since.replace("-", "/"), "--page", str(page)], 180, budget=False)
        except Exception as exc:  # noqa: BLE001
            if page == 1:
                raise
            ctx.health.fail("LinkedIn (алерты Gmail)", "linkedin", f"прочитано {page - 1} из {pages} страниц: {exc}", "gmail_alerts")
            ctx.handled = True  # the pages already read still count
            break
        pages = int(d.get("pages", 1))
        if d.get("label_error"):  # labelling is a courtesy: never fails the source, but is shown in the summary
            ctx.info["gmail_label_error"] = str(d["label_error"])[:200]
        out += [norm(j, "LinkedIn (алерты)") for j in d.get("jobs", [])]
        page += 1
    ctx.info["gmail_alerts"] = len(out)
    ctx.detail["gmail_alerts"] = (len(out), "")
    return out


# Both LinkedIn readers share a lane (parallel requests get HTTP 429); mandatory companies go first.
@collector("linkedin_guest", "linkedin", "LinkedIn (публичный поиск)", lane="linkedin")
def c_guest(ctx: Ctx) -> list[dict[str, str]]:
    d = ctx.run([ctx.py, str(SCRIPTS / "fetch_linkedin_guest.py"), "--seconds", str(ctx.seconds)])
    if d.get("errors") and not d.get("jobs"):
        raise RuntimeError(f"все запросы упали: {d['errors'][0]}")
    ctx.info["linkedin_guest"] = len(d.get("jobs", []))
    ctx.detail["linkedin_guest"] = (len(d.get("jobs", [])), "")
    if d.get("skipped"):  # the jobs of the searches that did run still count
        msg = f"не успели {d['skipped']} из {d.get('queries')} поисков (лимит времени)"
        ctx.health.fail("LinkedIn (публичный поиск)", "linkedin", msg, "linkedin_guest")
        ctx.detail["linkedin_guest"] = (len(d.get("jobs", [])), msg)
        ctx.handled = True
    return [norm(j, "LinkedIn") for j in d.get("jobs", [])]


@collector("mandatory_companies", "mandatory", "Обязательные компании", lane="linkedin", cap=300)
def c_mandatory(ctx: Ctx) -> list[dict[str, str]]:
    since = ctx.since  # a company never checked before gets a 30-day window
    if ctx.new_must:
        since = min(since, (datetime.fromisoformat(ctx.today) - timedelta(days=30)).date().isoformat())
        ctx.info["new_must_companies_30d"] = ctx.new_must
    d = ctx.run([ctx.py, str(SCRIPTS / "fetch_mandatory_ats.py"), "--since", since])
    res: dict[str, str] = {}
    for c in d.get("checked_companies", []):
        name = f"Обязательная: {c['name']}"
        if c.get("status") == "checked":
            ctx.health.ok(name, "mandatory", quiet=True)
            res[c["name"]] = f"{c.get('method', '')}: {c.get('found_count', 0)}"
        else:
            ctx.health.fail(name, "mandatory", c.get("error", "failed"), quiet=True)
            res[c["name"]] = f"НЕ ПРОВЕРЕНА: {c.get('error', '')[:80]}"
    ctx.info["mandatory"] = res
    ok_n = sum(1 for v in res.values() if not v.startswith("НЕ ПРОВЕРЕНА"))
    ctx.detail["mandatory_companies"] = (len(d.get("jobs", [])), f"{ok_n} из {len(res)} проверены")
    bad = [n for n, v in res.items() if v.startswith("НЕ ПРОВЕРЕНА")]
    if bad:  # the jobs found by the other companies still count
        ctx.health.fail("Обязательные компании", "mandatory", "не проверены: " + ", ".join(bad), "mandatory_companies")
        ctx.handled = True
    return [norm(j, "сайт компании") for j in d.get("jobs", [])]


def _per_source(ctx: Ctx, d: dict[str, Any], group: str, prefix: str = "", quiet: bool = False) -> None:
    found: dict[str, int] = {}
    for j in d.get("jobs", []):
        found[j.get("source", "")] = found.get(j.get("source", ""), 0) + 1
    for n in d.get("sources_checked", []):
        ctx.health.ok(prefix + n, group, None if prefix else n, quiet)
        if not prefix:
            ctx.health.sources[n]["last_found"] = found.get(n, found.get(API_LABEL_REV.get(n, ""), 0))
    for f in d.get("sources_failed", []):
        # "name: error"; a channel label ("Telegram: @name") has ": " inside the name itself
        m = re.match(r"(Telegram: @\w+|.*?): (.*)", f, re.S)
        name, err = m.groups() if m else (f, "")
        ctx.health.fail(prefix + name, group, err or f, None if prefix else name, quiet)


@collector("aggregators", "aggregator", "Агрегаторы", toggle=False)
def c_aggregators(ctx: Ctx) -> list[dict[str, str]]:
    d = ctx.run([ctx.py, str(SCRIPTS / "fetch_aggregators.py"), "--since", ctx.since])
    _per_source(ctx, d, "aggregator")
    return [norm(j) for j in d.get("jobs", [])]


@collector("company_ats", "company", "Сайты компаний")
def c_company(ctx: Ctx) -> list[dict[str, str]]:
    d = ctx.run([ctx.py, str(SCRIPTS / "fetch_company_ats.py"), "--since", ctx.since])
    _per_source(ctx, d, "company", "Сайт компании: ", quiet=True)
    ctx.detail["company_ats"] = (len(d.get("jobs", [])), f"{len(d.get('sources_checked', []))} сайтов проверено"
                                 + (f", {len(d.get('sources_failed', []))} не ответили" if d.get("sources_failed") else ""))
    ctx.info["company_sites"] = {"checked": len(d.get("sources_checked", [])), "failed": d.get("sources_failed", [])}
    return [norm(j) for j in d.get("jobs", [])]


@collector("api_jobs", "api", "Поисковые API", toggle=False)
def c_api(ctx: Ctx) -> list[dict[str, str]]:
    d = ctx.run([ctx.py, str(SCRIPTS / "fetch_api_jobs.py"), "--since", ctx.since])
    _per_source(ctx, d, "api")
    for line in d.get("sources_cut", []):
        ctx.health.note(line)
    ctx.info["api_skipped"] = d.get("sources_skipped", [])
    ctx.api_stats = d.get("api_stats", {})
    if d.get("serpapi"):
        ctx.api_stats.setdefault("SerpApi", {})["_plan"] = d["serpapi"]
        ctx.info["serpapi"] = {k: d["serpapi"].get(k) for k in ("budget", "scouted", "boards_found", "new_boards")}
    for api, has_key in (d.get("keys_set") or {}).items():  # key status only, never the value
        e = ctx.health.sources.setdefault(api, {})
        e.update(label=api, group="api", key_set=bool(has_key))
        if api in API_MONTHLY_LIMIT:
            e["monthly_limit"] = API_MONTHLY_LIMIT[api]
    return [norm(j) for j in d.get("jobs", [])]


@collector("telegram", "telegram", "Telegram-каналы", toggle=False)
def c_telegram(ctx: Ctx) -> list[dict[str, str]]:
    channels = [c for c in search_config.load()["telegram_channels"] if c["enabled"]]
    if not channels:
        return []  # no channel switched on: nothing to read, nothing to report
    d = ctx.run([ctx.py, str(SCRIPTS / "fetch_telegram.py"), "--since", ctx.since], 300, budget=False)
    _per_source(ctx, d, "telegram")
    return [norm(j) for j in d.get("jobs", [])]


API_MONTHLY_LIMIT: dict[str, int] = {"SerpApi": 250, "JSearch": 200}  # free plans; Jooble and Careerjet have no monthly limit we know of
API_LABEL_REV = {"SerpApi": "Google Jobs (SerpApi)"}
API_LABEL = {"Google Jobs (SerpApi)": "SerpApi", serpapi_plan.BOARD_SOURCE: "SerpApi", "JSearch": "JSearch", "Jooble": "Jooble",
             "Careerjet": "Careerjet"}
API_STRATEGY = {"Google Jobs (SerpApi)": "jobs", serpapi_plan.BOARD_SOURCE: "boards"}  # SerpApi strategies that find jobs


def record_serp_plan(entry: dict[str, Any], plan: dict[str, Any]) -> None:
    """The SerpApi quota left, for the site (today's spend and the rotation live in data/serpapi-state.json)."""
    acc = plan.get("account")
    if isinstance(acc, dict) and acc.get("left") is not None:
        entry["account"] = {k: acc.get(k) for k in ("left", "per_month", "used", "renews")}
        if isinstance(acc.get("per_month"), int):
            entry["monthly_limit"] = acc["per_month"]


QUOTA_WARN = 0.8


def record_api_stats(health: Health, api_stats: dict[str, Any], fresh: list[dict[str, str]], month: str) -> None:
    """Add this run to the monthly per-API counters kept in source-health.json (entry["stats"]); the month
    rolls over by itself. Counters per search: requests, results (raw), relevant (after title/place/date filter),
    new (not yet in jobs.json), errors. Warns once a month at 80% of the plan's request limit."""
    new_by_api: dict[str, dict[str, int]] = {}
    for j in fresh:
        api = API_LABEL.get(j.get("source", ""))
        if api:
            new_by_api.setdefault(api, {})
            new_by_api[api]["_all"] = new_by_api[api].get("_all", 0) + 1
            strategy = API_STRATEGY.get(j.get("source", ""))
            if strategy:
                new_by_api[api][strategy] = new_by_api[api].get(strategy, 0) + 1
    for api, st in api_stats.items():
        entry = health.sources.setdefault(api, {})
        if api == "SerpApi":
            record_serp_plan(entry, st.get("_plan") or {})
        cur = entry.get("stats") or {}
        if cur.get("month") != month:
            entry["stats_prev"] = cur if cur.get("month") else entry.get("stats_prev", {})
            cur = {"month": month, "requests": 0, "results": 0, "relevant": 0, "new": 0, "errors": 0, "by_search": {}}
        for k in ("requests", "results", "relevant", "errors"):
            cur[k] = cur.get(k, 0) + st.get(k, 0)
        cur["new"] = cur.get("new", 0) + new_by_api.get(api, {}).get("_all", 0)
        strat = cur.setdefault("by_strategy", {})
        for sid, v in st.get("by_strategy", {}).items():
            row = strat.setdefault(sid, {})
            for k in ("requests", "results", "relevant", "errors"):
                row[k] = row.get(k, 0) + v.get(k, 0)
            row["new"] = row.get("new", 0) + new_by_api.get(api, {}).get(sid, 0)
            if v.get("boards_found") or "boards_found" in row:
                row["boards_found"] = row.get("boards_found", 0) + v.get("boards_found", 0)
        by = cur.setdefault("by_search", {})
        for sid, v in st.get("by_search", {}).items():
            row = by.setdefault(sid, {})
            for k in ("requests", "results", "relevant", "errors"):
                row[k] = row.get(k, 0) + v.get(k, 0)
        entry["stats"] = cur
        limit = API_MONTHLY_LIMIT.get(api)
        if limit and cur["requests"] >= QUOTA_WARN * limit and cur.get("warned") != month:
            cur["warned"] = month
            health.alerts.append(f"{api}: израсходовано {cur['requests']} из {limit} запросов в этом месяце ({int(100 * cur['requests'] / limit)}%)")


def run_collector(c: dict[str, Any], ctx: Ctx) -> list[dict[str, str]]:
    """One collector with error isolation and health; called with LOCK held."""
    health = ctx.health
    try:
        jobs = c["fn"](ctx)
        if c["toggle"] and not ctx.handled:
            health.ok(c["label"], c["group"], c["id"])
        if c["id"] in ctx.detail:
            health.sources.setdefault(c["id"], {}).update(last_found=ctx.detail[c["id"]][0], detail=ctx.detail[c["id"]][1])
        return jobs
    except Exception as exc:  # noqa: BLE001  one broken source never stops the others
        health.fail(c["label"], c["group"], str(exc), c["id"] if c["toggle"] else c["id"] + "_script")
        return []


def merge(results: dict[str, list[dict[str, str]]]) -> tuple[int, list[dict[str, str]]]:
    """Same URL once (registry order decides which source gets it), then drop what is already in jobs.json."""
    seen: dict[str, dict[str, str]] = {}
    for c in COLLECTORS:
        for j in results.get(c["id"], []):
            if j["url"]:
                seen.setdefault(j["url"], j)
    return len(seen), tracker.dedupe_candidates(list(seen.values()))


def collect(since_arg: str | None, budget: float = COLLECT_BUDGET) -> dict[str, Any]:
    started = time.monotonic()
    win = tracker.compute_window()
    today = win["today"]
    since = since_arg or win["default_since"]
    seconds = win["window_seconds"] if not since_arg else max(
        86400, int((datetime.now(timezone.utc) - datetime.fromisoformat(since).replace(tzinfo=timezone.utc)).total_seconds()))
    health = Health(today)
    ctx = Ctx(since, today, seconds, win["new_must_companies"], health)
    disabled = set(search_config.load()["disabled"])  # switched off on the site («Поиск»)
    info = ctx.info
    info_off = sorted(disabled)
    results: dict[str, list[dict[str, str]]] = {}
    durations: dict[str, float] = {}
    CANDIDATES_PATH.write_text("[]", encoding="utf-8")  # never leave an older run's list behind

    lanes: dict[str, list[dict[str, Any]]] = {}
    for c in COLLECTORS:
        if c["toggle"] and c["id"] in disabled:
            continue  # switched off: skipped without touching its health record
        lanes.setdefault(c["lane"], []).append(c)

    def run_lane(items: list[dict[str, Any]]) -> None:
        for c in sorted(items, key=lambda x: x["cap"]):
            with LOCK:
                own = copy.copy(ctx)  # shares info, detail and health; own deadline and flags
                own.handled, own.api_stats = False, {}
                t0 = time.monotonic()
                own.deadline = min(started + budget, t0 + c["cap"])
                results[c["id"]] = run_collector(c, own)
                durations[c["id"]] = round(time.monotonic() - t0, 1)
                ctx.api_stats.update(own.api_stats)
                if c["id"] in health.sources:
                    health.sources[c["id"]]["seconds"] = durations[c["id"]]
                # saved after every collector, so a killed run keeps what it has
                CANDIDATES_PATH.write_text(json.dumps(merge(results)[1], ensure_ascii=False), encoding="utf-8")
                health.save()

    threads = [threading.Thread(target=run_lane, args=(items,), daemon=True) for items in lanes.values()]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    total, fresh = merge(results)
    record_api_stats(health, ctx.api_stats, fresh, today[:7])
    CANDIDATES_PATH.write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
    health.save()
    info["seconds"] = {c["id"]: durations[c["id"]] for c in COLLECTORS if c["id"] in durations}
    info["seconds"]["total"] = round(time.monotonic() - started, 1)
    info["found"] = {c["id"]: len(results[c["id"]]) for c in COLLECTORS if c["id"] in results}

    summary = {
        "window": {"since": since, "today": today, "seconds": seconds},
        "sources_checked": health.checked,
        "sources_failed": health.failed,
        "health_alerts": health.alerts,
        "switched_off": info_off,
        "info": info,
        "candidates_total": total,
        "candidates_new": len(fresh),
        "pages": max(1, -(-len(fresh) // PAGE_SIZE)),
        "files": {"candidates": str(CANDIDATES_PATH), "descriptions_dir": str(describe_jobs.OUT_DIR)},
    }
    try:  # extras never fail the collect itself
        daily_report.save_collect(summary, fresh)
    except Exception as exc:  # noqa: BLE001
        summary["state_error"] = str(exc)[:200]
    try:
        daily_report.prefilter_log(fresh, today)
    except Exception:  # noqa: BLE001  shadow log only
        pass
    return summary


def page_lines(page: int) -> str:
    items = json.loads(CANDIDATES_PATH.read_text(encoding="utf-8")) if CANDIDATES_PATH.exists() else []
    pages = max(1, -(-len(items) // PAGE_SIZE))
    rows = items[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    lines = [f"# candidates page {page}/{pages}, total {len(items)} (not yet in jobs.json)"]
    for j in rows:
        lines.append(" | ".join(str(j[k]).replace("|", "/") for k in ("title", "company", "location", "posted", "source", "url")))
    return "\n".join(lines)


def finish() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, seconds in FINISH_BUDGETS.items():
        cmd = [sys.executable, str(SCRIPTS / f"{key}.py"), "--budget", str(seconds)]
        try:
            out[key] = run_json(cmd, seconds + FINISH_GRACE)
        except Exception as exc:  # noqa: BLE001
            out[key] = {"error": str(exc)}
    code, so, se = run_cmd([sys.executable, str(SCRIPTS / "build_tracker.py")], 120)
    out["build_tracker"] = "ok" if code == 0 else f"error: {(se or so)[-200:]}"
    existing = [f for f in DATA_FILES if (REPO_ROOT / f).exists()]
    code, so, se = run_cmd(["git", "add", *existing], 60)
    if code == 0:
        # `-- <paths>` commits only the data files, never anything else that happens to be staged
        code, so, se = run_cmd(["git", "commit", "-m", f"Ежедневный поиск {tracker.today_utc().isoformat()}", "--", *existing], 60)
        out["commit"] = "ok" if code == 0 else (so + se).strip()[-200:]  # "nothing to commit" is not an error
    else:
        out["commit"] = f"git add failed: {se[-200:]}"
    cc = out.get("check_closed", {})
    out["telegram_hint"] = {"closed": cc.get("marked_closed"), "detect_ats_errors": out.get("detect_ats", {}).get("errors", [])}
    try:
        out["notification"] = daily_report.notification(daily_report.load_state(), out)
    except Exception as exc:  # noqa: BLE001  the agent then writes the lines itself, as before
        out["notification"] = {"error": str(exc)[:200]}
    return out


class RunLock:
    """One collect or finish at a time: a second one exits at once instead of writing the same files."""

    def __enter__(self) -> "RunLock":
        self.fh = LOCK_PATH.open("w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            print(json.dumps({"error": "another collect/finish of the daily run is still running: wait for its result, "
                                       "do not start it again"}, ensure_ascii=False))
            sys.exit(3)
        return self

    def __exit__(self, *exc: Any) -> None:
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pc = sub.add_parser("collect")
    pc.add_argument("--since")
    pc.add_argument("--budget", type=float, default=COLLECT_BUDGET, help="seconds for all collectors together")
    ps = sub.add_parser("show")
    ps.add_argument("--page", type=int, default=1)
    sub.add_parser("finish")
    pd = sub.add_parser("describe")
    pd.add_argument("items", nargs="*")
    pd.add_argument("--stdin", action="store_true")
    pd.add_argument("--max-chars", type=int, default=describe_jobs.MAX_CHARS)
    pd.add_argument("--budget", type=float, default=420)
    pr = sub.add_parser("record")
    pr.add_argument("--web-queries", type=int, default=0)
    pr.add_argument("--web-results", type=int, default=0)
    pr.add_argument("--web-failed", action="store_true")
    pp = sub.add_parser("prefilter-report")
    pp.add_argument("--days", type=int, default=7)
    args = ap.parse_args()

    if args.cmd == "collect":
        with RunLock():
            print(json.dumps(collect(args.since, args.budget), ensure_ascii=False, indent=2))
        print(page_lines(1))
    elif args.cmd == "show":
        print(page_lines(args.page))
    elif args.cmd == "describe":
        deadline.start(args.budget)
        items = list(args.items) + (describe_jobs.read_stdin_items() if args.stdin else [])
        rows = describe_jobs.describe(items, args.max_chars)
        summary = {s: sum(1 for r in rows if r["status"] == s) for s in ("ok", "truncated", "fetch_failed")}
        print(json.dumps({"summary": summary, "descriptions_dir": str(describe_jobs.OUT_DIR), "jobs": rows},
                         ensure_ascii=False, indent=1))
    elif args.cmd == "record":
        web = {"queries": args.web_queries, "results": args.web_results, "failed": args.web_failed}
        print(json.dumps(daily_report.record(web), ensure_ascii=False, indent=2))
    elif args.cmd == "prefilter-report":
        print(json.dumps(daily_report.prefilter_report(args.days), ensure_ascii=False, indent=2))
    else:
        with RunLock():
            print(json.dumps(finish(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
