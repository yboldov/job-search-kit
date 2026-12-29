#!/usr/bin/env python3
"""Deterministic tracker CLI for the Job-Search automation.

Handles search-window calculation, deduplication against data/jobs.json,
appending validated jobs, and recording daily run metadata in data/runs.json.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import semantic

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
JOBS_PATH = DATA_DIR / "jobs.json"
COMPANIES_PATH = DATA_DIR / "companies.json"
RUNS_PATH = DATA_DIR / "runs.json"

ALLOWED_ROLES = {"cpo", "head_product", "product_director", "group_pm", "senior_pm"}
ALLOWED_FORMATS = {"офис", "гибрид", "удалённо", "релокация"}
ALLOWED_VERDICTS = {"apply", "caution", "skip"}
ALLOWED_STATUSES = ("new", "later", "rejected", "applied")
# What happened after applying. Kept apart from `status` (it stays "applied"): the site and the agent follow
# applications by that status. An applied job without `stage` counts as "sent".
STAGES = ("sent", "replied", "interview", "offer", "declined")
CHANNELS = ("applied", "recruiter", "referral")
RESUMES = ("LEAD", "PM")  # the tags of RESUME_FILES in cover_letter.py; the same list is in web/index.html
APPLICATION_KEYS = ("stage", "stage_changed", "stage_log", "channel", "resume_sent", "interview_at")
MANUAL_SOURCE = "вручную"
# `verdict` follows the score; the same limits are in verdictOf (web/index.html) and data/rules.md
APPLY_SCORE, CAUTION_SCORE = 80, 50
REJECT_REASON_LABELS = {
    "local_language": "нужен местный язык",
    "company_too_big": "компания слишком большая",
    "wrong_role": "не та роль",
    "wrong_country": "не та страна",
    "wrong_industry": "не та отрасль",
    "closed": "вакансия закрыта",
    "other": "другое",
}
LIST_LIMITS = {"strengths": 4, "gaps": 4, "red_flags": 3}


def today_utc() -> date:
    """Return current date in UTC."""
    return datetime.now(timezone.utc).date()


def load_json(path: Path) -> list[dict[str, Any]]:
    """Load a JSON list from disk, returning [] if missing."""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError(f"Expected JSON list in {path}")
    return data


def save_json(path: Path, data: list[dict[str, Any]]) -> None:
    """Write a JSON list with stable formatting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def normalize_url(url: str) -> str:
    """Normalize URL for reliable deduplication."""
    raw = url.strip().rstrip("/")
    parsed = urlparse(raw)
    if "linkedin.com" in parsed.netloc and "/jobs/view/" in parsed.path:
        match = re.search(r"/jobs/view/(\d+)", parsed.path)
        if match:
            return f"https://www.linkedin.com/jobs/view/{match.group(1)}"
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".lower()


def normalize_pair(company: str, title: str) -> tuple[str, str]:
    """Normalize (company, title) pair for deduplication."""
    clean = lambda s: re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s.lower())).strip()
    return clean(company), clean(title)


def compute_window(ref_date: date | None = None) -> dict[str, Any]:
    """Compute search window and one-time expansion flags from runs.json and companies.json."""
    import search_config

    now_date = ref_date or today_utc()
    runs = load_json(RUNS_PATH)
    companies = load_json(COMPANIES_PATH)

    if not runs:
        base_start = now_date - timedelta(days=30)
    else:
        latest_str = max(r["date"] for r in runs if r.get("date"))
        latest_date = date.fromisoformat(latest_str)
        base_start = latest_date - timedelta(days=search_config.load()["limits"]["window_days"])

    checked_names: set[str] = set()  # exact names: a checked «Metaplay» must not count as «Meta»
    checked_text = ""  # old runs kept must_checked as free text: substring match there, as before
    for r in runs:
        mc = r.get("must_checked", "")
        if isinstance(mc, list):
            checked_names.update(str(x).strip().lower() for x in mc)
        else:
            checked_text += " " + str(mc).lower()
    new_must_companies = [
        c["name"]
        for c in companies
        if c.get("must_check") and c["name"].lower() not in checked_names and c["name"].lower() not in checked_text
    ]

    start_dt = datetime.combine(base_start, datetime.min.time(), tzinfo=timezone.utc)
    # seconds from default_since 00:00 UTC until now (for fetch_linkedin_guest.py --seconds), at least a day
    seconds = max(86400, int((datetime.now(timezone.utc) - start_dt).total_seconds()))
    return {
        "today": now_date.isoformat(),
        "default_since": base_start.isoformat(),
        "default_since_slash": base_start.strftime("%Y/%m/%d"),
        "window_seconds": seconds,
        "new_must_companies": new_must_companies,
    }


UNKNOWN_COMPANY = "не указано"  # Telegram posts without a company: the pair company+title is no key then


def dedupe_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter out candidates already present in jobs.json or duplicated within the batch."""
    existing = load_json(JOBS_PATH)
    seen_urls = {normalize_url(j["url"]) for j in existing if j.get("url")}
    seen_pairs = {
        normalize_pair(j.get("company", ""), j.get("title", ""))
        for j in existing
        if j.get("company") and j.get("title")
    }

    unique: list[dict[str, Any]] = []
    for item in candidates:
        url = item.get("url", "")
        company = item.get("company", "")
        title = item.get("title", "")
        norm_u = normalize_url(url) if url else ""
        norm_p = normalize_pair(company, title)

        if norm_u and norm_u in seen_urls:
            continue
        if company and title and norm_p in seen_pairs and company != UNKNOWN_COMPANY:
            continue

        if norm_u:
            seen_urls.add(norm_u)
        if company and title and company != UNKNOWN_COMPANY:
            seen_pairs.add(norm_p)
        unique.append(item)

    return unique


def _clean_list(value: Any, field: str, limit: int) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError(f"assessment.{field} must be a list of strings")
    return [x.strip()[:300] for x in value if x.strip()][:limit]


def validate_assessment(raw: Any) -> dict[str, Any]:
    """Validate an assessment object and return a clean copy (raises ValueError)."""
    if not isinstance(raw, dict):
        raise ValueError("assessment must be an object")
    score = raw.get("score")
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
        raise ValueError(f"assessment.score must be an integer 0-100, got {score!r}")
    verdict = raw.get("verdict")
    if verdict not in ALLOWED_VERDICTS:
        raise ValueError(f"assessment.verdict must be one of {sorted(ALLOWED_VERDICTS)}, got {verdict!r}")
    summary = raw.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("assessment.summary must be a non-empty string")
    verdict = "apply" if score >= APPLY_SCORE else "caution" if score >= CAUTION_SCORE else "skip"
    clean: dict[str, Any] = {"score": score, "verdict": verdict, "summary": summary.strip()[:300]}
    for field, limit in LIST_LIMITS.items():
        clean[field] = _clean_list(raw.get(field), field, limit)
    clean["assessed"] = str(raw.get("assessed") or today_utc().isoformat())
    return clean


def assess_jobs(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge assessment objects into existing jobs by doc_id (all-or-nothing)."""
    jobs = load_json(JOBS_PATH)
    by_id = {j.get("doc_id"): j for j in jobs}
    unknown = [i.get("doc_id") for i in items if i.get("doc_id") not in by_id]
    if unknown:
        raise ValueError(f"Unknown doc_id(s): {unknown}")
    cleaned = [(i["doc_id"], validate_assessment(i.get("assessment"))) for i in items]
    for doc_id, assessment in cleaned:
        by_id[doc_id]["assessment"] = assessment
    save_json(JOBS_PATH, jobs)
    return {"assessed_count": len(cleaned)}


def rejections_summary(limit: int = 15) -> str:
    """Compact text summary of rejected jobs, to feed the screening step."""
    rejected = [j for j in load_json(JOBS_PATH) if j.get("status") == "rejected"]
    counts: dict[str, int] = {}
    for j in rejected:
        for code in j.get("reject_reasons") or []:
            counts[code] = counts.get(code, 0) + 1
    lines = [f"Rejected: {len(rejected)}"]
    if counts:
        lines.append("By reason: " + ", ".join(
            f"{code} ({REJECT_REASON_LABELS.get(code, code)}) x{n}"
            for code, n in sorted(counts.items(), key=lambda kv: -kv[1])
        ))
    else:
        lines.append("By reason: no coded reasons yet")
    lines.append("Recent (company | title | country | reasons | why):")
    recent = sorted(rejected, key=lambda j: j.get("status_changed", ""), reverse=True)[:limit]
    for j in recent:
        codes = ",".join(j.get("reject_reasons") or []) or "-"
        why = (j.get("reject_text") or j.get("user_note") or "").replace("\n", " ").strip()[:120] or "-"
        lines.append(f"{j.get('company', '')} | {j.get('title', '')} | {j.get('country', '')} | {codes} | {why}")
    applied = [j for j in load_json(JOBS_PATH) if j.get("status") == "applied"]
    row = lambda j: f"{j.get('company', '')} | {j.get('title', '')} | {j.get('country', '')} | {j.get('industry') or '-'}"
    answered = [j for j in applied if was_answered(j)]
    lines.append(f"Applied: {len(applied)}, the employer answered: {len(answered)}")
    if answered:
        lines.append("Answered (company | title | country | industry):")
        lines += [row(j) for j in sorted(answered, key=lambda j: j.get("stage_changed", ""), reverse=True)[:limit]]
    lines.append("Recently applied, what the user does choose (company | title | country | industry):")
    lines += [row(j) for j in sorted(applied, key=lambda j: j.get("status_changed", ""), reverse=True)[:limit]]
    return "\n".join(lines)


def set_closed(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Mark jobs closed / suspected closed / open. Item: {doc_id, state: closed|suspect|open|unknown}.

    suspect -> closed_suspect=today; a second suspect on a later day -> closed.
    open -> clears closed and closed_suspect. unknown -> only updates closed_checked.
    """
    jobs = load_json(JOBS_PATH)
    by_id = {j.get("doc_id"): j for j in jobs}
    unknown_ids = [i.get("doc_id") for i in items if i.get("doc_id") not in by_id]
    if unknown_ids:
        raise ValueError(f"Unknown doc_id(s): {unknown_ids}")
    today = today_utc().isoformat()
    newly_closed: list[str] = []
    suspects: list[str] = []
    for item in items:
        job = by_id[item["doc_id"]]
        state = item.get("state")
        if state not in ("closed", "suspect", "open", "unknown"):
            raise ValueError(f"Invalid state {state!r} for {item['doc_id']}")
        job["closed_checked"] = today
        if state == "open":
            job.pop("closed", None)
            job.pop("closed_suspect", None)
        elif state in ("closed", "suspect") and not job.get("closed"):
            first = job.get("closed_suspect")
            if state == "closed" or (first and first < today):
                job["closed"] = first or today
                job.pop("closed_suspect", None)
                newly_closed.append(job["doc_id"])
            else:
                job["closed_suspect"] = today
                suspects.append(job["doc_id"])
    save_json(JOBS_PATH, jobs)
    return {"closed": newly_closed, "suspect": suspects}


def apply_status(job: dict[str, Any], new_status: str, changed_at: str) -> None:
    """Set a job's status the same way for the site and the CLI.

    No automatic follow-up date is set any more (2026-12-04); an old automatic
    one (follow_up_auto true) is dropped on any status change. A date set by
    hand stays.
    """
    if new_status not in ALLOWED_STATUSES:
        raise ValueError(f"Invalid status {new_status!r}; expected one of {', '.join(ALLOWED_STATUSES)}")
    job["status"] = new_status
    job["status_changed"] = changed_at
    if job.get("follow_up_auto") is True:
        job.pop("follow_up", None)
        job.pop("follow_up_auto", None)
    if new_status == "applied":
        if "stage" not in job:
            import cover_letter

            job.update(stage="sent", stage_changed=changed_at, stage_log=[{"stage": "sent", "at": changed_at, "by": "site"}])
            job.setdefault("channel", "applied")
            job.setdefault("resume_sent", cover_letter.resume_tag(job))
    elif job.get("stage") == "sent" and not was_answered(job):  # a mistaken click leaves no trace
        for key in APPLICATION_KEYS:
            job.pop(key, None)


def was_answered(job: dict[str, Any]) -> bool:
    """The employer once showed interest (a later refusal does not undo it)."""
    stages = {job.get("stage")} | {e.get("stage") for e in job.get("stage_log") or [] if isinstance(e, dict)}
    return bool(stages & {"replied", "interview", "offer"})


def _interview_time(value: Any) -> str:
    """YYYY-MM-DDTHH:MM, the user's local time."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
        raise ValueError("Дата интервью: нужен вид ГГГГ-ММ-ДДTЧЧ:ММ")
    if not 2020 <= datetime.fromisoformat(value).year <= 2100:
        raise ValueError("Дата интервью: неверный год")
    return value


def update_application(job: dict[str, Any], changes: dict[str, Any], at: str, by: str = "site") -> None:
    """Change stage / channel / resume_sent / interview_at of an applied job. `by` is "site" or "auto" (a script or an agent):
    "auto" never moves a stage back, so it cannot undo what the user set."""
    if job.get("status") != "applied":
        raise ValueError("Этап есть только у вакансий, на которые был отклик")
    unknown = set(changes) - {"stage", "channel", "resume_sent", "interview_at"}
    if unknown or not changes:
        raise ValueError(f"Неизвестные поля: {', '.join(sorted(unknown))}" if unknown else "Нечего менять")
    for key, allowed in (("stage", STAGES), ("channel", CHANNELS), ("resume_sent", RESUMES)):
        if key in changes and changes[key] not in allowed:
            raise ValueError(f"{key}: можно только {', '.join(allowed)}")
    current = job.get("stage") or "sent"
    stage = changes.get("stage", current)
    when = changes.get("interview_at")
    if when is not None:
        when = _interview_time(when)
        if "stage" not in changes and current in ("sent", "replied"):
            stage = "interview"
    if by == "auto" and (current == "declined" or STAGES.index(stage) < STAGES.index(current)):
        if stage != current:
            raise ValueError(f"Этап «{current}» уже дальше, чем «{stage}»: автоматически назад не меняю")
    if "interview_at" in changes:
        if when is None:
            job.pop("interview_at", None)
        else:
            job["interview_at"] = when
    for key in ("channel", "resume_sent"):
        if key in changes:
            job[key] = changes[key]
    if stage != current or "stage" not in job:
        job["stage"], job["stage_changed"] = stage, at
        job.setdefault("stage_log", []).append({"stage": stage, "at": at, "by": by})


def find_application(company: str) -> dict[str, Any]:
    """The one applied job of this employer; ValueError with the candidates when it is not exactly one."""
    key = company_key(company)
    hits = [j for j in load_json(JOBS_PATH) if j.get("status") == "applied" and key and company_key(j.get("company", "")) == key]
    if len(hits) != 1:
        raise ValueError(f"Откликов в «{company}»: {len(hits)}. Нужен doc_id" +
                         (": " + "; ".join(f"{j['doc_id']} ({j.get('title', '')})" for j in hits) if hits else ""))
    return hits[0]


def set_stage(doc_id: str, changes: dict[str, Any], by: str = "auto") -> dict[str, Any]:
    jobs = load_json(JOBS_PATH)
    job = next((j for j in jobs if j.get("doc_id") == doc_id), None)
    if job is None:
        raise ValueError(f"Unknown doc_id: {doc_id}")
    update_application(job, changes, datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"), by)
    save_json(JOBS_PATH, jobs)
    return job


def new_manual_job(raw: dict[str, Any], existing: list[dict[str, Any]], at: str) -> dict[str, Any]:
    """A job the user adds on the site, already in progress (e.g. a recruiter wrote first). Not saved here."""
    text = {}
    for key, label, limit in (("title", "Должность", 200), ("company", "Компания", 120), ("country", "Страна", 80), ("url", "Ссылка", 600)):
        value = raw.get(key) or ""
        if not isinstance(value, str) or len(value) > limit or any(ord(ch) < 32 for ch in value):
            raise ValueError(f"{label}: нужен текст до {limit} знаков")
        text[key] = value.strip()
    if not text["title"] or not text["company"]:
        raise ValueError("Нужны должность и компания")
    if text["url"] and not re.match(r"https?://", text["url"], re.I):
        raise ValueError("Ссылка должна начинаться с https://")
    role = raw.get("role")
    if role not in ALLOWED_ROLES:
        raise ValueError("Выбери роль")
    for j in existing:
        same_url = text["url"] and j.get("url") and normalize_url(j["url"]) == normalize_url(text["url"])
        if same_url or normalize_pair(j.get("company", ""), j.get("title", "")) == normalize_pair(text["company"], text["title"]):
            raise ValueError(f"Уже есть в базе: {j.get('title', '')}, {j.get('company', '')}. Найди её через поиск")
    ids = {j.get("doc_id") for j in existing}
    base = doc_id = slugify(f"{text['company']}-{text['title']}")
    n = 2
    while doc_id in ids:
        doc_id, n = f"{base}-{n}", n + 1
    job: dict[str, Any] = {"doc_id": doc_id, "title": text["title"], "company": text["company"], "country": text["country"] or "не указано",
                           "location": "", "format": "", "role": role, "url": text["url"],
                           "source": MANUAL_SOURCE, "found": today_utc().isoformat(), "status": "new", "note": ""}
    apply_status(job, "applied", at)
    channel = raw.get("channel", "applied")
    update_application(job, {"channel": channel}, at)
    if raw.get("interview_at"):
        update_application(job, {"interview_at": raw["interview_at"]}, at)
    elif channel == "recruiter":  # they wrote first, so there is already an answer
        update_application(job, {"stage": "replied"}, at)
    return job


def set_status(doc_id: str, new_status: str) -> dict[str, Any]:
    """Change one job's status in data/jobs.json (for the agent, without the site)."""
    jobs = load_json(JOBS_PATH)
    for job in jobs:
        if job.get("doc_id") == doc_id:
            changed_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            apply_status(job, new_status, changed_at)
            save_json(JOBS_PATH, jobs)
            return job
    raise ValueError(f"Unknown doc_id: {doc_id}")


def slugify(text: str) -> str:
    """Create a lowercase a-z0-9- slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:64] or "job"


def validate_and_add_jobs(candidates: list[dict[str, Any]], open_state: Any = None) -> dict[str, Any]:
    """Deduplicate, validate, and append new jobs to data/jobs.json.

    `open_state(url)` (the CLI passes describe_jobs.open_state) says whether the posting still takes
    applications: "closed" is not saved (listed in `skipped_closed`), "unverified" is saved with a note."""
    unique = dedupe_candidates(candidates)
    existing = load_json(JOBS_PATH)
    existing_ids = {j.get("doc_id") for j in existing}
    vectors = semantic.Vectors()
    # one batch for every title that can be compared (the model being down only means no marks)
    try:  # raw, not yet validated candidates: bad data here must not stop the save
        vectors.warm([
            t
            for item in unique
            if item.get("title") and item.get("company")
            for t in [item["title"]] + [j["title"] for j in existing + unique if j.get("title") and semantic._same_company(item["company"], j.get("company", ""))]
        ])
    except Exception:
        pass
    found_date = today_utc().isoformat()

    added: list[dict[str, Any]] = []
    warnings: list[str] = []
    possible_duplicates: list[dict[str, Any]] = []
    skipped_closed: list[dict[str, str]] = []
    for item in unique:
        for req in ("title", "company", "country", "role", "url", "source", "note"):
            if req not in item or item[req] in ("", None):
                raise ValueError(f"Missing required field '{req}' in job: {item}")

        if item["role"] not in ALLOWED_ROLES:
            raise ValueError(f"Invalid role '{item['role']}'; expected one of {ALLOWED_ROLES}")
        if item.get("format") and item["format"] not in ALLOWED_FORMATS:
            raise ValueError(f"Invalid format '{item['format']}'")

        if item.get("doc_id") and not re.fullmatch(r"[a-z0-9-]{1,80}", str(item["doc_id"])):
            raise ValueError(f"Invalid doc_id '{item['doc_id']}': use a-z0-9- only")
        if open_state:
            try:  # a failing check never blocks the save
                state = open_state(item["url"])
            except Exception:  # noqa: BLE001
                state = "unverified"
            if state == "closed":
                skipped_closed.append({"title": item["title"], "company": item["company"], "url": item["url"]})
                continue
            if state == "unverified":  # in front: the resume tag stays at the end of the note
                item = {**item, "note": f"Не проверена, открыта ли вакансия. {item['note']}"}
        doc_id = item.get("doc_id") or slugify(f"{item['company']}-{item['title']}-{item['country']}")
        base_id = doc_id
        counter = 2
        while doc_id in existing_ids:
            doc_id = f"{base_id}-{counter}"
            counter += 1
        existing_ids.add(doc_id)

        record = {
            "doc_id": doc_id,
            "title": item["title"],
            "company": item["company"],
            "country": item["country"],
            "location": item.get("location", ""),
            "format": item.get("format", "офис"),
            "role": item["role"],
            **({"industry": item["industry"]} if item.get("industry") else {}),
            "url": item["url"],
            "source": item["source"],
            **({"posted": item["posted"]} if item.get("posted") else {}),
            "found": item.get("found", found_date),
            "status": "new",
            "note": item["note"],
        }
        if item.get("assessment") is not None:
            try:
                record["assessment"] = validate_assessment(item["assessment"])
            except ValueError as exc:  # a bad assessment must not lose the whole run
                warnings.append(f"Assessment dropped for {doc_id}: {exc}")
        else:
            warnings.append(f"No assessment: {doc_id}")
        try:  # a failure here must never lose the job
            hit = semantic.find_similar(record["title"], record["company"], existing, vectors=vectors)
        except Exception:
            hit = None
        if hit:
            older = hit["job"]
            record["possible_duplicate_of"] = older["doc_id"]
            record["possible_duplicate_score"] = round(hit["score"], 2)
            record["note"] = f"Возможный дубль: {older['title']}. {record['note']}"
            possible_duplicates.append({"doc_id": doc_id, "of": older["doc_id"], "score": record["possible_duplicate_score"]})
        existing.append(record)
        added.append(record)

    save_json(JOBS_PATH, existing)
    result: dict[str, Any] = {"added_count": len(added), "added": [r["doc_id"] for r in added], "skipped_duplicates": len(candidates) - len(added) - len(skipped_closed)}
    if skipped_closed:
        result["skipped_closed"] = skipped_closed
    if warnings:
        result["warnings"] = warnings
    result["possible_duplicates"] = possible_duplicates
    result["duplicates_checked"] = not vectors.failed  # False: the local model did not answer, nothing was compared
    return result


def possible_duplicates() -> list[dict[str, Any]]:
    """Read-only: pairs of jobs of one company with near-identical titles inside data/jobs.json."""
    jobs = [j for j in load_json(JOBS_PATH) if j.get("title") and j.get("company") and j["company"] != UNKNOWN_COMPANY]
    groups: dict[str, list[dict[str, Any]]] = {}
    for job in jobs:
        groups.setdefault(company_key(job["company"]), []).append(job)
    groups = {k: g for k, g in groups.items() if k and len(g) > 1}
    vectors = semantic.Vectors()
    vectors.warm([j["title"] for g in groups.values() for j in g])
    if vectors.failed:
        print("warning: embedding model unavailable, no pairs checked", file=sys.stderr)
    limit = semantic.threshold()
    pairs: list[dict[str, Any]] = []
    for group in groups.values():
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                va, vb = vectors.cache.get(a["title"]), vectors.cache.get(b["title"])
                if va is None or vb is None:
                    continue
                score = semantic.cosine(va, vb)
                if score >= limit:
                    pairs.append({"company": a["company"], "doc_ids": [a["doc_id"], b["doc_id"]], "titles": [a["title"], b["title"]], "score": round(score, 3)})
    return sorted(pairs, key=lambda p: -p["score"])


_NAME_TAILS = {"io", "com", "ai", "ltd", "limited", "llc", "inc", "gmbh", "ab", "plc"}


def company_key(name: str) -> str:
    """Name for duplicate checks: «Example.io», «Example Ltd» and «Example» are one company."""
    words = normalize_pair(re.sub(r"\(.*?\)", " ", name), "")[0].split()
    while len(words) > 1 and words[-1] in _NAME_TAILS:
        words.pop()
    return " ".join(words)


def add_companies(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Append new employers to data/companies.json (regular pool, ATS not checked yet)."""
    if not isinstance(items, list):
        raise ValueError("Expected a JSON list of companies")
    companies = load_json(COMPANIES_PATH)
    names = {company_key(str(c.get("name", ""))) for c in companies}
    ids = {c.get("doc_id") for c in companies}
    added: list[str] = []
    skipped: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            skipped.append({"name": str(item), "reason": "not an object"})
            continue
        name = str(item.get("name") or "").strip()
        country = str(item.get("country") or "").strip()
        reason = ""
        if not name or not country:
            reason = "name and country are required"
        elif company_key(name) in names:
            reason = "already listed"
        if reason:
            skipped.append({"name": name, "reason": reason})
            continue
        base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64] or "company"
        doc_id, counter = base, 2
        while doc_id in ids:
            doc_id, counter = f"{base}-{counter}", counter + 1
        record: dict[str, Any] = {"doc_id": doc_id, "name": name}
        for key in ("careers_url", "industry"):
            if item.get(key):
                record[key] = str(item[key]).strip()
        record.update(country=country, must_check=False, added=today_utc().isoformat())
        if item.get("source_job"):
            record["source_job"] = str(item["source_job"])
        companies.append(record)
        names.add(company_key(name))
        ids.add(doc_id)
        added.append(name)
    if added:
        save_json(COMPANIES_PATH, companies)
    return {"added": added, "skipped": skipped}


# --- mandatory companies edited on the site («Поиск» → «Компании») ---------------------------------

MAX_MANDATORY = 40
MAX_SEARCH_PLACES = 6
MAX_AGE_DAYS_RANGE = (1, 30)


def site_companies(companies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows the site shows (mandatory now or switched off there), with only the fields it needs."""
    out: list[dict[str, Any]] = []
    for c in companies:
        if not (c.get("must_check") or c.get("mandatory_listed")):
            continue
        row = {"doc_id": c.get("doc_id", ""), "name": c.get("name", ""), "must_check": bool(c.get("must_check")),
               "careers_url": c.get("careers_url") or "",
               "search_places": c["search_places"] if isinstance(c.get("search_places"), list) else [],
               "check_scope": c.get("check_scope") or ""}
        if "max_age_days" in c:
            row["max_age_days"] = c["max_age_days"]
        out.append(row)
    return out


def _site_text(value: Any, what: str, limit: int, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what}: нужен текст")
    text = value.replace("\r\n", "\n").strip()
    if len(text) > limit:
        raise ValueError(f"{what}: не длиннее {limit} знаков")
    if any(ord(ch) < 32 and not (multiline and ch == "\n") for ch in text):
        raise ValueError(f"{what}: в тексте есть недопустимый символ")
    return text


def _site_fields(item: dict[str, Any], who: str) -> dict[str, Any]:
    """Clean values of the editable fields present in `item`."""
    out: dict[str, Any] = {}
    if "must_check" in item:
        if not isinstance(item["must_check"], bool):
            raise ValueError(f"{who}: переключатель должен быть «вкл» или «выкл»")
        out["must_check"] = item["must_check"]
    if "careers_url" in item:
        url = _site_text(item["careers_url"], f"{who}, страница вакансий", 500)
        try:
            parsed = urlparse(url)
            good = not url or (parsed.scheme in ("http", "https") and bool(parsed.netloc) and not re.search(r"\s", url))
        except ValueError:
            good = False
        if not good:
            raise ValueError(f"{who}: страница вакансий должна начинаться с http:// или https:// (или оставьте поле пустым)")
        out["careers_url"] = url
    if "search_places" in item:
        raw = item["search_places"]
        if not isinstance(raw, list):
            raise ValueError(f"{who}: места поиска должны быть списком")
        places = [_site_text(x, f"{who}, место поиска", 80) for x in raw]
        places = list(dict.fromkeys(x for x in places if x))
        if len(places) > MAX_SEARCH_PLACES:
            raise ValueError(f"{who}: не больше {MAX_SEARCH_PLACES} мест поиска")
        out["search_places"] = places
    if "check_scope" in item:
        out["check_scope"] = _site_text(item["check_scope"], f"{who}, пометка для агента", 600, multiline=True)
    return out


def merge_site_companies(current: list[dict[str, Any]], items: Any, today: str) -> list[dict[str, Any]]:
    """data/companies.json with the edits from the site merged in; raises ValueError (Russian message).

    Rows are matched by doc_id and only the editable fields change; an item without doc_id is a new
    mandatory company. No row and no other field is ever removed."""
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ValueError("Ожидался список компаний")
    companies = [dict(c) for c in current]
    by_id = {c.get("doc_id"): c for c in companies if c.get("doc_id")}
    names = {company_key(str(c.get("name", ""))) for c in companies}
    seen: set[str] = set()
    for item in items:
        doc_id = item.get("doc_id")
        if doc_id:
            row = by_id.get(doc_id) if isinstance(doc_id, str) else None
            if row is None or doc_id in seen:
                raise ValueError("Компания не найдена или указана дважды: обновите страницу")
            seen.add(doc_id)
            who = str(row.get("name") or doc_id)
            fields = _site_fields(item, who)
            if "max_age_days" in item and "max_age_days" in row:  # only a company that already has the setting
                age, (low, high) = item["max_age_days"], MAX_AGE_DAYS_RANGE
                if isinstance(age, bool) or not isinstance(age, int) or not low <= age <= high:
                    raise ValueError(f"{who}: «не старше, дней» это целое число от {low} до {high}")
                fields["max_age_days"] = age
            listed = bool(row.get("must_check"))
            for key, value in fields.items():
                if key in row or value not in ("", []):  # do not add empty fields to a row
                    row[key] = value
            if listed or row.get("must_check"):
                row["mandatory_listed"] = True  # a switched-off company stays visible on the site
            continue
        name = _site_text(item.get("name", ""), "Название компании", 80)
        key = company_key(name)
        if not key:
            raise ValueError("Укажите название новой компании")
        if '"' in name:
            raise ValueError(f"{name}: уберите кавычки из названия")
        if key in names:
            raise ValueError(f"Компания «{name}» уже есть в списке")
        names.add(key)
        fields = {k: v for k, v in _site_fields(item, name).items() if v not in ("", [])}
        base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64] or "company"
        new_id, counter = base, 2
        while new_id in by_id:
            new_id, counter = f"{base}-{counter}", counter + 1
        record = {"doc_id": new_id, "name": name, **fields, "must_check": True, "mandatory_listed": True, "added": today}
        companies.append(record)
        by_id[new_id] = record
        seen.add(new_id)
    total = sum(1 for c in companies if c.get("must_check"))
    if total > MAX_MANDATORY and total > sum(1 for c in current if c.get("must_check")):
        raise ValueError(f"Обязательных компаний не может быть больше {MAX_MANDATORY}: выключите лишние")
    return companies


def search_notes() -> str:
    """What was changed on the site («Поиск») that the daily run must respect."""
    import search_config

    cfg = search_config.load()
    runs = load_json(RUNS_PATH)
    last = max((r for r in runs if r.get("date")), key=lambda r: r["date"], default=None)
    current = search_config.rules_hash()
    previous = (last or {}).get("rules_hash")
    lines = [f"rules_hash: {current}"]
    if previous is None:
        lines.append("rules_changed: unknown (the last run did not record a hash)")
    else:
        lines.append(f"rules_changed: {'yes' if previous != current else 'no'}")
    lines.append(f"linkedin_searches_enabled: {sum(1 for s in cfg['searches'] if s['enabled'])} of {len(cfg['searches'])}")
    disabled = [f"{d} ({search_config.KNOWN_SOURCES[d][0]})" for d in cfg["disabled"]]
    lines.append("sources_switched_off: " + (", ".join(disabled) if disabled else "none"))
    budget = cfg["limits"]["web_searches"]
    lines.append(f"web_searches_budget: {budget}" + ("" if budget else " (skip web search and say so in the notification)"))
    lines.append("web_search_places: " + ("; ".join(cfg["web_places"]) or "none"))
    lines.append("visit_sites: " + ("; ".join(cfg["visit_sites"]) or "none"))
    lines.append("wishes:")
    lines.append(cfg["wishes"] or "(none)")
    return "\n".join(lines)


def record_run(run_data: dict[str, Any]) -> dict[str, Any]:
    """Insert or update a run entry in data/runs.json for a given date."""
    import search_config

    run_data["rules_hash"] = search_config.rules_hash()
    runs = load_json(RUNS_PATH)
    run_date = run_data.get("date") or today_utc().isoformat()
    run_data["date"] = run_date
    run_data["doc_id"] = run_date

    for idx, existing in enumerate(runs):
        if existing.get("date") == run_date:
            merged = {**existing, **run_data}
            if "new_count" in existing and "new_count" in run_data:
                merged["new_count"] = int(existing["new_count"]) + int(run_data["new_count"])
            runs[idx] = merged
            save_json(RUNS_PATH, runs)
            return merged

    runs.append(run_data)
    save_json(RUNS_PATH, runs)
    return run_data


def read_input_json(file_arg: str | None) -> Any:
    """Read JSON from a file path or stdin."""
    if file_arg and file_arg != "-":
        return json.loads(Path(file_arg).read_text(encoding="utf-8"))
    return json.loads(sys.stdin.read())


def main() -> None:
    parser = argparse.ArgumentParser(description="Job-Search tracker CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("window", help="Compute search window")

    p_dedupe = sub.add_parser("dedupe", help="Filter out already-known jobs")
    p_dedupe.add_argument("--input", "-i", default="-", help="JSON file or '-' for stdin")

    p_add = sub.add_parser("add-jobs", help="Validate and append new jobs")
    p_add.add_argument("--input", "-i", default="-", help="JSON file or '-' for stdin")

    p_comp = sub.add_parser(
        "add-companies", help="Append new employers: [{name, country, careers_url, industry, source_job}]"
    )
    p_comp.add_argument("--input", "-i", default="-", help="JSON file or '-' for stdin")

    p_assess = sub.add_parser("assess", help="Merge assessments into existing jobs: [{doc_id, assessment}]")
    p_assess.add_argument("--input", "-i", default="-", help="JSON file or '-' for stdin")

    p_rej = sub.add_parser("rejections", help="Compact summary of rejected jobs and reasons")
    p_rej.add_argument("--limit", type=int, default=15)

    sub.add_parser("possible-duplicates", help="Read-only: likely duplicate pairs (same company, similar titles) in data/jobs.json")

    p_closed = sub.add_parser("closed", help="Record closed-check results: [{doc_id, state}]")
    p_closed.add_argument("--input", "-i", default="-", help="JSON file or '-' for stdin")

    sub.add_parser("search-notes", help="Wishes and switched-off sources set on the site, and whether the rules changed")

    p_status = sub.add_parser("set-status", help="Set one job's status (same rules as the site): doc_id status")
    p_status.add_argument("doc_id")
    p_status.add_argument("status", choices=ALLOWED_STATUSES)

    p_stage = sub.add_parser("set-stage", help="After applying: sent / replied / interview / offer / declined; never moves back")
    p_stage.add_argument("doc_id", nargs="?")
    p_stage.add_argument("--company", help="instead of doc_id, when there is one application to this employer")
    p_stage.add_argument("--stage", choices=STAGES)
    p_stage.add_argument("--interview-at", help="YYYY-MM-DDTHH:MM, your local time")
    sub.add_parser("applications", help="Applied jobs: doc_id, company, title, stage, interview_at")

    p_run = sub.add_parser("record-run", help="Record or update daily run metadata")
    p_run.add_argument("--input", "-i", default="-", help="JSON file or '-' for stdin")

    args = parser.parse_args()

    if args.cmd == "window":
        print(json.dumps(compute_window(), ensure_ascii=False, indent=2))
    elif args.cmd == "dedupe":
        items = read_input_json(args.input)
        print(json.dumps(dedupe_candidates(items), ensure_ascii=False, indent=2))
    elif args.cmd == "add-jobs":
        import daily_report
        import deadline
        import describe_jobs

        items = read_input_json(args.input)
        deadline.start(40)  # all page checks together: the save must not run past the agent's command limit
        result = validate_and_add_jobs(items, describe_jobs.open_state)
        daily_report.add_skipped_closed(result.get("skipped_closed") or [])
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.cmd == "add-companies":
        print(json.dumps(add_companies(read_input_json(args.input)), ensure_ascii=False, indent=2))
    elif args.cmd == "assess":
        print(json.dumps(assess_jobs(read_input_json(args.input)), ensure_ascii=False, indent=2))
    elif args.cmd == "rejections":
        print(rejections_summary(args.limit))
    elif args.cmd == "search-notes":
        print(search_notes())
    elif args.cmd == "possible-duplicates":
        print(json.dumps(possible_duplicates(), ensure_ascii=False, indent=2))
    elif args.cmd == "closed":
        print(json.dumps(set_closed(read_input_json(args.input)), ensure_ascii=False, indent=2))
    elif args.cmd == "set-status":
        try:
            job = set_status(args.doc_id, args.status)
        except ValueError as exc:
            sys.exit(str(exc))
        print(json.dumps({"doc_id": job["doc_id"], "status": job["status"], "status_changed": job["status_changed"]}, ensure_ascii=False))
    elif args.cmd == "set-stage":
        changes = {k: v for k, v in (("stage", args.stage), ("interview_at", args.interview_at)) if v}
        try:
            if bool(args.doc_id) == bool(args.company):
                raise ValueError("Нужен doc_id или --company")
            job = set_stage(args.doc_id or find_application(args.company)["doc_id"], changes)
        except ValueError as exc:
            sys.exit(str(exc))
        print(json.dumps({k: job.get(k) for k in ("doc_id", "company", "title", "stage", "interview_at")}, ensure_ascii=False))
    elif args.cmd == "applications":
        print(json.dumps([{"doc_id": j.get("doc_id"), "company": j.get("company"), "title": j.get("title"), "stage": j.get("stage") or "sent",
                           "interview_at": j.get("interview_at")} for j in load_json(JOBS_PATH) if j.get("status") == "applied"],
                         ensure_ascii=False, indent=1))
    elif args.cmd == "record-run":
        item = read_input_json(args.input)
        print(json.dumps(record_run(item), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
