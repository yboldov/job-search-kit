"""Mechanical parts of the daily run's end: the run record, the message skeleton, the title pre-filter log.

Used by run_sources.py (`collect` saves its summary here, `record` and `finish` read it). No model, stdlib only.

- save_collect(): the collect summary (window, info.mandatory, failures, alerts) goes to a temp state file.
- build_run(): the data/runs.json entry from that summary and data/jobs.json, so `must_checked` (which keeps
  the 30-day window of a new mandatory company open until it really was checked) is never typed by hand.
- notification(): the fixed lines of the final message (rules.md «Final notification»).
- prefilter_*: shadow mode of a title pre-filter. Candidates are only MARKED and logged; nothing is removed.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import search_config
import tracker

STATE_PATH = Path(tempfile.gettempdir()) / "job-search-run-state.json"
PREFILTER_LOG = tracker.DATA_DIR / "prefilter-log.jsonl"  # git-ignored, kept between runs on the server
TRACKER_URL = os.environ.get("JOB_TRACKER_URL", "http://127.0.0.1:8787")  # the last line of the message: your site
NOT_CHECKED = "НЕ ПРОВЕРЕНА"

# Groups of the final message, in the order of «Final notification» in data/rules.md (example: product management
# in Germany / Netherlands, Spain, Portugal / EU or remote / UK, Switzerland). Change them together with rules.md.
GROUP_DE = "Германия"
GROUP_NL_ES_PT = "Нидерланды/Испания/Португалия"
GROUP_EU = "ЕС/удалёнка"
GROUP_UK_CH = "Великобритания/Швейцария"
GROUP_OTHER = "другие страны"
GROUP_ORDER = (GROUP_DE, GROUP_NL_ES_PT, GROUP_EU, GROUP_UK_CH)
# word stems, Russian and English: «Германия / Польша», «Berlin, Germany» all match
GERMANY = ("германи", "germany", "deutschland", "берлин", "berlin", "мюнхен", "munich", "münchen", "гамбург",
           "hamburg", "франкфурт", "frankfurt", "кельн", "cologne", "köln")
NL_ES_PT = ("нидерланд", "netherlands", "голланд", "holland", "амстердам", "amsterdam", "роттердам", "rotterdam",
            "испани", "spain", "españa", "мадрид", "madrid", "барселон", "barcelona", "валенси", "valencia",
            "португали", "portugal", "лиссабон", "lisbon", "lisboa", "порту", "porto")
UK_CH = ("великобритани", "united kingdom", "uk", "англи", "england", "лондон", "london", "manchester",
         "швейцари", "switzerland", "цюрих", "zurich", "zürich", "женев", "geneva")
EUROPE = ("австри", "austria", "бельги", "belgium", "болгари", "bulgaria", "хорвати", "croatia", "чехи", "czech",
          "дани", "denmark", "эстони", "estonia", "финлянди", "finland", "франци", "france", "греци", "greece",
          "венгри", "hungary", "ирланди", "ireland", "итали", "italy", "латви", "latvia", "литв", "lithuania",
          "люксембург", "luxembourg", "мальт", "malta", "польш", "poland", "румыни", "romania", "словаки",
          "slovakia", "словени", "slovenia", "швеци", "sweden", "норвеги", "norway", "исланди", "iceland",
          "европ", "europe", "ес", "eu", "emea", "варшав", "warsaw", "париж", "paris")


# ---------- state shared by collect / record / finish (one run = one temp file) ----------

def load_state() -> dict[str, Any]:
    """This run's state; a file left by another day (a killed or skipped collect) counts as no state."""
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if state.get("today") == tracker.today_utc().isoformat() else {}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def save_collect(summary: dict[str, Any], candidates: list[dict[str, Any]]) -> None:
    from_sites = sum(1 for c in candidates if str(c.get("source", "")).startswith("сайт компании ("))
    save_state({"today": summary["window"]["today"], "collect": summary, "company_site_candidates": from_sites})


def add_skipped_closed(items: list[dict[str, str]]) -> None:
    """Jobs add-jobs did not save because they are closed: remembered for the Telegram message."""
    state = load_state()
    if items and state:
        known = state.setdefault("skipped_closed", [])
        known += [i for i in items if i not in known]
        save_state(state)


# ---------- run record ----------

def mandatory_checked(info: dict[str, Any]) -> list[str]:
    return [name for name, v in (info.get("mandatory") or {}).items() if not str(v).startswith(NOT_CHECKED)]


def mandatory_unchecked(info: dict[str, Any]) -> list[str]:
    return [name for name, v in (info.get("mandatory") or {}).items() if str(v).startswith(NOT_CHECKED)]


def todays_jobs(today: str) -> list[dict[str, Any]]:
    return [j for j in tracker.load_json(tracker.JOBS_PATH) if str(j.get("found", "")) == today and j.get("source") != tracker.MANUAL_SOURCE]


def rules_changed() -> bool | None:
    runs = [r for r in tracker.load_json(tracker.RUNS_PATH) if r.get("date")]
    if not runs:
        return None
    prev = max(runs, key=lambda r: r["date"]).get("rules_hash")
    return None if prev is None else prev != search_config.rules_hash()


def build_run(state: dict[str, Any], web: dict[str, Any]) -> dict[str, Any]:
    """The runs.json entry. `web` = {queries, results, failed}; a failed or unused web search is not «checked»."""
    col = state.get("collect") or {}
    today = state.get("today") or tracker.today_utc().isoformat()
    checked = list(col.get("sources_checked") or [])
    failed = list(col.get("sources_failed") or [])
    if web.get("queries"):
        (failed.append(f"веб-поиск: ошибка ({web['queries']} запросов)") if web.get("failed") else checked.append("веб-поиск"))
    return {"date": today, "new_jobs": len(todays_jobs(today)), "must_checked": mandatory_checked(col.get("info") or {}),
            "sources_checked": checked, "sources_failed": failed}


def record(web: dict[str, Any]) -> dict[str, Any]:
    state = load_state()
    if not state.get("collect"):
        raise SystemExit("no collect summary in this run: run `run_sources.py collect` first "
                         "(or record the run by hand with `tracker.py record-run`)")
    state["rules_changed"] = rules_changed()  # before record_run stores the new hash
    state["web"] = web
    save_state(state)
    return tracker.record_run(build_run(state, web))


# ---------- notification skeleton ----------

def _has(text: str, stems: tuple[str, ...]) -> bool:
    words = re.findall(r"[\w-]+", text)
    return any(w.startswith(st) if len(st) > 3 else w == st for st in stems for w in words) or \
        any(" " in st and st in text for st in stems)


def group_of(job: dict[str, Any]) -> str:
    """The first matching group (a «Германия / Испания» job counts once, as Germany)."""
    text = f"{job.get('country') or ''} {job.get('location') or ''}".lower().replace("ё", "е")
    if _has(text, ("сша", "usa", "united states", "us")):
        return GROUP_EU if job.get("format") == "удалённо" else GROUP_OTHER
    if _has(text, GERMANY):
        return GROUP_DE
    if _has(text, NL_ES_PT):
        return GROUP_NL_ES_PT
    if _has(text, UK_CH):
        return GROUP_UK_CH
    if _has(text, EUROPE) or job.get("format") == "удалённо" or "удал" in text or "remote" in text:
        return GROUP_EU
    return GROUP_OTHER


def is_linkedin(job: dict[str, Any]) -> bool:
    """A LinkedIn job by its link (web-search jobs carry the source «веб-поиск»), or by the source name."""
    host = urlparse(str(job.get("url") or "")).hostname or ""
    return host == "linkedin.com" or host.endswith(".linkedin.com") or "linkedin" in str(job.get("source", "")).lower()


def _words(text: Any) -> list[str]:
    return re.findall(r"\w+", str(text or "").lower().replace("ё", "е"))


def is_must_company(company: Any, must_names: list[str]) -> bool:
    """The employer is a mandatory company: its name begins with a mandatory name, word by word
    («Globex Berlin» = Globex, «Metaplay» ≠ Meta), however the job came in (alerts, web search)."""
    words = _words(company)
    return any(w and words[:len(w)] == w for w in map(_words, must_names))


def _score(job: dict[str, Any]) -> float:
    a = job.get("assessment") if isinstance(job.get("assessment"), dict) else {}
    try:
        return float(a.get("score"))
    except (TypeError, ValueError):
        return -1.0


def notification(state: dict[str, Any], finish_out: dict[str, Any]) -> dict[str, Any]:
    """Fixed lines of the final message, in order. The agent copies them and may add possible duplicates
    and ONE free line about anything odd it noticed; it never recounts these numbers."""
    col = state.get("collect") or {}
    info = col.get("info") or {}
    today = state.get("today") or tracker.today_utc().isoformat()
    jobs = todays_jobs(today)
    lines: list[str] = []
    if jobs:
        counts = {g: 0 for g in (*GROUP_ORDER, GROUP_OTHER)}
        for j in jobs:
            counts[group_of(j)] += 1
        parts = [f"{g} {counts[g]}" for g in GROUP_ORDER]
        if counts[GROUP_OTHER]:
            parts.append(f"{GROUP_OTHER} {counts[GROUP_OTHER]}")
        li = sum(1 for j in jobs if is_linkedin(j))
        must_names = [str(n) for c in tracker.load_json(tracker.COMPANIES_PATH) if c.get("must_check") and c.get("name")
                      for n in [re.sub(r"\([^()]*\)", " ", str(c["name"])), *(c.get("aliases") or [])]]
        must = sum(1 for j in jobs if str(j.get("note", "")).startswith("★") or is_must_company(j.get("company"), must_names))
        alive = [j for j in jobs if not (j.get("closed") or j.get("closed_suspect"))]  # never a possibly closed one
        best_txt = "нет (все новые возможно закрыты)"
        if alive:
            best = max(alive, key=_score)
            best_txt = f"{best.get('title', '')}, {best.get('company', '')}"
            if _score(best) >= 0:
                best_txt += f" ({int(_score(best))})"
        lines.append(f"Вакансии: {len(jobs)} новых — " + ", ".join(parts)
                     + f" (из них с LinkedIn {li}, из обязательных компаний {must}). Лучшая: {best_txt}.")
    else:
        mand = info.get("mandatory") or {}
        alerts = info.get("gmail_alerts")
        li_paths = [p for p, ok in (("алерты Gmail" + (f" ({alerts})" if alerts is not None else ""), "gmail_alerts" in info),
                                    ("публичный поиск", "linkedin_guest" in info)) if ok]
        lines.append(f"Сегодня новых вакансий не нашёл. Проверено: обязательные компании ({len(mandatory_checked(info))} из "
                     f"{len(mand)}), LinkedIn ({', '.join(li_paths) or 'не сработал'}), агрегаторы, карьерные сайты.")
    suspects = [j for j in jobs if j.get("closed") or j.get("closed_suspect")]
    if suspects:
        lines.append("Возможно закрыты: " + "; ".join(f"{j.get('company', '')} — {j.get('title', '')}"[:80] for j in suspects))
    skipped = state.get("skipped_closed") or []
    if skipped:
        lines.append(f"Закрытые не сохранены: {len(skipped)} (" +
                     "; ".join(f"{i.get('company', '')} — {i.get('title', '')}"[:80] for i in skipped) + ")")
    if state.get("rules_changed"):
        lines.append("Правила/поиск менялись с прошлого запуска")
    bad = mandatory_unchecked(info)
    if bad:
        lines.append("Не проверены обязательные компании: " + ", ".join(bad))
    closed = (finish_out.get("check_closed") or {}).get("marked_closed")
    lines.append(f"Закрылись: {len(closed) if isinstance(closed, list) else int(closed or 0)}")
    sites = info.get("company_sites") or {}
    lines.append(f"Сайты компаний: {sites.get('checked', 0)} проверено, {state.get('company_site_candidates', 0)} новых")
    if col.get("sources_failed"):
        lines.append("Сбои источников: " + "; ".join(str(f)[:90] for f in col["sources_failed"]))
    lines += [str(a) for a in col.get("health_alerts") or []]
    web = state.get("web")
    if web is not None:
        if not web.get("queries"):
            lines.append("веб-поиск: не запускался")
        elif web.get("failed"):
            lines.append(f"веб-поиск: ошибка ({web['queries']} запросов)")
        else:
            lines.append(f"веб-поиск: {web['queries']} запросов, {web.get('results', 0)} результатов")
    lines.append(TRACKER_URL)
    return {"lines": lines, "new_jobs": len(jobs), "complete": bool(col) and web is not None}


# ---------- title pre-filter, shadow mode ----------

def prefilter_mark(title: str, cfg: dict[str, Any] | None = None) -> tuple[str, str]:
    """("pass" | "reject", reason). Uses the site's title lists (search.json: titles + title_stop), the same
    filter every scripted source already applies; LinkedIn candidates have not been through it."""
    cfg = cfg or search_config.load()
    if search_config.title_matches(title, cfg["titles"], cfg["title_stop"]):
        return "pass", ""
    if search_config.title_matches(title, cfg["titles"], []):
        return "reject", "стоп-слово (junior, associate, coordinator…)"
    return "reject", "нет целевой должности в названии"


def prefilter_log(candidates: list[dict[str, Any]], today: str, path: Path | None = None) -> dict[str, int]:
    """Append one line per candidate of this run (marks only: the agent still sees every candidate)."""
    path = path or PREFILTER_LOG
    counts = {"pass": 0, "reject": 0}
    cfg = search_config.load()
    with path.open("a", encoding="utf-8") as fh:
        for c in candidates:
            mark, why = prefilter_mark(str(c.get("title", "")), cfg)
            counts[mark] += 1
            fh.write(json.dumps({"date": today, "mark": mark, "why": why, "title": c.get("title", ""),
                                 "company": c.get("company", ""), "source": c.get("source", ""), "url": c.get("url", "")},
                                ensure_ascii=False) + "\n")
    return counts


def prefilter_report(days: int = 7, path: Path | None = None) -> dict[str, Any]:
    """Script marks vs what the agent saved (jobs.json, by url). «reject but saved» = jobs the pre-filter would
    have lost; the filter should only be switched on if that list stays empty or the user accepts it."""
    path = path or PREFILTER_LOG
    since = (tracker.today_utc() - timedelta(days=days)).isoformat()
    rows: dict[str, dict[str, Any]] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("date", "") >= since and r.get("url"):
                rows[r["url"]] = r
    saved = {str(j.get("url")): j for j in tracker.load_json(tracker.JOBS_PATH)}
    out = {"since": since, "candidates": len(rows),
           "pass_saved": 0, "pass_not_saved": 0, "reject_saved": 0, "reject_not_saved": 0, "reject_but_saved": []}
    for url, r in rows.items():
        key = f"{r['mark']}_{'saved' if url in saved else 'not_saved'}"
        out[key] += 1
        if key == "reject_saved":
            j = saved[url]
            out["reject_but_saved"].append({"date": r["date"], "title": r["title"], "company": r["company"],
                                            "why": r["why"], "status": j.get("status"),
                                            "score": (j.get("assessment") or {}).get("score")})
    return out
