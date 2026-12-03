"""Search settings shared by the fetch scripts and the web server.

The settings live in data/search.json and are edited on the site («Поиск»):
- `searches`: LinkedIn public searches (keywords, location, enabled, where); their order is their priority;
- `disabled`: ids of sources switched off (see KNOWN_SOURCES);
- `wishes`: free text for the daily agent, printed by `tracker.py search-notes`;
- `visit_sites`, `web_places`: job sites the agent looks through itself and the places of its web search
  (also printed by `search-notes`);
- `titles`, `title_stop`: the one title filter of all scripted sources (see `is_target_title`);
- `limits`: per-run budgets and the search window (see LIMITS);
- `mandatory_query`: the LinkedIn query for the mandatory companies (the company name is put in front).
A missing or broken file falls back to the built-in defaults, so a bad edit never stops a run.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date
from functools import lru_cache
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
    {"keywords": kw, "location": loc, "enabled": True, "where": where}
    for kw, loc, where in [
        (LEADERS, "Germany", "both"),
        (MANAGERS, "Germany", "both"),
        (LEADERS, "Netherlands", "both"),
        (MANAGERS, "Netherlands", "both"),
        (LEADERS, "Spain", "both"),
        (MANAGERS, "Spain", "both"),
        (LEADERS, "Portugal", "both"),
        (MANAGERS, "Portugal", "both"),
        (LEADERS, "European Union", "linkedin"),
        (MANAGERS, "European Union", "linkedin"),
        (LEADERS, "Remote", "linkedin"),
        (LEADERS, "United Kingdom", "both"),
        (MANAGERS, "United Kingdom", "both"),
        (LEADERS, "Switzerland", "both"),
        (MANAGERS, "Switzerland", "both"),
    ]
]
# Titles and places are two separate lists; a search is every enabled title group in every enabled place, place by place
# (page order = priority for the API quotas). "Worldwide" means: no place in the query.
WORLDWIDE_LOCATION = "Worldwide"
WORLDWIDE_NAMES = ("worldwide", "anywhere", "весь мир", "везде")
MAX_PLACES = 30
MAX_TITLE_GROUPS = 15


def is_worldwide(location: str) -> bool:
    return location.strip().lower() in WORLDWIDE_NAMES


def split_searches(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Old storage (one row per title group and place) -> (title groups, places) in page order."""
    groups: dict[str, dict[str, Any]] = {}
    places: dict[str, dict[str, Any]] = {}
    for r in rows:
        g = groups.setdefault(r["keywords"], {"keywords": r["keywords"], "enabled": False})
        g["enabled"] = g["enabled"] or r["enabled"]
        p = places.setdefault(r["location"], {"location": r["location"], "enabled": False, "where": r["where"], "_wheres": set()})
        p["enabled"] = p["enabled"] or r["enabled"]
        p["_wheres"].add(r["where"])
    for p in places.values():
        wheres = p.pop("_wheres")
        p["where"] = next(iter(wheres)) if len(wheres) == 1 else "both"
    return list(groups.values()), list(places.values())


def combine_searches(groups: list[dict[str, Any]], places: list[dict[str, Any]], worldwide: bool = False) -> list[dict[str, Any]]:
    """Worldwide on: one query per title group without a place comes first and may use every engine; the priority places then
    run on LinkedIn only (free), so they do not spend the SerpApi / JSearch quota."""
    rows: list[dict[str, Any]] = []
    if worldwide:
        rows += [{"keywords": g["keywords"], "location": WORLDWIDE_LOCATION, "enabled": g["enabled"], "where": "both"} for g in groups]
    for p in places:
        where = "linkedin" if worldwide and p["where"] == "both" else p["where"]
        rows += [{"keywords": g["keywords"], "location": p["location"], "enabled": g["enabled"] and p["enabled"], "where": where}
                 for g in groups]
    return rows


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
# Read by the daily agent only (PROMPT.md sources 1b and 2); one entry per line on the site.
# Example lists: replace with the job sites and places of your own search.
DEFAULT_VISIT_SITES: list[str] = [
    "wellfound.com", "startup.jobs", "otta.com / welcometothejungle.com", "stepstone.de", "xing.com",
    "nationalevacaturebank.nl", "infojobs.net", "net-empregos.com", "jobs.ch", "remoteok", "weworkremotely",
    "workingnomads", "euremotejobs", "himalayas.app", "jobicy.com", "remotive.com", "jobgether",
]
DEFAULT_WEB_PLACES: list[str] = [
    "Germany/Berlin/Munich", "Netherlands/Amsterdam", "Spain/Madrid/Barcelona", "Portugal/Lisbon",
    "European Union", "Remote", "United Kingdom/London", "Switzerland/Zurich",
]
MAX_LIST_LINES = 100
MAX_LIST_CHARS = 120


def _validate_lines(raw: Any, default: list[str], what: str) -> list[str]:
    """A short list of one-line entries typed on the site; may be empty. Missing key -> default."""
    if raw is None:
        return list(default)
    if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
        raise ValueError(f"{what}: нужен список строк")
    out = list(dict.fromkeys(x.strip() for x in raw if x.strip()))
    if len(out) > MAX_LIST_LINES or any(len(x) > MAX_LIST_CHARS or not x.isprintable() for x in out):
        raise ValueError(f"{what}: не больше {MAX_LIST_LINES} строк по {MAX_LIST_CHARS} знаков, без служебных символов")
    return out

# key -> (default, min, max, Russian label)
LIMITS: dict[str, tuple[int, int, int, str]] = {
    "serpapi_queries": (8, 0, 9, "Поисков SerpApi в день"),
    "jsearch_reserve": (4, 0, 6, "Запасных поисков JSearch"),
    "linkedin_pages": (1, 1, 3, "Страниц LinkedIn на поиск"),
    "web_searches": (10, 0, 20, "Веб-поисков за запуск"),
    "window_days": (2, 1, 14, "Смотреть назад от прошлого запуска, дней"),
}
DEFAULT_MANDATORY_QUERY = ('"Product Manager" OR "Head of Product" OR "Product Director" OR CPO '
                           'OR "Chief Product Officer" OR "Product Lead"')
MAX_MANDATORY_QUERY_CHARS = 300


# The one title filter of every scripted source that has one (company sites, search APIs, aggregators,
# Telegram, mandatory companies); LinkedIn alerts and public search are not filtered. A phrase matches whole
# words, ignoring case, punctuation, «of» and «the» («Director of Product» = «Director, Product»); `*` ends a word
# stem («директор*»). `title_stop` words reject a matching title unless it also names a senior level.
DEFAULT_TITLES: list[str] = [
    # example profile: product management leaders and senior managers
    "CPO", "Chief Product Officer", "Chief Product", "Head of Product", "Head of Platform",
    "VP Product", "VP Product Management", "Product Director", "Director of Product", "Director Product Management",
    "Group Product Manager", "Group PM", "Product Lead", "Lead Product Manager",
    "Senior Product Manager", "Sr Product Manager", "Principal Product Manager", "Staff Product Manager",
    "Senior Technical Product Manager",
    # Russian
    "директор* по продукту", "директор* по продуктам", "продуктов* директор*", "руководител* продукта",
    "руководител* по продукту", "руководител* продуктового направления", "старш* продакт менеджер*",
    "ведущ* продакт менеджер*", "старш* менеджер* по продукту", "ведущ* менеджер* по продукту",
]
DEFAULT_TITLE_STOP: list[str] = [
    "intern", "internship", "trainee", "junior", "associate", "assistant", "coordinator",
    "marketing", "design", "designer", "analyst", "owner",
]
SENIOR_WORDS = frozenset(("senior", "lead", "head", "director", "vp", "chief", "principal", "руководитель", "директор"))
MAX_TITLES = 300
MAX_TITLE_CHARS = 80


def normalize_title(text: str) -> str:
    """Lower-case words only: «&» is «and», «Vice President» is «vp», «of» / «the» are dropped."""
    s = str(text).lower().replace("ё", "е").replace("&", " and ")
    s = re.sub(r"\bvice[\s-]+president\b", "vp", s)
    return " ".join(w for w in re.findall(r"[\w*]+", s) if w not in ("of", "the"))


@lru_cache(maxsize=16)
def _phrases_re(phrases: tuple[str, ...]) -> re.Pattern[str] | None:
    # one star per word, at its end: several in a row would make the search take forever
    parts = [" ".join(re.escape(w.replace("*", "")) + (r"\w*" if "*" in w else "") for w in n.split())
             for n in map(normalize_title, phrases) if n.replace("*", "").strip()]
    return re.compile(r"(?<!\S)(?:" + "|".join(parts) + r")(?!\S)") if parts else None


def title_matches(title: str, titles: list[str], stop: list[str]) -> bool:
    """A wanted phrase and no stop word, in the whole title, in the title without its «(…)» remarks or in one
    of the roles of «A / B» («Product Owner / Product Manager» passes as «Product Manager»)."""
    wanted, unwanted = _phrases_re(tuple(titles)), _phrases_re(tuple(stop))
    if not wanted:
        return False
    title = str(title)
    for part in (title, re.sub(r"\([^()]*\)", " ", title), *re.split(r"[/|]", title)):
        text = normalize_title(part).replace("*", " ")
        if wanted.search(text) and not (unwanted and unwanted.search(text) and not SENIOR_WORDS & set(text.split())):
            return True
    return False


_titles_cache: dict[Path, tuple[float, list[str], list[str]]] = {}


def is_target_title(title: str, path: Path = SEARCH_PATH) -> bool:
    """Does a scripted source pass this title on to the agent? Lists from data/search.json."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    cached = _titles_cache.get(path)
    if not cached or cached[0] != mtime:
        cfg = load(path)
        cached = _titles_cache[path] = (mtime, cfg["titles"], cfg["title_stop"])
    return title_matches(title, cached[1], cached[2])


def _validate_titles(raw: Any, default: list[str], what: str) -> list[str]:
    if raw is None:  # old files without the key stay valid
        return list(default)
    if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
        raise ValueError(f"{what}: нужен список строк")
    out: list[str] = []
    for line in (x.strip() for x in raw):
        if not line or line in out:
            continue
        words = normalize_title(line).split()
        if len(line) > MAX_TITLE_CHARS or not words or any("*" in w and not re.fullmatch(r"[^*]{3,}\*", w) for w in words):
            raise ValueError(f"{what}: строка «{line[:40]}» не годится (до {MAX_TITLE_CHARS} знаков; * только одна, в конце слова, после трёх букв)")
        out.append(line)
    if len(out) > MAX_TITLES:
        raise ValueError(f"{what}: не больше {MAX_TITLES} строк")
    return out


def default_limits() -> dict[str, int]:
    return {k: v[0] for k, v in LIMITS.items()}


def _validate_limits(raw: Any) -> dict[str, int]:
    if raw is None:  # old files without the key stay valid
        return default_limits()
    if not isinstance(raw, dict):
        raise ValueError("limits: ожидался объект")
    out: dict[str, int] = {}
    for key, (default, low, high, label) in LIMITS.items():
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{label}: целое число от {low} до {high}")
        out[key] = value
    return out


def _validate_mandatory_query(raw: Any) -> str:
    if raw is None:  # old files without the key stay valid
        return DEFAULT_MANDATORY_QUERY
    what = "Запрос по обязательным компаниям"
    query = raw.strip() if isinstance(raw, str) else ""
    if not query or len(query) > MAX_MANDATORY_QUERY_CHARS:
        raise ValueError(f"{what}: нужен текст до {MAX_MANDATORY_QUERY_CHARS} знаков")
    if any(unicodedata.category(ch).startswith("C") for ch in query):
        raise ValueError(f"{what}: в тексте есть недопустимый символ (например, перенос строки)")
    depth, quoted = 0, False
    for ch in query:
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch in "()":
            depth += 1 if ch == "(" else -1
            if depth < 0:
                break
    if depth or quoted:
        raise ValueError(f"{what}: проверьте скобки и кавычки, каждая открытая должна быть закрыта")
    return query


def default_config() -> dict[str, Any]:
    groups, places = split_searches(DEFAULT_SEARCHES)
    return {"search_titles": groups, "places": places, "worldwide": True, "searches": combine_searches(groups, places, True), "disabled": [], "wishes": "",
            "visit_sites": list(DEFAULT_VISIT_SITES), "web_places": list(DEFAULT_WEB_PLACES),
            "titles": list(DEFAULT_TITLES), "title_stop": list(DEFAULT_TITLE_STOP),
            "telegram_channels": [dict(c) for c in DEFAULT_TELEGRAM_CHANNELS],
            "limits": default_limits(), "mandatory_query": DEFAULT_MANDATORY_QUERY}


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


def _validate_search_lists(raw: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Title groups and places. Old files only have `searches` (one row per group and place): those are split."""
    if "places" not in raw and "search_titles" not in raw:
        rows_in = raw.get("searches")
        if not isinstance(rows_in, list) or len(rows_in) > MAX_SEARCHES:
            raise ValueError(f"searches: нужен список, не больше {MAX_SEARCHES} поисков")
        rows: list[dict[str, Any]] = []
        for i, r in enumerate(rows_in, 1):
            if not isinstance(r, dict):
                raise ValueError(f"Поиск {i}: ожидался объект")
            rows.append({"keywords": str(r.get("keywords", "")).strip(), "location": str(r.get("location", "")).strip(),
                         "enabled": r.get("enabled") is not False, "where": r.get("where", "both")})
        groups_in, places_in = split_searches(rows) if rows else ([], [])
    else:
        groups_in, places_in = raw.get("search_titles"), raw.get("places")
    if not isinstance(groups_in, list) or not isinstance(places_in, list):
        raise ValueError("search_titles и places: нужны списки")
    if len(groups_in) > MAX_TITLE_GROUPS or len(places_in) > MAX_PLACES:
        raise ValueError(f"Не больше {MAX_TITLE_GROUPS} групп должностей и {MAX_PLACES} мест")
    groups, places = [], []
    for i, g in enumerate(groups_in, 1):
        kw = str(g.get("keywords", "")).strip() if isinstance(g, dict) else ""
        if not kw or len(kw) > 200:
            raise ValueError(f"Должности {i}: укажи названия через OR (до 200 символов)")
        groups.append({"keywords": kw, "enabled": g.get("enabled") is not False})
    for i, p in enumerate(places_in, 1):
        loc = str(p.get("location", "")).strip() if isinstance(p, dict) else ""
        if not loc or len(loc) > 80:
            raise ValueError(f"Место {i}: укажи место (до 80 символов)")
        where = p.get("where", "both")
        if where not in WHERE_VALUES:
            raise ValueError(f"Место «{loc}»: «где искать» должно быть одно из {', '.join(WHERE_VALUES)}")
        places.append({"location": loc, "enabled": p.get("enabled") is not False, "where": where})
    return groups, places


def validate(raw: Any) -> dict[str, Any]:
    """Return a clean config or raise ValueError with a Russian message."""
    if not isinstance(raw, dict):
        raise ValueError("Ожидался объект с полями searches, disabled, wishes")
    groups, places = _validate_search_lists(raw)
    # old files (no `places`): searches stay as they were, "worldwide" is off until switched on on the site
    worldwide = bool(raw.get("worldwide", False)) if "places" in raw or "search_titles" in raw else False
    searches = combine_searches(groups, places, worldwide)
    if len(searches) > MAX_SEARCHES:
        raise ValueError(f"Должности × места дают {len(searches)} поисков, а можно не больше {MAX_SEARCHES}: уберите часть должностей или мест")
    if not any(s["enabled"] for s in searches):
        raise ValueError("Нужна хотя бы одна включённая должность и одно включённое место")
    disabled_in = raw.get("disabled", [])
    if not isinstance(disabled_in, list) or any(d not in KNOWN_SOURCES for d in disabled_in):
        raise ValueError("disabled: неизвестный источник")
    wishes = raw.get("wishes", "")
    if not isinstance(wishes, str) or len(wishes) > MAX_WISHES_CHARS:
        raise ValueError(f"wishes: текст до {MAX_WISHES_CHARS} символов")
    titles = _validate_titles(raw.get("titles"), DEFAULT_TITLES, "Названия должностей")
    if not titles:
        raise ValueError("Названия должностей: нужна хотя бы одна строка, иначе сайты компаний и API ничего не найдут")
    return {"search_titles": groups, "places": places, "worldwide": worldwide, "searches": searches, "disabled": sorted(set(disabled_in)), "wishes": wishes.strip(),
            "visit_sites": _validate_lines(raw.get("visit_sites"), DEFAULT_VISIT_SITES, "Сайты для обхода"),
            "web_places": _validate_lines(raw.get("web_places"), DEFAULT_WEB_PLACES, "Места веб-поиска"),
            "titles": titles, "title_stop": _validate_titles(raw.get("title_stop"), DEFAULT_TITLE_STOP, "Стоп-слова"),
            "telegram_channels": _validate_channels(raw.get("telegram_channels")),
            "limits": _validate_limits(raw.get("limits")),
            "mandatory_query": _validate_mandatory_query(raw.get("mandatory_query"))}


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


def enabled_searches(path: Path = SEARCH_PATH, kind: str = "linkedin") -> list[tuple[str, str]]:
    """Enabled searches for one engine, in page order: kind is "linkedin" (public LinkedIn search) or "google" (Google Jobs and the APIs)."""
    return [(s["keywords"], s["location"]) for s in load(path)["searches"]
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
REQUIRED_WORDS = ("score", "verdict")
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
            problems.append(f"Нет слова `{w}`: без него агент не заполнит оценку")
    return problems
