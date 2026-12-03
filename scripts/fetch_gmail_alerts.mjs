#!/usr/bin/env node
/**
 * Fetch LinkedIn job alert emails from Gmail via the gog CLI (gogcli) and print the jobs compactly.
 * Usage: node scripts/fetch_gmail_alerts.mjs [--since YYYY/MM/DD] [--page N]   (default since: 30 days ago, UTC)
 * Output: { query, count (emails), jobs_total, page, pages, jobs: [{ url, title, company, location }],
 *           other: [subjects of emails without job links] }, one job per line, PAGE_SIZE jobs per page:
 * the agent's tool output is cut when too long, so a long list comes in pages.
 * Every email that had job links gets the Gmail label LABEL (created if missing); emails that already have it are
 * skipped, so re-runs are idempotent. Labelling failures never fail the run: they are reported as `label_error`.
 * Pass --no-label to only read.
 * Exits non-zero with a JSON error on stderr if gog fails (so cron failure alerts fire).
 */
import { execFileSync } from "node:child_process";

const args = process.argv.slice(2);
const LABEL = "Работа/Вакансии/обработано";
const noLabel = args.includes("--no-label");
const sinceIdx = args.indexOf("--since");
const pageIdx = args.indexOf("--page");
const page = pageIdx !== -1 ? Math.max(1, parseInt(args[pageIdx + 1], 10) || 1) : 1;
const daysAgo = (n) => new Date(Date.now() - n * 86_400_000).toISOString().slice(0, 10).replaceAll("-", "/");
const since = sinceIdx !== -1 && args[sinceIdx + 1] ? args[sinceIdx + 1] : daysAgo(30);

if (page > 1 && sinceIdx === -1) {
  console.error(JSON.stringify({ error: true, message: "--page needs the same --since as page 1" }));
  process.exit(1);
}

const query = `from:(jobalerts-noreply@linkedin.com OR jobs-noreply@linkedin.com OR jobs-listings@linkedin.com) after:${since}`;

let data;
try {
  const out = execFileSync(
    "gog",
    ["-a", "auto", "gmail", "messages", "search", query, "--all", "--max", "100",
      "--include-body", "--body-format", "text", "--full", "--json"],
    { encoding: "utf8", env: { ...process.env, GOG_NO_WRAP: "1" }, timeout: 120_000, maxBuffer: 64 << 20 },
  );
  data = JSON.parse(out);
} catch (e) {
  console.error(JSON.stringify({ error: true, message: `gog gmail search failed: ${String(e.stderr || e.message).slice(-500)}` }));
  process.exit(1);
}

const PAGE_SIZE = 80;
// Lines LinkedIn puts between the location and the "View job:" link.
const NOISE = /^(apply with|easy apply|this company is actively hiring|actively (hiring|recruiting)|promoted|be an early applicant|fast growing|\d+\+? (connections?|school alumn\w*|company alumn\w*|applicants?)\b|(CA|US|A)?[$€£]\s?\d)/i;
const cut = (s) => (s.length > 120 ? `${s.slice(0, 119)}…` : s);

// Text alerts: blocks split by dashes, each "title / company / location / extras / View job: <link>".
function parseBody(body) {
  const found = new Map();
  for (const block of body.split(/-{20,}/)) {
    const m = block.match(/View job:\s*\S*?linkedin\.com\/(?:comm\/)?jobs\/view\/(\d+)/);
    if (!m) continue;
    const lines = block.slice(0, m.index).split("\n").map((l) => l.trim()).filter((l) => l && !NOISE.test(l));
    const [title, company, location] = lines.slice(-3);
    if (location) found.set(m[1], { title: cut(title), company: cut(company), location: cut(location) });
  }
  return found;
}

const jobs = new Map();
const other = [];
const toLabel = new Map(); // threadId -> true, for emails with job links that do not carry LABEL yet
// Oldest first: an email arriving between two page calls only adds to the end.
const messages = [...(data.messages || [])].sort((a, b) =>
  String(a.date || a.internalDateIso || "").localeCompare(String(b.date || b.internalDateIso || "")));
for (const m of messages) {
  const body = String(m.body || "");
  const ids = [...new Set([...body.matchAll(/linkedin\.com\/(?:comm\/)?jobs\/view\/(\d+)/g)].map((x) => x[1]))];
  if (!ids.length) other.push(cut(m.subject || ""));
  else if (m.threadId && !(m.labels || []).includes(LABEL)) toLabel.set(m.threadId, true);
  const parsed = parseBody(body);
  for (const id of ids) {
    // A job without a readable block keeps the email subject, so it can still be judged by its page.
    const info = parsed.get(id) || { title: "", company: "", location: "", subject: cut(m.subject || "") };
    if (!jobs.has(id) || (!jobs.get(id).title && info.title)) {
      jobs.set(id, { url: `https://www.linkedin.com/jobs/view/${id}/`, ...info });
    }
  }
}

// Label the emails already read (page 1 only: later pages re-read the same search).
let labelled = 0;
let labelError = "";
if (!noLabel && page === 1 && toLabel.size) {
  const gog = (...a) => execFileSync("gog", ["-a", "auto", "gmail", ...a], { encoding: "utf8", env: { ...process.env, GOG_NO_WRAP: "1" }, timeout: 120_000 });
  try {
    try { gog("labels", "get", LABEL, "--json"); } catch { gog("labels", "create", LABEL); }
    const ids = [...toLabel.keys()];
    for (let i = 0; i < ids.length; i += 20) {
      gog("labels", "modify", ...ids.slice(i, i + 20), `--add=${LABEL}`, "--no-input");
      labelled += ids.slice(i, i + 20).length;
    }
  } catch (e) {
    labelError = String(e.stderr || e.message).slice(-300);
  }
}

const list = [...jobs.values()];
const pages = Math.max(1, Math.ceil(list.length / PAGE_SIZE));
const rows = list.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE).map((j) => JSON.stringify(j));
const head = { query, count: messages.length, jobs_total: list.length, page, pages, labelled, ...(labelError ? { label_error: labelError } : {}) };
console.log(`${JSON.stringify(head).slice(0, -1)},"jobs":[\n${rows.join(",\n")}\n],"other":${JSON.stringify(page === 1 ? other : [])}}`);
