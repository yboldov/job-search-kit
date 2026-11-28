#!/usr/bin/env python3
"""One entry point for the daily run: collects candidates from every source and keeps source health.

Subcommands (all print compact JSON / lines; none of them needs a model):

  collect [--since YYYY-MM-DD] [--page N]
      Runs every collector (LinkedIn alerts from Gmail, LinkedIn public search, mandatory companies,
      aggregators, career sites of the other companies), merges the results, drops jobs already in
      data/jobs.json, saves the candidate list to a temp file and prints a summary plus page 1 of the
      candidates. Updates data/source-health.json (last success per source, consecutive failures).
  show --page N
      Prints another page of the saved candidate list (no new requests).
  finish
      After the agent has saved jobs and companies: detect_ats.py (new companies only),
      check_closed.py, build_tracker.py, then `git add` + `git commit` of the data files.
      Never pulls or pushes (publishing the commits is set up separately).

Source health file (data/source-health.json) is read by the site's «Поиск» section.
Stdlib only. Usage: python3 scripts/run_sources.py collect
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import search_config  # noqa: E402
import tracker  # noqa: E402

REPO_ROOT = tracker.REPO_ROOT
HEALTH_PATH = tracker.DATA_DIR / "source-health.json"
CANDIDATES_PATH = Path(tempfile.gettempdir()) / "job-search-candidates.json"
PAGE_SIZE = 50
ALERT_AFTER = 3  # consecutive failed runs before a Telegram line
REMIND_EVERY = 7  # then a reminder once a week
COLLECT_TIMEOUT = 900
DATA_FILES = ["data/jobs.json", "data/runs.json", "data/companies.json", "data/source-health.json",
              "TRACKER.md", "docs/index.html"]


def run_cmd(cmd: list[str], timeout: int) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=REPO_ROOT)
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    return p.returncode, p.stdout, p.stderr


def run_json(cmd: list[str], timeout: int = COLLECT_TIMEOUT) -> dict[str, Any]:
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


# Source registry. To add a new source type (e.g. public Telegram channels):
#   1. write scripts/fetch_<type>.py that prints {"jobs": [...], "sources_checked": [...], "sources_failed": [...]};
#   2. add a function below decorated with @collector(id, group, label) that runs it and returns normalised jobs;
#   3. add the same id to search_config.KNOWN_SOURCES so the site shows its toggle and health.
# Health, the on/off switch, error isolation, merge and dedupe are handled here for every collector.
COLLECTORS: list[dict[str, Any]] = []


def collector(sid: str, group: str, label: str, toggle: bool = True) -> Any:
    """Register a collector. `toggle=False` means the function honours per-source switches itself
    (aggregators, search APIs: one script, many switchable sources) and reports its own health."""
    def deco(fn: Any) -> Any:
        COLLECTORS.append({"id": sid, "group": group, "label": label, "toggle": toggle, "fn": fn})
        return fn
    return deco


@collector("gmail_alerts", "linkedin", "LinkedIn (алерты Gmail)")
def c_gmail(ctx: Ctx) -> list[dict[str, str]]:
    page, pages, out = 1, 1, []
    while page <= pages:
        d = run_json(["node", str(SCRIPTS / "fetch_gmail_alerts.mjs"), "--since", ctx.since.replace("-", "/"), "--page", str(page)], 180)
        pages = int(d.get("pages", 1))
        out += [norm(j, "LinkedIn (алерты)") for j in d.get("jobs", [])]
        page += 1
    ctx.info["gmail_alerts"] = len(out)
    ctx.detail["gmail_alerts"] = (len(out), "")
    return out


@collector("linkedin_guest", "linkedin", "LinkedIn (публичный поиск)")
def c_guest(ctx: Ctx) -> list[dict[str, str]]:
    d = run_json([ctx.py, str(SCRIPTS / "fetch_linkedin_guest.py"), "--seconds", str(ctx.seconds)])
    if d.get("errors") and not d.get("jobs"):
        raise RuntimeError(f"все запросы упали: {d['errors'][0]}")
    ctx.info["linkedin_guest"] = len(d.get("jobs", []))
    ctx.detail["linkedin_guest"] = (len(d.get("jobs", [])), "")
    return [norm(j, "LinkedIn") for j in d.get("jobs", [])]


@collector("mandatory_companies", "mandatory", "Обязательные компании")
def c_mandatory(ctx: Ctx) -> list[dict[str, str]]:
    since = ctx.since  # a company never checked before gets a 30-day window
    if ctx.new_must:
        since = min(since, (datetime.fromisoformat(ctx.today) - timedelta(days=30)).date().isoformat())
        ctx.info["new_must_companies_30d"] = ctx.new_must
    d = run_json([ctx.py, str(SCRIPTS / "fetch_mandatory_ats.py"), "--since", since])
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
    d = run_json([ctx.py, str(SCRIPTS / "fetch_aggregators.py"), "--since", ctx.since])
    _per_source(ctx, d, "aggregator")
    return [norm(j) for j in d.get("jobs", [])]


@collector("company_ats", "company", "Сайты компаний")
def c_company(ctx: Ctx) -> list[dict[str, str]]:
    d = run_json([ctx.py, str(SCRIPTS / "fetch_company_ats.py"), "--since", ctx.since])
    _per_source(ctx, d, "company", "Сайт компании: ", quiet=True)
    ctx.detail["company_ats"] = (len(d.get("jobs", [])), f"{len(d.get('sources_checked', []))} сайтов проверено"
                                 + (f", {len(d.get('sources_failed', []))} не ответили" if d.get("sources_failed") else ""))
    ctx.info["company_sites"] = {"checked": len(d.get("sources_checked", [])), "failed": d.get("sources_failed", [])}
    return [norm(j) for j in d.get("jobs", [])]


@collector("api_jobs", "api", "Поисковые API", toggle=False)
def c_api(ctx: Ctx) -> list[dict[str, str]]:
    d = run_json([ctx.py, str(SCRIPTS / "fetch_api_jobs.py"), "--since", ctx.since])
    _per_source(ctx, d, "api")
    ctx.info["api_skipped"] = d.get("sources_skipped", [])
    ctx.api_stats = d.get("api_stats", {})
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
    d = run_json([ctx.py, str(SCRIPTS / "fetch_telegram.py"), "--since", ctx.since], 300)
    _per_source(ctx, d, "telegram")
    return [norm(j) for j in d.get("jobs", [])]


API_MONTHLY_LIMIT: dict[str, int] = {"SerpApi": 250, "JSearch": 200}  # free plans; Jooble and Careerjet have no monthly limit we know of
API_LABEL_REV = {"SerpApi": "Google Jobs (SerpApi)"}
API_LABEL = {"Google Jobs (SerpApi)": "SerpApi", "JSearch": "JSearch", "Jooble": "Jooble", "Careerjet": "Careerjet"}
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
    for api, st in api_stats.items():
        entry = health.sources.setdefault(api, {})
        cur = entry.get("stats") or {}
        if cur.get("month") != month:
            entry["stats_prev"] = cur if cur.get("month") else entry.get("stats_prev", {})
            cur = {"month": month, "requests": 0, "results": 0, "relevant": 0, "new": 0, "errors": 0, "by_search": {}}
        for k in ("requests", "results", "relevant", "errors"):
            cur[k] = cur.get(k, 0) + st.get(k, 0)
        cur["new"] = cur.get("new", 0) + new_by_api.get(api, {}).get("_all", 0)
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


def collect(since_arg: str | None) -> dict[str, Any]:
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
    jobs: list[dict[str, str]] = []

    for c in COLLECTORS:
        if c["toggle"] and c["id"] in disabled:
            continue  # switched off: skipped without touching its health record
        ctx.handled = False
        try:
            jobs += c["fn"](ctx)
            if c["toggle"] and not ctx.handled:
                health.ok(c["label"], c["group"], c["id"])
            if c["id"] in ctx.detail:
                health.sources.setdefault(c["id"], {}).update(last_found=ctx.detail[c["id"]][0], detail=ctx.detail[c["id"]][1])
        except Exception as exc:  # noqa: BLE001  one broken source never stops the others
            health.fail(c["label"], c["group"], str(exc), c["id"] if c["toggle"] else c["id"] + "_script")

    # merge: same URL once, then drop what is already in jobs.json
    seen: dict[str, dict[str, str]] = {}
    for j in jobs:
        if j["url"]:
            seen.setdefault(j["url"], j)
    merged = list(seen.values())
    fresh = tracker.dedupe_candidates(merged)
    record_api_stats(health, ctx.api_stats, fresh, today[:7])
    CANDIDATES_PATH.write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
    health.save()

    return {
        "window": {"since": since, "today": today, "seconds": seconds},
        "sources_checked": health.checked,
        "sources_failed": health.failed,
        "health_alerts": health.alerts,
        "switched_off": info_off,
        "info": info,
        "candidates_total": len(merged),
        "candidates_new": len(fresh),
        "pages": max(1, -(-len(fresh) // PAGE_SIZE)),
    }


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
    for key, cmd, timeout in [
        ("detect_ats", [sys.executable, str(SCRIPTS / "detect_ats.py")], 600),
        ("check_closed", [sys.executable, str(SCRIPTS / "check_closed.py")], 1200),
    ]:
        try:
            out[key] = run_json(cmd, timeout)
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
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pc = sub.add_parser("collect")
    pc.add_argument("--since")
    ps = sub.add_parser("show")
    ps.add_argument("--page", type=int, default=1)
    sub.add_parser("finish")
    args = ap.parse_args()

    if args.cmd == "collect":
        print(json.dumps(collect(args.since), ensure_ascii=False, indent=2))
        print(page_lines(1))
    elif args.cmd == "show":
        print(page_lines(args.page))
    else:
        print(json.dumps(finish(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
