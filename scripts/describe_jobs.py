#!/usr/bin/env python3
"""Download the full description text of shortlisted jobs, so the agent reads them whole.

Usage (also as `python3 scripts/run_sources.py describe ...`):
  python3 scripts/describe_jobs.py URL_OR_LINKEDIN_ID [...]       # or JSON list on stdin with --stdin
  python3 scripts/describe_jobs.py --stdin < shortlist.json         # [{"url": ...}, ...] or ["url", ...]

LinkedIn: the public jobs-guest API (the same text the spec's curl reads), HTTP 429 retried with backoff,
requests one after another; links that still fail are tried once more after all the others.
Other links: a plain GET, scripts/styles dropped, tags stripped.

Each text is saved whole to <tmp>/job-search-desc/<key>.txt and printed up to --max-chars (default 5000,
the spec's limit). Per job `status`:
  ok            the whole text is printed
  truncated     longer than --max-chars: the printed text is cut, the file has it all
  fetch_failed  nothing usable came back (`error` says why: HTTP code, empty page, time budget)
`closed: true` when LinkedIn says «No longer accepting applications» or the posting is gone (HTTP 404/410).
`unverified: true` on another site when no JSON-LD JobPosting or <main>/<article> was found: the text is the
whole page and may be menus only (JS-rendered boards); judge it with care or open the link another way.
Stdlib only, no model, changes nothing in data/.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deadline  # noqa: E402

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
OUT_DIR = Path(tempfile.gettempdir()) / "job-search-desc"
MAX_CHARS = 5000
STATE_FRESH = 6 * 3600  # seconds a describe result says whether a job is open
BACKOFFS = [5, 15, 30]  # seconds between attempts after HTTP 429
GAP = 1.5  # seconds between two LinkedIn requests
LINKEDIN_ID_RE = re.compile(r"linkedin\.com/(?:comm/)?jobs/(?:view/(?:[^/?#]*-)?|.*[?&]currentJobId=)(\d+)")
MARKUP_RE = re.compile(r'class="[^"]*show-more-less-html__markup[^"]*"[^>]*>(.*?)(?:<button\b[^>]*show-more-less-html__button|</section>)', re.S)
MARKUP_SHORT_RE = re.compile(r'class="[^"]*show-more-less-html__markup[^"]*"[^>]*>(.*?)</div>', re.S)
AGE_RE = re.compile(r'posted-time-ago__text[^>]*>\s*([^<]+?)\s*<')
JSONLD_RE = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)
MAIN_RE = re.compile(r"(?is)<(main|article)\b[^>]*>(.*)</\1>")


def fetch(url: str, timeout: float = 20) -> tuple[int, str]:
    """(status, body); status 0 = network error or timeout."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=deadline.timeout(timeout)) as resp:
            return resp.status, resp.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except Exception:  # noqa: BLE001
        return 0, ""


def to_text(fragment: str) -> str:
    """HTML to plain text: block tags become line breaks, everything else is stripped."""
    s = re.sub(r"(?is)<(script|style|noscript|svg)\b.*?</\1>", " ", fragment)
    s = re.sub(r"(?i)<br\s*/?>|</(p|li|div|h\d|tr|ul|ol)>", "\n", s)
    s = re.sub(r"(?i)<li\b[^>]*>", "\n- ", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"[ \t\r\f\v ]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", "\n".join(line.strip() for line in s.split("\n"))).strip()


def linkedin_text(body: str) -> str:
    """The whole description block: up to the «show more» button, not the first nested </div>."""
    m = MARKUP_RE.search(body) or MARKUP_SHORT_RE.search(body)
    return to_text(m.group(1)) if m else ""


def jsonld_description(body: str) -> str:
    """JobPosting.description from schema.org JSON-LD (most ATS pages have it, JS-rendered ones too)."""
    for raw in JSONLD_RE.findall(body):
        try:
            data = json.loads(raw.strip())
        except ValueError:
            continue
        for item in data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []:
            if isinstance(item, dict) and item.get("@type") == "JobPosting" and item.get("description"):
                return to_text(html.unescape(str(item["description"])))
    return ""


def page_text(body: str) -> tuple[str, bool]:
    """(text, sure). JSON-LD or <main>/<article> = sure; the whole <body> (menus included) = not sure."""
    text = jsonld_description(body)
    if len(text) > 200:
        return text, True
    m = MAIN_RE.search(body)
    if m:
        text = to_text(m.group(2))
        if len(text) > 200:
            return text, True
    return to_text(re.sub(r"(?is)^.*?<body\b[^>]*>", "", body)), False


def key_of(item: str) -> tuple[str, str]:
    """(file key, url to show). A bare number is a LinkedIn job id."""
    item = item.strip()
    if item.isdigit():
        return f"li-{item}", f"https://www.linkedin.com/jobs/view/{item}/"
    m = LINKEDIN_ID_RE.search(item)
    if m:
        return f"li-{m.group(1)}", f"https://www.linkedin.com/jobs/view/{m.group(1)}/"
    digest = hashlib.sha1(item.encode()).hexdigest()[:8]  # long links may differ only at the end
    return "web-" + re.sub(r"[^\w]+", "-", item.split("://", 1)[-1])[:60].strip("-") + "-" + digest, item


def fetch_one(url: str, sleep: Any = deadline.sleep) -> dict[str, Any]:
    """One attempt series for one job: {text, closed, error}."""
    m = LINKEDIN_ID_RE.search(url)
    if m:
        api = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}"
        status, body = 0, ""
        for attempt in range(len(BACKOFFS) + 1):
            status, body = fetch(api)
            if status != 429 or attempt == len(BACKOFFS) or deadline.expired(BACKOFFS[attempt] + 5):
                break
            sleep(BACKOFFS[attempt])
        # outside the description only: a posting may quote the phrase itself
        closed = "No longer accepting applications" in (MARKUP_RE.sub(" ", body) if MARKUP_RE.search(body) else body)
        m_age = AGE_RE.search(body)
        age = html.unescape(m_age.group(1)) if m_age else ""
        if status in (404, 410):  # the posting was removed
            return {"text": "", "closed": True, "error": f"HTTP {status}: вакансия снята"}
        if status != 200:
            return {"text": "", "closed": False, "error": f"HTTP {status}" if status else "нет ответа"}
        text = linkedin_text(body)
        return {"text": text, "closed": closed, "age": age, "error": "" if text else "пустое описание"}
    status, body = fetch(url)
    if status != 200:
        return {"text": "", "closed": False, "error": f"HTTP {status}" if status else "нет ответа"}
    text, sure = page_text(body)
    return {"text": text, "closed": False, "unsure": not sure, "error": "" if len(text) > 200 else "пустая страница"}


_last_check = 0.0


def open_state(url: str, fetcher: Any = None, out_dir: Path | None = None) -> str:
    """For saving a job: "closed" | "open" | "unverified" (LinkedIn did not answer) | "" (not a LinkedIn job).
    Uses what `describe` found in this run; otherwise one request, spaced like describe's."""
    global _last_check
    if not LINKEDIN_ID_RE.search(url or ""):
        return ""
    key, clean = key_of(url)
    cached = (out_dir or OUT_DIR) / f"{key}.state"
    try:
        if time.time() - cached.stat().st_mtime < STATE_FRESH:
            return cached.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    if deadline.expired(10):
        return "unverified"
    deadline.sleep(max(0.0, GAP - (time.monotonic() - _last_check)))
    _last_check = time.monotonic()
    r = (fetcher or fetch_one)(clean)
    if r.get("closed"):
        return "closed"
    return "open" if r.get("text") else "unverified"


def report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The printed result: a short summary first (every closed mark and age, one line per job), then the texts."""
    summary: dict[str, Any] = {s: sum(1 for r in rows if r["status"] == s) for s in ("ok", "truncated", "fetch_failed")}
    summary["closed"] = sum(1 for r in rows if r.get("closed"))
    summary["overview"] = [" | ".join([r["url"], "CLOSED" if r.get("closed") else "-", r.get("age") or "age unknown",
                                       r["status"]]) for r in rows]
    return {"summary": summary, "descriptions_dir": str(OUT_DIR), "jobs": rows}


def describe(items: list[str], max_chars: int = MAX_CHARS, out_dir: Path = OUT_DIR,
             fetcher: Any = fetch_one, gap: float = GAP) -> list[dict[str, Any]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    seen: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw in items:
        key, url = key_of(raw)
        if key not in seen:
            seen[key] = {"key": key, "url": url}
            order.append(key)

    def attempt(key: str) -> None:
        r = seen[key]
        if deadline.expired(10):
            r.update(text="", closed=False, error="не хватило времени")
            return
        r.update(fetcher(r["url"]))

    last = 0.0
    for key in order:
        if key.startswith("li-"):
            deadline.sleep(max(0.0, gap - (time.monotonic() - last)))
            last = time.monotonic()
        attempt(key)
    for key in order:  # the spec: a failed one is tried once more after the others
        if not seen[key]["text"] and not seen[key].get("closed") and not seen[key]["error"].startswith("HTTP 404"):
            if key.startswith("li-"):
                deadline.sleep(gap)
            attempt(key)

    result = []
    for key in order:
        r = seen[key]
        text = r.pop("text", "")
        path = out_dir / f"{key}.txt"
        if key.startswith("li-"):  # add-jobs reuses it instead of asking LinkedIn again
            state_file = out_dir / f"{key}.state"
            if r.get("closed") or text:
                state_file.write_text("closed" if r.get("closed") else "open", encoding="utf-8")
            else:
                state_file.unlink(missing_ok=True)
        if text:
            mark = "CLOSED: no longer accepting applications" if r.get("closed") else "open or unknown"
            path.write_text(f"[{mark}] [posted: {r.get('age') or 'unknown'}]\n{text}\n", encoding="utf-8")
        status = "fetch_failed" if not text else ("truncated" if len(text) > max_chars else "ok")
        row = {"url": r["url"], "status": status, "chars": len(text)}
        if r.get("closed"):
            row["closed"] = True
        if r.get("age"):
            row["age"] = r["age"]
        if text and r.get("unsure"):
            row["unverified"] = True  # whole page text: menus may hide or replace the description
        if status == "fetch_failed":
            row["error"] = r.get("error") or "пусто"
        else:
            row["file"] = str(path)
            row["text"] = text[:max_chars]
        result.append(row)
    return result


def read_stdin_items() -> list[str]:
    data = json.loads(sys.stdin.read() or "[]")
    return [str(x.get("url", "")) if isinstance(x, dict) else str(x) for x in data if x]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("items", nargs="*", help="job links or LinkedIn job ids")
    ap.add_argument("--stdin", action="store_true", help="read a JSON list of links / {url} objects from stdin")
    ap.add_argument("--max-chars", type=int, default=MAX_CHARS)
    ap.add_argument("--budget", type=float, default=420, help="seconds for all downloads together")
    args = ap.parse_args()
    items = list(args.items) + (read_stdin_items() if args.stdin else [])
    deadline.start(args.budget)
    print(json.dumps(report(describe(items, args.max_chars)), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
