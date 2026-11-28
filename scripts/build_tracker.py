#!/usr/bin/env python3
"""Generate modern Markdown (TRACKER.md) and interactive HTML (docs/index.html) trackers
from data/jobs.json, data/companies.json, and data/runs.json.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from run_format import normalize_run

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
JOBS_PATH = DATA_DIR / "jobs.json"
COMPANIES_PATH = DATA_DIR / "companies.json"
RUNS_PATH = DATA_DIR / "runs.json"

TRACKER_MD_PATH = REPO_ROOT / "TRACKER.md"
HTML_PATH = REPO_ROOT / "docs" / "index.html"

TIER_LABELS = {
    1: "Tier 1 · Германия",
    2: "Tier 2 · Нидерланды / Испания / Португалия",
    3: "Tier 3 · ЕС и удалёнка",
    4: "Tier 4 · Великобритания и Швейцария",
}

ROLE_LABELS = {
    "cpo": "CPO",
    "head_product": "Head of Product",
    "product_director": "Product Director",
    "group_pm": "Group PM",
    "senior_pm": "Senior PM",
}

ROLE_ORDER = {"cpo": 0, "head_product": 1, "product_director": 2, "group_pm": 3, "senior_pm": 4}

STATUS_LABELS = {
    "new": "🆕 new",
    "later": "⏳ На потом",
    "applied": "📨 Отклик",
    "rejected": "❌ Не подходит",
}


def load_list(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def sort_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        jobs,
        key=lambda j: (
            0 if "★ обязательная компания" in j.get("note", "") else 1,
            int(j.get("tier", 9)),
            ROLE_ORDER.get(j.get("role", ""), 9),
            j.get("posted") or "",
        ),
    )


def cell(value: Any) -> str:
    """One-line text for TRACKER.md: line breaks and repeated spaces collapsed, `|` escaped."""
    text = "" if value is None else str(value)
    return " ".join(text.split()).replace("|", "\\|")


def failed_note(run: dict[str, Any]) -> str:
    failed = run.get("sources_failed") or []
    if isinstance(failed, str):
        failed = [failed]
    return f"Не открылись: {', '.join(map(str, failed))}." if failed else ""


def run_summary(run: dict[str, Any]) -> str:
    return " ".join(p for p in (run.get("summary"), failed_note(run)) if p)


def build_markdown(jobs: list[dict[str, Any]], runs: list[dict[str, Any]]) -> str:
    sorted_jobs = sort_jobs(jobs)
    by_tier = {t: sum(1 for j in jobs if int(j.get("tier", 0)) == t) for t in (1, 2, 3, 4)}
    mandatory_cnt = sum(1 for j in jobs if "★ обязательная компания" in j.get("note", ""))
    runs = [normalize_run(r) for r in runs]
    last_run = runs[-1] if runs else {}

    lines = [
        "# Вакансии",
        "",
        "Ежедневный поиск вакансий",
        "",
        f"> **Всего в трекере:** `{len(jobs)}` · **Обязательные (★):** `{mandatory_cnt}` · "
        f"**Германия:** `{by_tier[1]}` · **NL/ES/PT:** `{by_tier[2]}` · **ЕС/Remote:** `{by_tier[3]}` · **UK/CH:** `{by_tier[4]}`",
        "",
    ]
    if last_run:
        last_text = f"Новых: {cell(last_run['new_count'])}. {cell(run_summary(last_run))}"
        lines.append(f"**Последний запуск ({cell(last_run.get('date'))}):** {last_text}".rstrip())
        lines.append("")

    for tier in (1, 2, 3, 4):
        tier_jobs = [j for j in sorted_jobs if int(j.get("tier", 0)) == tier]
        if not tier_jobs:
            continue
        lines.append(f"## {TIER_LABELS[tier]} ({len(tier_jobs)})")
        lines.append("")
        lines.append("| Статус | Балл | Роль | Должность и компания | Локация / Формат | Заметка | Дата |")
        lines.append("| --- | ---: | --- | --- | --- | --- | --- |")
        for j in tier_jobs:
            star = "★ " if "★ обязательная компания" in j.get("note", "") else ""
            role = cell(ROLE_LABELS.get(j.get("role", ""), j.get("role", "")))
            title = cell(j.get("title"))
            comp = cell(j.get("company"))
            url = "".join(str(j.get("url") or "").split())
            loc = cell(f"{j.get('location') or ''} ({j.get('format') or ''})")
            note = cell(j.get("note"))
            posted = cell(j.get("posted") or j.get("found"))
            status_raw = j.get("status", "new")
            status = cell(STATUS_LABELS.get(status_raw, status_raw))
            if j.get("closed"):
                status += " 🔒 закрыта"
            assessment = j.get("assessment") or {}
            score = cell(assessment.get("score", "")) if isinstance(assessment.get("score"), int) else ""
            lines.append(f"| {status} | {score} | {role} | {star}[**{title}**]({url}) — {comp} | {loc} | {note} | {posted} |")
        lines.append("")

    lines.append("## История запусков")
    lines.append("")
    if runs:
        lines.append("| Дата | Новых | LinkedIn | Сводка |")
        lines.append("| --- | ---: | --- | --- |")
        for r in reversed(runs):
            lines.append(
                f"| {cell(r.get('date'))} | {cell(r['new_count'])} | {cell(r['linkedin'])} | {cell(run_summary(r))} |"
            )
    else:
        lines.append("_Запусков пока не было._")
    lines.append("")
    return "\n".join(lines)


def build_html(jobs: list[dict[str, Any]], runs: list[dict[str, Any]], companies: list[dict[str, Any]]) -> str:
    # Cover letters stay on the server: the published page does not need them.
    sorted_jobs = [{k: v for k, v in j.items() if k != "cover_letter"} for j in sort_jobs(jobs)]
    runs = [{**r, "summary": run_summary(r)} for r in map(normalize_run, runs)]
    payload = json.dumps(
        {"jobs": sorted_jobs, "runs": list(reversed(runs)), "companies": companies},
        ensure_ascii=False,
    ).replace("</", "<\\/")

    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Вакансии — Трекер</title>
  <style>
    :root {{
      --bg: #0b0f17; --card: #121826; --card2: #172033; --border: #243047;
      --text: #e6edf7; --muted: #93a4bf; --accent: #60a5fa; --good: #34d399;
      --warn: #fbbf24; --star: #f59e0b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.5;
    }}
    .wrap {{ max-width: 1180px; margin: 0 auto; padding: 28px 20px 60px; }}
    header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end; gap: 16px; margin-bottom: 22px; }}
    h1 {{ margin: 0; font-size: 28px; letter-spacing: -0.02em; }}
    .subtitle {{ color: var(--muted); font-size: 14px; margin-top: 6px; }}
    .tabs {{ display: flex; gap: 8px; }}
    .tab {{
      background: var(--card); border: 1px solid var(--border); color: var(--muted);
      padding: 8px 14px; border-radius: 10px; cursor: pointer; font-size: 13px; font-weight: 600;
    }}
    .tab.active {{ background: var(--accent); color: #08101c; border-color: var(--accent); }}
    .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 12px; margin-bottom: 20px; }}
    .stat {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }}
    .stat .val {{ font-size: 24px; font-weight: 700; }}
    .stat .lbl {{ font-size: 12px; color: var(--muted); margin-top: 2px; }}
    .filters {{
      display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 18px;
      background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 12px;
    }}
    input, select {{
      background: var(--card2); color: var(--text); border: 1px solid var(--border);
      border-radius: 8px; padding: 8px 12px; font-size: 13px;
    }}
    input {{ flex: 1; min-width: 220px; }}
    .grid {{ display: grid; grid-template-columns: 1fr; gap: 12px; }}
    .job {{
      background: var(--card); border: 1px solid var(--border); border-radius: 14px;
      padding: 16px 18px; display: flex; flex-direction: column; gap: 10px;
    }}
    .job.mandatory {{ border-color: rgba(245, 158, 11, 0.55); }}
    .job-top {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }}
    .job-title {{ font-size: 17px; font-weight: 700; color: var(--text); text-decoration: none; }}
    .job-title:hover {{ color: var(--accent); text-decoration: underline; }}
    .company {{ font-size: 14px; color: var(--muted); margin-top: 2px; }}
    .badges {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
    .badge {{
      font-size: 11px; font-weight: 600; padding: 3px 9px; border-radius: 999px;
      background: var(--card2); border: 1px solid var(--border); color: var(--muted);
    }}
    .badge.tier {{ color: var(--accent); border-color: rgba(96,165,250,0.35); }}
    .badge.star {{ color: var(--star); border-color: rgba(245,158,11,0.45); }}
    .note {{ font-size: 13.5px; color: #cbd5e1; }}
    .job-foot {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; font-size: 12px; color: var(--muted); }}
    .status-select {{ padding: 4px 8px; font-size: 12px; }}
    .runs {{ display: none; flex-direction: column; gap: 12px; }}
    .run-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }}
    .hidden {{ display: none !important; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>Вакансии</h1>
        <div class="subtitle">Ежедневный поиск вакансий</div>
      </div>
      <div class="tabs">
        <button class="tab active" id="tabJobs" onclick="switchTab('jobs')">Вакансии</button>
        <button class="tab" id="tabRuns" onclick="switchTab('runs')">История запусков</button>
      </div>
    </header>

    <div class="stats" id="stats"></div>

    <div id="jobsPane">
      <div class="filters">
        <input id="q" type="search" placeholder="Поиск по должности, компании, стране, заметке..." oninput="renderJobs()" />
        <select id="fTier" onchange="renderJobs()">
          <option value="">Все Tier</option>
          <option value="1">Tier 1 · Германия</option>
          <option value="2">Tier 2 · NL / ES / PT</option>
          <option value="3">Tier 3 · ЕС / Remote</option>
          <option value="4">Tier 4 · UK / CH</option>
        </select>
        <select id="fRole" onchange="renderJobs()">
          <option value="">Все роли</option>
          <option value="cpo">CPO</option>
          <option value="head_product">Head of Product</option>
          <option value="product_director">Product Director</option>
          <option value="group_pm">Group PM</option>
          <option value="senior_pm">Senior PM</option>
        </select>
        <select id="fStatus" onchange="renderJobs()">
          <option value="">Все статусы</option>
          <option value="new">new</option>
          <option value="saved">saved</option>
          <option value="applied">applied</option>
          <option value="skipped">skipped</option>
        </select>
      </div>
      <div class="grid" id="jobsGrid"></div>
    </div>

    <div class="runs" id="runsPane"></div>
  </div>

  <script>
    const DATA = {payload};
    const STORAGE_KEY = "job_statuses_v1";
    const localStatuses = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{{}}");

    function getStatus(job) {{
      return localStatuses[job.doc_id] || job.status || "new";
    }}
    function setStatus(docId, val) {{
      localStatuses[docId] = val;
      localStorage.setItem(STORAGE_KEY, JSON.stringify(localStatuses));
      renderStats();
    }}
    function switchTab(tab) {{
      document.getElementById("jobsPane").classList.toggle("hidden", tab !== "jobs");
      document.getElementById("runsPane").style.display = tab === "runs" ? "flex" : "none";
      document.getElementById("tabJobs").classList.toggle("active", tab === "jobs");
      document.getElementById("tabRuns").classList.toggle("active", tab === "runs");
    }}
    function esc(s) {{
      return String(s || "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
    }}
    function renderStats() {{
      const jobs = DATA.jobs;
      const counts = {{
        total: jobs.length,
        t1: jobs.filter(j => j.tier === 1).length,
        t2: jobs.filter(j => j.tier === 2).length,
        t3: jobs.filter(j => j.tier === 3).length,
        t4: jobs.filter(j => j.tier === 4).length,
        applied: jobs.filter(j => getStatus(j) === "applied").length,
      }};
      document.getElementById("stats").innerHTML = `
        <div class="stat"><div class="val">${{counts.total}}</div><div class="lbl">Всего вакансий</div></div>
        <div class="stat"><div class="val">${{counts.t1}}</div><div class="lbl">Tier 1 · Германия</div></div>
        <div class="stat"><div class="val">${{counts.t2}}</div><div class="lbl">Tier 2 · NL/ES/PT</div></div>
        <div class="stat"><div class="val">${{counts.t3}}</div><div class="lbl">Tier 3 · ЕС/Remote</div></div>
        <div class="stat"><div class="val">${{counts.t4}}</div><div class="lbl">Tier 4 · UK/CH</div></div>
        <div class="stat"><div class="val">${{counts.applied}}</div><div class="lbl">Откликнулся (локально)</div></div>
      `;
    }}
    function renderJobs() {{
      const q = document.getElementById("q").value.trim().toLowerCase();
      const ft = document.getElementById("fTier").value;
      const fr = document.getElementById("fRole").value;
      const fs = document.getElementById("fStatus").value;
      const roleMap = {{ cpo: "CPO", head_product: "Head of Product", product_director: "Product Director", group_pm: "Group PM", senior_pm: "Senior PM" }};
      const items = DATA.jobs.filter(j => {{
        if (ft && String(j.tier) !== ft) return false;
        if (fr && j.role !== fr) return false;
        if (fs && getStatus(j) !== fs) return false;
        if (q) {{
          const hay = `${{j.title}} ${{j.company}} ${{j.country}} ${{j.location}} ${{j.note}} ${{j.industry || ""}}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }}
        return true;
      }});
      document.getElementById("jobsGrid").innerHTML = items.map(j => {{
        const isStar = (j.note || "").includes("★ обязательная компания");
        const st = getStatus(j);
        return `
          <div class="job ${{isStar ? "mandatory" : ""}}">
            <div class="job-top">
              <div>
                <a class="job-title" href="${{esc(j.url)}}" target="_blank" rel="noopener">${{esc(j.title)}}</a>
                <div class="company">${{esc(j.company)}} · ${{esc(j.location || j.country)}} · ${{esc(j.format)}}</div>
              </div>
              <div class="badges">
                ${{isStar ? '<span class="badge star">★ обязательная</span>' : ""}}
                <span class="badge tier">Tier ${{j.tier}}</span>
                <span class="badge">${{esc(roleMap[j.role] || j.role)}}</span>
                ${{j.assessment && typeof j.assessment.score === "number" ? `<span class="badge">Балл ${{j.assessment.score}}</span>` : ""}}
                ${{j.closed ? '<span class="badge">🔒 закрыта</span>' : ""}}
              </div>
            </div>
            <div class="note">${{esc(j.note)}}</div>
            <div class="job-foot">
              <span>Источник: ${{esc(j.source)}} · Опубликовано: ${{esc(j.posted || "н/д")}} · Найдено: ${{esc(j.found)}}</span>
              <select class="status-select" onchange="setStatus('${{esc(j.doc_id)}}', this.value)">
                ${{["new","saved","applied","skipped"].map(o => `<option value="${{o}}" ${{st===o?"selected":""}}>${{o}}</option>`).join("")}}
              </select>
            </div>
          </div>
        `;
      }}).join("") || '<div class="run-card">Ничего не найдено по текущим фильтрам.</div>';
    }}
    function renderRuns() {{
      document.getElementById("runsPane").innerHTML = DATA.runs.map(r => `
        <div class="run-card">
          <strong>${{esc(r.date)}}</strong> · Новых: <strong>${{esc(r.new_count)}}</strong> · LinkedIn: ${{esc(r.linkedin)}}
          <div class="note" style="margin-top:8px">${{esc(r.summary)}}</div>
          <div class="subtitle" style="margin-top:8px">Обязательные: ${{esc(r.must_checked)}}</div>
        </div>
      `).join("");
    }}
    renderStats();
    renderJobs();
    renderRuns();
  </script>
</body>
</html>
"""


def main() -> None:
    jobs = load_list(JOBS_PATH)
    runs = load_list(RUNS_PATH)
    companies = load_list(COMPANIES_PATH)

    TRACKER_MD_PATH.write_text(build_markdown(jobs, runs), encoding="utf-8")
    HTML_PATH.parent.mkdir(parents=True, exist_ok=True)
    HTML_PATH.write_text(build_html(jobs, runs, companies), encoding="utf-8")
    print(f"Generated {TRACKER_MD_PATH} and {HTML_PATH} ({len(jobs)} jobs, {len(runs)} runs)")


if __name__ == "__main__":
    main()
