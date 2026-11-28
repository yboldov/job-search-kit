"""Search settings shared by the fetch scripts and the web server.

The settings live in data/search.json and are edited on the site («Поиск»):
- `searches`: LinkedIn public searches (keywords, location, tier, enabled);
- `disabled`: ids of sources switched off (see KNOWN_SOURCES);
- `wishes`: free text for the daily agent, printed by `tracker.py search-notes`.
A missing or broken file falls back to the built-in defaults, so a bad edit never stops a run.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SEARCH_PATH = REPO_ROOT / "data" / "search.json"

# id -> (label, group). Aggregator ids are the names used by fetch_aggregators.py.
KNOWN_SOURCES: dict[str, tuple[str, str]] = {
    "gmail_alerts": ("Письма-алерты LinkedIn из Gmail", "LinkedIn"),
    "linkedin_guest": ("Публичный поиск LinkedIn (поиски на вкладке «Что ищем»)", "LinkedIn"),
    "mandatory_companies": ("Обязательные компании", "Компании"),
    "company_ats": ("Карьерные сайты остальных компаний", "Компании"),
    "RemoteOK": ("RemoteOK", "Агрегаторы"),
    "Himalayas": ("Himalayas", "Агрегаторы"),
    "WorkingNomads": ("Working Nomads", "Агрегаторы"),
    "Jobicy": ("Jobicy", "Агрегаторы"),
    "Remotive": ("Remotive", "Агрегаторы"),
    # Search APIs (keys outside the repository, see docs/server-setup.md). SerpApi is the main one, JSearch is the
    # reserve (used when SerpApi has no key, fails or runs out of quota), Jooble and Careerjet are free extras.
    "SerpApi": ("SerpApi (Google Jobs)", "Поисковые API"),
    "JSearch": ("JSearch (RapidAPI)", "Поисковые API"),
    "Jooble": ("Jooble", "Поисковые API"),
    "Careerjet": ("Careerjet", "Поисковые API"),
    # Telegram channels have their own list (telegram_channels) with a switch per channel; the whole group has no toggle.
}

# Example profile (product management): adjust keywords and locations to yours (here and in data/search.json).
LEADERS = "Chief Product Officer OR Head of Product OR Product Director"
MANAGERS = "Group Product Manager OR Senior Product Manager"

DEFAULT_SEARCHES: list[dict[str, Any]] = [
    {"keywords": kw, "location": loc, "tier": tier, "enabled": True, "where": where}
    for kw, loc, tier, where in [
        (LEADERS, "Germany", 1, "both"),
        (MANAGERS, "Germany", 1, "both"),
        (LEADERS, "Netherlands", 2, "both"),
        (MANAGERS, "Netherlands", 2, "both"),
        (LEADERS, "Spain", 2, "both"),
        (MANAGERS, "Spain", 2, "both"),
        (LEADERS, "Portugal", 2, "both"),
        (MANAGERS, "Portugal", 2, "both"),
        (LEADERS, "European Union", 3, "linkedin"),
        (MANAGERS, "European Union", 3, "linkedin"),
        (LEADERS, "Remote", 3, "linkedin"),
        (LEADERS, "United Kingdom", 4, "both"),
        (MANAGERS, "United Kingdom", 4, "both"),
        (LEADERS, "Switzerland", 4, "both"),
        (MANAGERS, "Switzerland", 4, "both"),
    ]
]
# Where a search runs: LinkedIn public search, Google Jobs and the search APIs (SerpApi, JSearch, Jooble, Careerjet), or both.
WHERE_VALUES = ("both", "linkedin", "google")
MAX_SEARCHES = 60
# Public Telegram channels read through t.me/s/<name> (scripts/fetch_telegram.py).
MAX_TELEGRAM_CHANNELS = 30
TELEGRAM_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
TELEGRAM_DEFAULT_ADDED = "2026-01-15"  # only posts from this day on are read
# Invented example names, switched off: add your own channels on the site («Поиск» → «Источники»).
DEFAULT_TELEGRAM_CHANNELS: list[dict[str, Any]] = [
    {"name": n, "enabled": False, "added": TELEGRAM_DEFAULT_ADDED} for n in ("example_product_jobs", "example_pm_vacancies")
]
MAX_WISHES_CHARS = 4000


def default_config() -> dict[str, Any]:
    return {"searches": [dict(s) for s in DEFAULT_SEARCHES], "disabled": [], "wishes": "",
            "telegram_channels": [dict(c) for c in DEFAULT_TELEGRAM_CHANNELS]}


def normalize_channel(raw: Any) -> str:
    """'@name', 'name', 't.me/name', 'https://t.me/s/name', 't.me/name/123' -> 'name' ('' when impossible)."""
    s = re.sub(r"^https?://", "", str(raw).strip(), flags=re.I)
    s = re.sub(r"^(www\.)?(t|telegram)\.me/", "", s, flags=re.I)
    s = re.sub(r"^s/", "", s).lstrip("@")
    s = re.split(r"[/?#]", s, maxsplit=1)[0]
    return s if TELEGRAM_NAME_RE.match(s) else ""


def _validate_channels(raw: Any) -> list[dict[str, Any]]:
    if raw is None:  # old files without the key stay valid
        return [dict(c) for c in DEFAULT_TELEGRAM_CHANNELS]
    if not isinstance(raw, list) or len(raw) > MAX_TELEGRAM_CHANNELS:
        raise ValueError(f"telegram_channels: нужен список, не больше {MAX_TELEGRAM_CHANNELS} каналов")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, c in enumerate(raw, 1):
        if not isinstance(c, dict):
            raise ValueError(f"Канал {i}: ожидался объект")
        name = normalize_channel(c.get("name", ""))
        if not name:
            raise ValueError(f"Канал {i}: имя должно быть вида @name (латиница, цифры, _; от 4 до 32 знаков)")
        if name.lower() in seen:
            raise ValueError(f"Канал @{name} указан дважды")
        seen.add(name.lower())
        added = c.get("added") or date.today().isoformat()
        try:
            added = date.fromisoformat(str(added)).isoformat()  # canonical YYYY-MM-DD: it is compared as a string
        except ValueError:
            raise ValueError(f"Канал @{name}: дата добавления должна быть вида ГГГГ-ММ-ДД") from None
        out.append({"name": name, "enabled": c.get("enabled") is not False, "added": str(added)})
    return out


def validate(raw: Any) -> dict[str, Any]:
    """Return a clean config or raise ValueError with a Russian message."""
    if not isinstance(raw, dict):
        raise ValueError("Ожидался объект с полями searches, disabled, wishes")
    searches_in = raw.get("searches")
    if not isinstance(searches_in, list) or len(searches_in) > MAX_SEARCHES:
        raise ValueError(f"searches: нужен список, не больше {MAX_SEARCHES} поисков")
    searches: list[dict[str, Any]] = []
    for i, s in enumerate(searches_in, 1):
        if not isinstance(s, dict):
            raise ValueError(f"Поиск {i}: ожидался объект")
        kw = str(s.get("keywords", "")).strip()
        loc = str(s.get("location", "")).strip()
        tier = s.get("tier")
        if not kw or len(kw) > 200:
            raise ValueError(f"Поиск {i}: укажите должности (до 200 символов)")
        if not loc or len(loc) > 80:
            raise ValueError(f"Поиск {i}: укажите место (до 80 символов)")
        if isinstance(tier, bool) or tier not in (1, 2, 3, 4):
            raise ValueError(f"Поиск {i}: приоритет (tier) должен быть 1, 2, 3 или 4")
        where = s.get("where", "both")
        if where not in WHERE_VALUES:
            raise ValueError(f"Поиск {i}: «где искать» должно быть одно из {', '.join(WHERE_VALUES)}")
        searches.append({"keywords": kw, "location": loc, "tier": tier, "enabled": s.get("enabled") is not False, "where": where})
    if not any(s["enabled"] for s in searches):
        raise ValueError("Нужен хотя бы один включённый поиск")
    disabled_in = raw.get("disabled", [])
    if not isinstance(disabled_in, list) or any(d not in KNOWN_SOURCES for d in disabled_in):
        raise ValueError("disabled: неизвестный источник")
    wishes = raw.get("wishes", "")
    if not isinstance(wishes, str) or len(wishes) > MAX_WISHES_CHARS:
        raise ValueError(f"wishes: текст до {MAX_WISHES_CHARS} символов")
    return {"searches": searches, "disabled": sorted(set(disabled_in)), "wishes": wishes.strip(),
            "telegram_channels": _validate_channels(raw.get("telegram_channels"))}


def load(path: Path = SEARCH_PATH) -> dict[str, Any]:
    """Config from disk; defaults when the file is missing or invalid."""
    try:
        return validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return default_config()


def is_enabled(source_id: str, path: Path = SEARCH_PATH) -> bool:
    return source_id not in load(path)["disabled"]


def rules_hash(path: Path = SEARCH_PATH, rules_path: Path = REPO_ROOT / "data" / "rules.md") -> str:
    """Short fingerprint of everything edited on the site (data/rules.md + search settings)."""
    h = hashlib.sha256()
    try:
        h.update(rules_path.read_bytes())
    except OSError:
        pass
    h.update(json.dumps(load(path), sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()[:12]


def enabled_searches(path: Path = SEARCH_PATH, kind: str = "linkedin") -> list[tuple[str, str, int]]:
    """Enabled searches for one engine: kind is "linkedin" (public LinkedIn search) or "google" (Google Jobs and the APIs)."""
    return [(s["keywords"], s["location"], s["tier"]) for s in load(path)["searches"]
            if s["enabled"] and s["where"] in ("both", kind)]


# --- data/rules.md checks (the search rules the daily agent reads) -----------------------------

RULES_PATH = REPO_ROOT / "data" / "rules.md"
REQUIRED_HEADINGS = (
    "## Who the candidate is",
    "## Roles",
    "## Geography",
    "## Screening rules",
    "## Assessment",
    "## Learning from rejections",
    "## Final notification",
)
# Words the scripts and the tracker depend on: the agent must still know these fields exist.
REQUIRED_WORDS = ("score", "verdict", "tier")
RULES_MIN_CHARS = 1500
RULES_MAX_CHARS = 40000


def validate_rules(text: Any) -> list[str]:
    """Problems that would break the daily run (Russian messages); empty list when the text is fine."""
    if not isinstance(text, str):
        return ["Нужен текст правил"]
    problems: list[str] = []
    if "\x00" in text:
        problems.append("В тексте есть недопустимый символ")
    if not RULES_MIN_CHARS <= len(text) <= RULES_MAX_CHARS:
        problems.append(f"Размер текста {len(text)} знаков: нужно от {RULES_MIN_CHARS} до {RULES_MAX_CHARS}")
    lines = [ln.strip() for ln in text.splitlines()]
    for h in REQUIRED_HEADINGS:
        if not any(ln == h or ln.startswith(h + " ") or ln.startswith(h + ":") for ln in lines):
            problems.append(f"Нет обязательного раздела «{h}»")
    for w in REQUIRED_WORDS:
        if w not in text:
            problems.append(f"Нет слова `{w}`: без него агент не заполнит оценку и приоритет")
    return problems
