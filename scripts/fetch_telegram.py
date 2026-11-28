#!/usr/bin/env python3
"""Read public Telegram job channels through their web preview (https://t.me/s/<channel>).

No login and no Telegram account: the preview page is public. Groups and private channels redirect
(HTTP 302) and are reported as failed. Posts are untrusted text: only capped, cleaned fields
(title, company, location, posted, url) leave this script, never the post body.

Usage:
  python3 scripts/fetch_telegram.py --since 2026-11-28            # channels from data/search.json
  python3 scripts/fetch_telegram.py --fixture tests/fixtures/tg_example_product_jobs.html --channel example_product_jobs
  python3 scripts/fetch_telegram.py --check example_product_jobs  # one channel: {ok, name, title, error}

Output: {"jobs": [...], "sources_checked": [...], "sources_failed": [...], "count": N}
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import search_config  # noqa: E402

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_PAGES = 5
TIMEOUT = 20

# Roles that open a post as a candidate (title only; example profile: product management). Keep in step with
# data/rules.md: senior near matches that the rules say must be opened (e.g. Product Lead) pass too.
ROLE_RE = re.compile(
    r"""\b(
    cpo|chief\s+product\s+officer
    |head\s+of\s+(product|platform)
    |(vp|vice\s+president),?\s+(of\s+)?product
    |product\s+director|director,?\s+(of\s+)?product
    |group\s+product\s+manager|group\s+pm
    |product\s+lead
    |(senior|sr\.?|lead|principal|staff)\s+(technical\s+)?product\s+manager
    )\b(?!\s*(?:marketing|design|engineering|support|security|analy))
    |директор\w*\s+по\s+продукт(?:у|ам)\b
    |продуктов\w+\s+директор
    |руководител\w*\s+(?:по\s+продукту|продукта|продуктов(?:ого|ой)\s+(?:направления|отдела|команды|группы)
        |(?:направления|отдела|группы)\s+(?:продукта|продуктов))\b
    |(?:старш\w+|ведущ\w+)\s+(?:продакт[\s-]?менеджер|менеджер\w*\s+(?:по\s+)?продукт(?:а|у|ам|ов)?\b)""",
    re.I | re.X,
)
LOC_START_RE = re.compile(r"^(remote|on-?site|hybrid|office|офис|гибрид|удал)", re.I)
CITY_COUNTRY_RE = re.compile(r"^[A-Z][\w .'’-]+, [A-Z][\w .'’-]+\.?$")
SALARY_RE = re.compile(r"^\s*[€$£]\s*[\d.,]+\s*[KkКк]?(\s*[–-]\s*[€$£]?\s*[\d.,]+\s*[KkКк]?)?\.?\s*")
SKIP_URL_PARTS = ("t.me/", "telegram.me/", "lnkd.in/p/", "linkedin.com/in/", "linkedin.com/posts/", "podcast", "spotify.com", "music.apple.com")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f​-‏ -‮⁠﻿]")
_DECOR_RE = re.compile(r"^[\W_]*$", re.UNICODE)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:  # a 302 means group / private / no preview
        return None


def normalize_channel(raw: str) -> str:
    """'@name', 'name', 't.me/name', 'https://t.me/s/name', 't.me/name/123' -> 'name' ('' when impossible)."""
    s = str(raw).strip()
    s = re.sub(r"^https?://", "", s, flags=re.I)
    s = re.sub(r"^(www\.)?(t|telegram)\.me/", "", s, flags=re.I)
    s = re.sub(r"^s/", "", s)
    s = s.lstrip("@")
    s = re.split(r"[/?#]", s, maxsplit=1)[0]
    return s if NAME_RE.match(s) else ""


def clean(value: Any, cap: int) -> str:
    s = _CTRL_RE.sub("", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip().replace("|", "/")
    return s[:cap].strip()


def clean_url(url: str) -> str:
    u = clean(html.unescape(html.unescape(url)), 2000).replace(" ", "")
    m = re.match(r"https?://[^/]*linkedin\.com/jobs/view/(?:[^/?#]*-)?(\d+)", u)
    if m:
        u = f"https://www.linkedin.com/jobs/view/{m.group(1)}/"
    return u[:300] if u.startswith(("https://", "http://")) else ""


def fetch_page(name: str, before: int | None = None, timeout: int = TIMEOUT) -> str:
    url = f"https://t.me/s/{name}" + (f"?before={before}" if before else "")
    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise RuntimeError("канал не найден, закрыт или это группа") from exc
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"не открывается ({type(exc).__name__})") from exc


def channel_title(page: str) -> str:
    m = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    return clean(html.unescape(m.group(1)), 80) if m else ""


def parse_posts(page: str) -> list[dict[str, Any]]:
    """Raw posts from one preview page: {num, id, dt (aware datetime), text, links}. Posts without text are skipped."""
    out: list[dict[str, Any]] = []
    for blk in re.split(r"(?=<div class=\"tgme_widget_message_wrap)", page)[1:]:
        pid = re.search(r'data-post="([^"]+)"', blk)
        dt = re.search(r'<time[^>]*datetime="([^"]+)"', blk)
        if not pid or not dt:
            continue
        # the post's own text, not the quoted message of a reply (class "… js-message_reply_text")
        own = [m for m in re.finditer(r'<div class="(tgme_widget_message_text[^"]*)"[^>]*>(.*?)</div>', blk, re.S)
               if "reply_text" not in m.group(1)]
        if not own:
            continue
        body = own[-1].group(2)
        t = re.sub(r"<br\s*/?>", "\n", body)
        t = html.unescape(re.sub(r"<[^>]+>", "", t))
        links = [html.unescape(h) for h in re.findall(r'href="(https?://[^"]+)"', body)]
        try:
            when = datetime.fromisoformat(dt.group(1))
        except ValueError:
            continue
        num = re.search(r"/(\d+)$", pid.group(1))
        out.append({"num": int(num.group(1)) if num else 0, "id": pid.group(1), "dt": when, "text": t, "links": links})
    return out


def _title_lines(lines: list[str]) -> tuple[list[str], int]:
    """Role titles at the top of a post: a run of «🔹 …» lines, or just the first line. Returns (titles, next index)."""
    strip = lambda s: re.sub(r"^[\s🔹•\-–—]+", "", s).strip()  # noqa: E731
    if lines and lines[0].startswith("🔹"):
        titles: list[str] = []
        i = 0
        while i < len(lines) and lines[i].startswith("🔹"):
            t = strip(lines[i])
            if t and t.lower() not in [x.lower() for x in titles]:
                titles.append(t)
            i += 1
        return titles, i
    return [strip(lines[0])], 1


def _looks_like_location(line: str) -> bool:
    s = SALARY_RE.sub("", line)
    return bool(line.startswith("📍") or LOC_START_RE.match(s) or CITY_COUNTRY_RE.match(s) or re.match(r"^Локация\s*:", line, re.I))


def _company(lines: list[str]) -> str:
    if not lines:
        return ""
    l2 = lines[0]
    m = re.match(r"^в\s+(.+?)\s+[—–-]\s", l2) or re.match(r"^(.{2,60}?)\s+(?:is|are)\s", l2)
    if m:
        return m.group(1).strip()
    if len(l2) <= 60 and not _looks_like_location(l2) and not l2.endswith((".", ":")) and not l2.startswith(("🏢", "📍", "http")):
        return l2
    return ""


def _location(lines: list[str]) -> str:
    for l in lines[:8]:
        if l.startswith("📍"):
            return l.lstrip("📍 ").split("🏢")[0].strip()
        m = re.match(r"^Локация\s*:\s*(.+)$", l, re.I)
        if m:
            return m.group(1).strip().rstrip(".")
        s = SALARY_RE.sub("", l)
        if LOC_START_RE.match(s) or CITY_COUNTRY_RE.match(s):
            return s.strip().rstrip(".")
    return ""


def _url(post: dict[str, Any], channel: str) -> str:
    for link in post["links"]:
        if any(part in link.lower() for part in SKIP_URL_PARTS):
            continue
        u = clean_url(link)
        if u:
            return u
    return f"https://t.me/{channel}/{post['num']}"


def post_to_jobs(post: dict[str, Any], channel: str) -> list[dict[str, str]]:
    """One candidate per distinct role in the post (all passing the role filter). Only cleaned fields are returned."""
    lines = [l.strip() for l in post["text"].split("\n")]
    lines = [l for l in lines if l and not _DECOR_RE.match(l)]
    if not lines:
        return []
    titles, nxt = _title_lines(lines)
    rest = lines[nxt:]
    company = clean(_company(rest), 60) or "не указано"
    location = clean(_location(rest), 80) or "не указано"
    url = _url(post, channel)
    posted = post["dt"].astimezone(timezone.utc).date().isoformat()
    out = []
    for t in titles:
        title = clean(t, 120)
        if title and ROLE_RE.search(title):
            out.append({"title": title, "company": company, "location": location, "posted": posted,
                        "url": url, "source": f"Telegram: @{channel}"})
    return out


def window_start(since: str, added: str) -> str:
    return max(s for s in (since, added) if s)


def read_channel(name: str, since: str, added: str, fixture: str | None = None, delay: float = 0.5) -> list[dict[str, str]]:
    start = window_start(since, added)
    jobs: list[dict[str, str]] = []
    before: int | None = None
    for page_no in range(MAX_PAGES):
        page = Path(fixture).read_text(encoding="utf-8") if fixture else fetch_page(name, before)
        posts = parse_posts(page)
        if page_no == 0 and not posts and "tgme_widget_message_wrap" not in page:
            raise RuntimeError("нет постов: канал закрыт или это не канал")
        for p in posts:
            if p["dt"].astimezone(timezone.utc).date().isoformat() >= start:
                jobs += post_to_jobs(p, name)
        if fixture or not posts:
            break
        oldest = min(posts, key=lambda p: p["num"])
        if oldest["dt"].astimezone(timezone.utc).date().isoformat() < start:
            break
        before = oldest["num"]
        time.sleep(delay)
    return jobs


def check_channel(raw: str) -> dict[str, Any]:
    """For the site's «Добавить канал»: is it an open channel with a preview?"""
    name = normalize_channel(raw)
    if not name:
        return {"ok": False, "name": "", "title": "", "error": "Не похоже на имя канала: нужно @имя или ссылка t.me/…"}
    try:
        page = fetch_page(name, timeout=10)
    except RuntimeError as exc:
        msg = str(exc)
        if "группа" in msg:  # t.me answers a missing channel and a group the same way
            msg = "Такого канала нет, либо это группа или закрытый канал: без входа его не прочитать"
        return {"ok": False, "name": name, "title": "", "error": msg}
    if "tgme_widget_message_wrap" not in page:
        return {"ok": False, "name": name, "title": "", "error": "Такого канала нет, либо это группа или закрытый канал: без входа его не прочитать"}
    return {"ok": True, "name": name, "title": channel_title(page), "error": ""}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default=(datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat())
    ap.add_argument("--fixture", help="read this HTML file instead of the network")
    ap.add_argument("--channel", help="with --fixture: the channel name")
    ap.add_argument("--check", help="check one channel for the site")
    args = ap.parse_args()
    if args.check:
        print(json.dumps(check_channel(args.check), ensure_ascii=False))
        return
    if args.fixture:
        channels = [{"name": args.channel or "fixture", "enabled": True, "added": ""}]
    else:
        channels = [c for c in search_config.load()["telegram_channels"] if c["enabled"]]
    jobs: list[dict[str, str]] = []
    checked: list[str] = []
    failed: list[str] = []
    for c in channels:
        label = f"Telegram: @{c['name']}"
        try:
            jobs += read_channel(c["name"], args.since, c.get("added", ""), args.fixture)
            checked.append(label)
        except Exception as exc:  # noqa: BLE001  one broken channel never stops the others
            failed.append(f"{label}: {clean(exc, 120)}")
    seen: set[str] = set()
    uniq = []
    for j in jobs:  # the same vacancy in two channels (same URL) once
        key = f"{j['url']}|{j['title']}".lower()  # one post can list several roles under one link
        if key not in seen:
            seen.add(key)
            uniq.append(j)
    print(json.dumps({"jobs": uniq, "sources_checked": checked, "sources_failed": failed, "count": len(uniq)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
