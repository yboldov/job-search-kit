#!/usr/bin/env python3
"""Lightweight zero-dependency HTTP server for the Job-Search active tracker."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

WEB_DIR = Path(__file__).resolve().parent
REPO_ROOT = WEB_DIR.parent
DATA_DIR = REPO_ROOT / "data"
JOBS_PATH = DATA_DIR / "jobs.json"
RUNS_PATH = DATA_DIR / "runs.json"
COMPANIES_PATH = DATA_DIR / "companies.json"
WHERE_PATH = DATA_DIR / "where_to_look.json"
SEARCH_PATH = DATA_DIR / "search.json"
RULES_PATH = DATA_DIR / "rules.md"
HISTORY_DIR = DATA_DIR / "search-history"
HISTORY_KEEP = 20
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from run_format import normalize_run  # noqa: E402
import cover_letter  # noqa: E402
import fetch_telegram  # noqa: E402
import search_config  # noqa: E402
import tracker  # noqa: E402

INDEX_PATH = WEB_DIR / "index.html"
LOGIN_PATH = WEB_DIR / "login.html"
SESSION_SECRET_PATH = DATA_DIR / ".session_secret"
# Cover letters: the site only drops requests here; a host worker (scripts/cover_letter_worker.py) calls the model.
LETTER_QUEUE = Path(os.environ.get("JOB_SEARCH_LETTER_QUEUE", "/var/lib/jobtracker/letters"))
LETTER_MAX_PENDING = 5

ALLOWED_STATUSES = ("new", "later", "rejected", "applied")
MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
SESSION_COOKIE_NAME = "job_tracker_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days
OTP_TTL_SECONDS = 300  # 5 minutes
OTP_COOLDOWN_SECONDS = 30
OTP_MAX_ATTEMPTS = 5
OTP_IP_WINDOW_SECONDS = 600  # 10 minutes
OTP_IP_MAX_REQUESTS = 3
OTP_GLOBAL_WINDOW_SECONDS = 3600  # 1 hour
OTP_GLOBAL_MAX_REQUESTS = 10
VERIFY_IP_WINDOW_SECONDS = 600
VERIFY_IP_MAX_FAILURES = 10
SOCKET_TIMEOUT_SECONDS = 15.0
DEFAULT_TELEGRAM_CHAT_ID = ""  # set JOB_SEARCH_TELEGRAM_CHAT_ID

STATUS_RE = re.compile(r"^/api/jobs/([^/]+)/status$")
NOTE_RE = re.compile(r"^/api/jobs/([^/]+)/note$")
REASON_RE = re.compile(r"^/api/jobs/([^/]+)/reject-reason$")
FOLLOWUP_RE = re.compile(r"^/api/jobs/([^/]+)/follow-up$")
SEARCH_RE = re.compile(r"^/api/search/(save|rules|restore|companies|query)$")
LETTER_RE = re.compile(r"^/api/jobs/([^/]+)/letter$")
LETTER_SAVE_RE = re.compile(r"^/api/jobs/([^/]+)/letter/save$")
LETTER_POLL_RE = re.compile(r"^/api/letter/([a-f0-9]{16,32})$")
WHERE_RE = re.compile(r"^/api/where/([^/]+)/checked$")
FOLLOW_UP_DAYS = 7
REJECT_REASON_CODES = (
    "local_language", "company_too_big", "wrong_role", "wrong_country",
    "wrong_industry", "closed", "other",
)

DATA_LOCK = threading.Lock()
GIT_LOCK = threading.Lock()
AUTH_LOCK = threading.Lock()
AUTO_COMMIT_ENABLED = False
AUTH_ENABLED = True
SESSION_SECRET = b""
OTP_STATE: dict[str, Any] = {
    "code_hash": "",
    "expires_at": 0.0,
    "last_sent_at": 0.0,
    "attempts": 0,
}
OTP_IP_TIMESTAMPS: dict[str, list[float]] = {}
OTP_GLOBAL_TIMESTAMPS: list[float] = []
VERIFY_FAIL_TIMESTAMPS: dict[str, list[float]] = {}
REVOKED_JTIS: dict[str, int] = {}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO 8601 format (seconds precision)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_today() -> date:
    """Today's date in UTC, same as the rest of the tracker."""
    return datetime.now(timezone.utc).date()


def parse_date_field(value: Any) -> str | None:
    """Validate a YYYY-MM-DD string (year 2020-2100); raise ValueError otherwise."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("date must be YYYY-MM-DD")
    parsed = date.fromisoformat(value)
    if not 2020 <= parsed.year <= 2100:
        raise ValueError("year must be between 2020 and 2100")
    return parsed.isoformat()


def read_json_list(path: Path) -> list[dict[str, Any]]:
    """Read a JSON array from disk, returning [] if the file does not exist."""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError(f"Expected JSON array in {path}")
    return data


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write JSON to disk via a temporary file in the target directory."""
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def atomic_write_text(path: Path, serialized: str) -> None:
    """Atomically write text to disk via a temporary file in the target directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the mode of an existing file (the daily agent must still read data/rules.md).
    existing_mode = (path.stat().st_mode & 0o777) if path.exists() else None
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, existing_mode if existing_mode is not None else 0o600)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _kind_info(kind: Any) -> tuple[Path, str]:
    if kind == "search":
        return SEARCH_PATH, "json"
    if kind == "rules":
        return RULES_PATH, "md"
    raise ValueError("Неизвестный вид настроек")


def _history_files(kind: str) -> list[Path]:
    _, ext = _kind_info(kind)
    if not HISTORY_DIR.is_dir():
        return []
    return sorted(HISTORY_DIR.glob(f"*-{kind}.{ext}"), reverse=True)


def save_versioned(kind: str, new_text: str) -> None:
    """Keep the version being replaced in data/search-history, then write the new one. Caller holds DATA_LOCK."""
    path, ext = _kind_info(kind)
    old_text = path.read_text(encoding="utf-8") if path.exists() else None
    if old_text == new_text:
        return
    if old_text is not None:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        (HISTORY_DIR / f"{stamp}-{kind}.{ext}").write_text(old_text, encoding="utf-8")
        for stale in _history_files(kind)[HISTORY_KEEP:]:
            stale.unlink(missing_ok=True)
    atomic_write_text(path, new_text)
    label = "searches" if kind == "search" else "search rules"
    maybe_auto_commit(f"Update {label} from the site", path)


def restore_version(kind: Any, version_id: Any) -> None:
    path, ext = _kind_info(kind)
    if not isinstance(version_id, str) or not re.fullmatch(r"\d{8}T\d{12}Z", version_id):
        raise ValueError("Неверный номер версии")
    src = HISTORY_DIR / f"{version_id}-{kind}.{ext}"
    if not src.is_file():
        raise ValueError("Такой версии нет (старые версии удаляются, хранятся последние %d)" % HISTORY_KEEP)
    text = src.read_text(encoding="utf-8")
    if kind == "search":
        old, current = json.loads(text), search_config.load()
        if isinstance(old, dict):  # a version saved before a setting existed keeps its present value
            old = {**{k: current[k] for k in ("titles", "title_stop", "limits", "mandatory_query", "visit_sites", "web_places")}, **old}
        text = json.dumps(search_config.validate(old), ensure_ascii=False, indent=2) + "\n"
    else:
        problems = search_config.validate_rules(text)
        if problems:
            raise ValueError("Эту версию вернуть нельзя: " + "; ".join(problems))
    save_versioned(kind, text)


def save_companies(items: Any) -> None:
    """Merge the «Компании» tab into data/companies.json. Caller holds DATA_LOCK."""
    current = read_json_list(COMPANIES_PATH)
    merged = tracker.merge_site_companies(current, items, utc_today().isoformat())
    if merged != current:
        atomic_write_json(COMPANIES_PATH, merged)
        maybe_auto_commit("Update mandatory companies from the site", COMPANIES_PATH)


def search_payload() -> dict[str, Any]:
    """Everything the «Поиск» section shows. Caller holds DATA_LOCK."""
    history = {
        kind: [
            {"id": p.name.split("-")[0], "size": p.stat().st_size}
            for p in _history_files(kind)
        ]
        for kind in ("search", "rules")
    }
    health: Any = {}
    try:
        health = json.loads((DATA_DIR / "source-health.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass  # written by the daily runner; absent until its first run
    last_hash = None
    try:
        runs = json.loads((DATA_DIR / "runs.json").read_text(encoding="utf-8"))
        last = max((r for r in runs if isinstance(r, dict) and r.get("date")), key=lambda r: r["date"], default=None)
        last_hash = (last or {}).get("rules_hash")
    except (OSError, ValueError, TypeError):
        pass
    companies: list[dict[str, Any]] = []
    try:
        companies = tracker.site_companies(read_json_list(COMPANIES_PATH))
    except (OSError, ValueError, AttributeError):
        pass  # a broken file must not take the whole section down
    return {
        "last_run_rules_hash": last_hash,
        "health": health if isinstance(health, dict) else {},
        "config": search_config.load(),
        "limit_ranges": {k: [v[1], v[2]] for k, v in search_config.LIMITS.items()},
        "companies": companies,
        "sources": {k: {"label": v[0], "group": v[1]} for k, v in search_config.KNOWN_SOURCES.items()},
        "rules": RULES_PATH.read_text(encoding="utf-8") if RULES_PATH.exists() else "",
        "history": history,
        "rules_hash": search_config.rules_hash(),
    }


def maybe_auto_commit(message: str, path: Path = JOBS_PATH) -> None:
    """Commit one data file (default data/jobs.json) if --auto-commit is enabled."""
    if not AUTO_COMMIT_ENABLED:
        return
    rel_path = str(path.relative_to(REPO_ROOT))
    with GIT_LOCK:
        try:
            subprocess.run(
                ["git", "-C", str(REPO_ROOT), "add", "--", rel_path],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            diff_check = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "diff", "--cached", "--quiet", "--", rel_path],
                capture_output=True,
                timeout=10,
            )
            if diff_check.returncode == 0:
                return
            subprocess.run(
                ["git", "-C", str(REPO_ROOT), "commit", "-m", message, "--", rel_path],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except Exception as exc:  # pragma: no cover - best-effort optional hook
            print(f"[warn] auto-commit failed: {exc}", file=sys.stderr)


def load_or_create_session_secret() -> bytes:
    """Load persistent HMAC secret from disk or generate a new 32-byte key."""
    env_secret = os.environ.get("JOB_SEARCH_SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    if SESSION_SECRET_PATH.exists():
        raw = SESSION_SECRET_PATH.read_text(encoding="utf-8").strip()
        if raw:
            return bytes.fromhex(raw)
    SESSION_SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    SESSION_SECRET_PATH.write_text(key.hex() + "\n", encoding="utf-8")
    os.chmod(SESSION_SECRET_PATH, 0o600)
    return key


def get_telegram_credentials() -> tuple[str, str]:
    """Return (bot_token, chat_id) from the environment."""
    chat_id = os.environ.get("JOB_SEARCH_TELEGRAM_CHAT_ID", "").strip() or DEFAULT_TELEGRAM_CHAT_ID
    bot_token = os.environ.get("JOB_SEARCH_TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("Telegram bot token not configured")
    if not chat_id:
        raise RuntimeError("JOB_SEARCH_TELEGRAM_CHAT_ID is not set")
    return bot_token, chat_id


def send_telegram_message(text: str) -> None:
    """Send a message via Telegram Bot API."""
    bot_token, chat_id = get_telegram_credentials()
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error: {data}")


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def create_session_token(subject: str) -> str:
    payload = json.dumps(
        {
            "sub": subject,
            "exp": int(time.time()) + SESSION_TTL_SECONDS,
            "jti": secrets.token_hex(16),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    body = _b64u_encode(payload)
    sig = hmac.new(SESSION_SECRET, body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64u_encode(sig)}"


def parse_session_payload(token: str) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    try:
        body, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(SESSION_SECRET, body.encode("ascii"), hashlib.sha256).digest()
        actual_sig = _b64u_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64u_decode(body).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        return payload
    except Exception:
        return None


def verify_session_token(token: str) -> bool:
    payload = parse_session_payload(token)
    if payload is None:
        return False
    now_int = int(time.time())
    if int(payload.get("exp", 0)) <= now_int:
        return False
    jti = payload.get("jti")
    if isinstance(jti, str) and jti:
        with AUTH_LOCK:
            if jti in REVOKED_JTIS:
                return False
    return True


def revoke_session_token(token: str) -> None:
    payload = parse_session_payload(token)
    if payload is None:
        return
    jti = payload.get("jti")
    exp = int(payload.get("exp", 0))
    now_int = int(time.time())
    if isinstance(jti, str) and jti and exp > now_int:
        with AUTH_LOCK:
            expired = [k for k, v in REVOKED_JTIS.items() if v <= now_int]
            for k in expired:
                del REVOKED_JTIS[k]
            REVOKED_JTIS[jti] = exp


def hash_otp_code(code: str) -> str:
    return hmac.new(SESSION_SECRET, code.encode("utf-8"), hashlib.sha256).hexdigest()


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


CSP_HTML = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


class TrackerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WebServer"
    sys_version = ""

    def setup(self) -> None:
        self.request.settimeout(SOCKET_TIMEOUT_SECONDS)
        super().setup()

    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "").strip()
        if xff:
            # rightmost entry is appended by the reverse proxy in front; leftmost is client-controlled
            last = xff.split(",")[-1].strip()
            if last:
                return last
        return self.client_address[0] if self.client_address else "unknown"

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f"[{self.log_date_time_string()}] {self._client_ip()} - {format % args}\n")

    def _send_security_headers(self, is_html: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive, nosnippet")
        if self._is_https_request():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        if is_html:
            self.send_header("Content-Security-Policy", CSP_HTML)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        cache_control: str = "no-store",
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self._send_security_headers(is_html=content_type.startswith("text/html"))
            for k, v in extra_headers or []:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            raw,
            "application/json; charset=utf-8",
            cache_control="no-store",
            extra_headers=extra_headers,
        )

    def _send_redirect(self, location: str) -> None:
        try:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers(is_html=False)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _is_https_request(self) -> bool:
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return proto == "https"

    def _expected_host(self) -> str:
        return (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip().lower()

    def _verify_same_origin(self) -> bool:
        sec_fetch_site = self.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False
        expected_host = self._expected_host()
        origin = self.headers.get("Origin", "").strip()
        if origin:
            parsed = urlsplit(origin)
            if not expected_host or parsed.netloc.lower() != expected_host:
                return False
            if self._is_https_request() and parsed.scheme.lower() != "https":
                return False
            return True
        referer = self.headers.get("Referer", "").strip()
        if referer:
            parsed = urlsplit(referer)
            if not expected_host or parsed.netloc.lower() != expected_host:
                return False
            if self._is_https_request() and parsed.scheme.lower() != "https":
                return False
        return True

    def _get_session_cookie_value(self) -> str:
        cookie_hdr = self.headers.get("Cookie", "")
        if not cookie_hdr:
            return ""
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_hdr)
        except Exception:
            return ""
        morsel = cookie.get(SESSION_COOKIE_NAME)
        return morsel.value if morsel is not None else ""

    def _is_authenticated(self) -> bool:
        if not AUTH_ENABLED:
            return True
        val = self._get_session_cookie_value()
        if not val:
            return False
        return verify_session_token(val)

    def _build_session_cookie(self, value: str, max_age: int) -> str:
        parts = [
            f"{SESSION_COOKIE_NAME}={value}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={max_age}",
        ]
        if self._is_https_request():
            parts.append("Secure")
        return "; ".join(parts)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _read_json_body(self) -> dict[str, Any]:
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ValueError("Content-Type must be application/json")
        length_hdr = self.headers.get("Content-Length")
        if length_hdr is None:
            raise ValueError("Missing Content-Length header")
        try:
            length = int(length_hdr)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError(f"Request body must be between 0 and {MAX_BODY_BYTES} bytes")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError("Invalid UTF-8 JSON body") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path

        if path == "/robots.txt":
            robots = b"User-agent: *\nDisallow: /\n"
            self._send_bytes(HTTPStatus.OK, robots, "text/plain; charset=utf-8", cache_control="public, max-age=3600")
            return

        if path == "/favicon.ico":
            self._send_bytes(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
            return

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return

        if path == "/login":
            if self._is_authenticated():
                self._send_redirect("/")
                return
            if not LOGIN_PATH.exists():
                self._send_error_json(HTTPStatus.NOT_FOUND, "web/login.html not found")
                return
            self._send_bytes(
                HTTPStatus.OK,
                LOGIN_PATH.read_bytes(),
                "text/html; charset=utf-8",
                cache_control="no-store",
            )
            return

        if path in ("/", "/index.html"):
            if not self._is_authenticated():
                self._send_redirect("/login")
                return
            if not INDEX_PATH.exists():
                self._send_error_json(HTTPStatus.NOT_FOUND, "web/index.html not found")
                return
            html_bytes = INDEX_PATH.read_bytes()
            self._send_bytes(
                HTTPStatus.OK,
                html_bytes,
                "text/html; charset=utf-8",
                cache_control="no-cache",
            )
            return

        if path == "/api/data":
            if not self._is_authenticated():
                self._send_error_json(HTTPStatus.UNAUTHORIZED, "Authentication required")
                return
            try:
                with DATA_LOCK:
                    jobs = read_json_list(JOBS_PATH)
                    runs = read_json_list(RUNS_PATH)
                    companies = read_json_list(COMPANIES_PATH)
                    where = read_json_list(WHERE_PATH)
            except Exception as exc:
                self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to load data: {exc}")
                return
            self._send_json(
                HTTPStatus.OK,
                {"jobs": jobs, "runs": [normalize_run(r) for r in runs], "companies": companies, "where": where},
            )
            return

        if path == "/api/search":
            if not self._is_authenticated():
                self._send_error_json(HTTPStatus.UNAUTHORIZED, "Authentication required")
                return
            with DATA_LOCK:
                payload = search_payload()
            self._send_json(HTTPStatus.OK, payload)
            return

        if path == "/api/search/telegram-check":
            if not self._is_authenticated():
                self._send_error_json(HTTPStatus.UNAUTHORIZED, "Authentication required")
                return
            raw = (parse_qs(urlsplit(self.path).query).get("name") or [""])[0][:200]
            self._send_json(HTTPStatus.OK, fetch_telegram.check_channel(raw))  # network call, no DATA_LOCK held
            return

        poll = LETTER_POLL_RE.match(path)
        if poll:
            if not self._is_authenticated():
                self._send_error_json(HTTPStatus.UNAUTHORIZED, "Authentication required")
                return
            self._handle_letter_poll(poll.group(1))
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:  # noqa: N802
        if not self._verify_same_origin():
            self._send_error_json(HTTPStatus.FORBIDDEN, "Forbidden origin")
            return

        path = urlsplit(self.path).path

        if path == "/api/auth/request-code":
            self._handle_request_code()
            return

        if path == "/api/auth/verify-code":
            self._handle_verify_code()
            return

        if path == "/api/auth/logout":
            self._handle_logout()
            return

        if not self._is_authenticated():
            self._send_error_json(HTTPStatus.UNAUTHORIZED, "Authentication required")
            return

        status_match = STATUS_RE.match(path)
        if status_match:
            doc_id = unquote(status_match.group(1))
            self._handle_update_status(doc_id)
            return

        note_match = NOTE_RE.match(path)
        if note_match:
            doc_id = unquote(note_match.group(1))
            self._handle_update_note(doc_id)
            return

        reason_match = REASON_RE.match(path)
        if reason_match:
            doc_id = unquote(reason_match.group(1))
            self._handle_update_reject_reason(doc_id)
            return

        followup_match = FOLLOWUP_RE.match(path)
        if followup_match:
            self._handle_follow_up(unquote(followup_match.group(1)))
            return

        letter_match = LETTER_RE.match(path)
        if letter_match:
            self._handle_letter_request(unquote(letter_match.group(1)))
            return

        letter_save = LETTER_SAVE_RE.match(path)
        if letter_save:
            self._handle_letter_save(unquote(letter_save.group(1)))
            return

        where_match = WHERE_RE.match(path)
        if where_match:
            self._handle_where_checked(unquote(where_match.group(1)))
            return

        search_match = SEARCH_RE.match(path)
        if search_match:
            self._handle_search_write(search_match.group(1))
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")

    def _handle_search_write(self, action: str) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        try:
            with DATA_LOCK:
                if action == "save":
                    new_text = json.dumps(search_config.validate(body), ensure_ascii=False, indent=2) + "\n"
                    save_versioned("search", new_text)
                elif action == "rules":
                    text = body.get("text")
                    problems = search_config.validate_rules(text)
                    if problems:
                        raise ValueError("; ".join(problems))
                    save_versioned("rules", text.replace("\r\n", "\n"))
                elif action == "companies":
                    save_companies(body.get("companies"))
                elif action == "query":  # the query alone, onto the current settings
                    cfg = {**search_config.load(), "mandatory_query": body.get("mandatory_query", "")}
                    save_versioned("search", json.dumps(search_config.validate(cfg), ensure_ascii=False, indent=2) + "\n")
                else:
                    restore_version(body.get("kind"), body.get("id"))
                payload = search_payload()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to save: {exc}")
            return
        self._send_json(HTTPStatus.OK, payload)

    def _handle_request_code(self) -> None:
        if not AUTH_ENABLED:
            self._send_json(HTTPStatus.OK, {"ok": True, "auth": "disabled"})
            return
        now = time.time()
        ip = self._client_ip()
        with AUTH_LOCK:
            OTP_GLOBAL_TIMESTAMPS[:] = [t for t in OTP_GLOBAL_TIMESTAMPS if now - t < OTP_GLOBAL_WINDOW_SECONDS]
            if len(OTP_GLOBAL_TIMESTAMPS) >= OTP_GLOBAL_MAX_REQUESTS:
                self._send_error_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    "Превышен часовой лимит запросов кода. Попробуйте позже.",
                )
                return
            ip_hist = [t for t in OTP_IP_TIMESTAMPS.get(ip, []) if now - t < OTP_IP_WINDOW_SECONDS]
            if len(ip_hist) >= OTP_IP_MAX_REQUESTS:
                OTP_IP_TIMESTAMPS[ip] = ip_hist
                self._send_error_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    "Слишком много запросов кода с вашего IP. Подождите 10 минут.",
                )
                return
            elapsed = now - float(OTP_STATE["last_sent_at"])
            if elapsed < OTP_COOLDOWN_SECONDS:
                wait_sec = int(OTP_COOLDOWN_SECONDS - elapsed) + 1
                self._send_error_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    f"Подождите {wait_sec} сек. перед повторной отправкой кода",
                )
                return
            code = f"{secrets.randbelow(1_000_000):06d}"
            OTP_STATE["code_hash"] = hash_otp_code(code)
            OTP_STATE["expires_at"] = now + OTP_TTL_SECONDS
            OTP_STATE["last_sent_at"] = now
            OTP_STATE["attempts"] = 0
            ip_hist.append(now)
            OTP_IP_TIMESTAMPS[ip] = ip_hist
            OTP_GLOBAL_TIMESTAMPS.append(now)

        try:
            send_telegram_message(f"{code} — вход на трекер вакансий")
        except Exception as exc:
            print(f"[error] Telegram OTP send failed ({type(exc).__name__})", file=sys.stderr)
            with AUTH_LOCK:
                OTP_STATE["code_hash"] = ""
                OTP_STATE["expires_at"] = 0.0
                OTP_STATE["last_sent_at"] = 0.0
            self._send_error_json(HTTPStatus.BAD_GATEWAY, "Не удалось отправить код в Telegram. Попробуйте позже.")
            return

        self._send_json(HTTPStatus.OK, {"ok": True})

    def _handle_verify_code(self) -> None:
        if not AUTH_ENABLED:
            self._send_json(HTTPStatus.OK, {"ok": True})
            return
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        code = str(body.get("code") or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Введите 6-значный код")
            return

        now = time.time()
        ip = self._client_ip()
        with AUTH_LOCK:
            fail_hist = [t for t in VERIFY_FAIL_TIMESTAMPS.get(ip, []) if now - t < VERIFY_IP_WINDOW_SECONDS]
            if len(fail_hist) >= VERIFY_IP_MAX_FAILURES:
                VERIFY_FAIL_TIMESTAMPS[ip] = fail_hist
                self._send_error_json(HTTPStatus.TOO_MANY_REQUESTS, "Слишком много неверных попыток. Попробуйте позже.")
                return
            expected_hash = str(OTP_STATE["code_hash"] or "")
            expires_at = float(OTP_STATE["expires_at"] or 0.0)
            if not expected_hash or now > expires_at:
                self._send_error_json(HTTPStatus.UNAUTHORIZED, "Код истёк или не запрашивался. Запросите новый код.")
                return
            if int(OTP_STATE["attempts"]) >= OTP_MAX_ATTEMPTS:
                OTP_STATE["code_hash"] = ""
                self._send_error_json(HTTPStatus.TOO_MANY_REQUESTS, "Слишком много неверных попыток. Запросите новый код.")
                return
            if not hmac.compare_digest(expected_hash, hash_otp_code(code)):
                OTP_STATE["attempts"] = int(OTP_STATE["attempts"]) + 1
                fail_hist.append(now)
                VERIFY_FAIL_TIMESTAMPS[ip] = fail_hist
                self._send_error_json(HTTPStatus.UNAUTHORIZED, "Неверный код")
                return
            OTP_STATE["code_hash"] = ""
            OTP_STATE["expires_at"] = 0.0
            OTP_STATE["attempts"] = 0

        _, chat_id = get_telegram_credentials()
        token = create_session_token(chat_id)
        cookie_hdr = self._build_session_cookie(token, SESSION_TTL_SECONDS)
        self._send_json(HTTPStatus.OK, {"ok": True}, extra_headers=[("Set-Cookie", cookie_hdr)])

    def _handle_logout(self) -> None:
        token = self._get_session_cookie_value()
        if token:
            revoke_session_token(token)
        cookie_hdr = self._build_session_cookie("", 0)
        self._send_json(HTTPStatus.OK, {"ok": True}, extra_headers=[("Set-Cookie", cookie_hdr)])

    def _handle_update_status(self, doc_id: str) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        new_status = body.get("status")
        if not isinstance(new_status, str) or new_status not in ALLOWED_STATUSES:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                f"Invalid status; expected one of {', '.join(ALLOWED_STATUSES)}",
            )
            return

        updated_job: dict[str, Any] | None = None
        try:
            with DATA_LOCK:
                jobs = read_json_list(JOBS_PATH)
                for job in jobs:
                    if job.get("doc_id") == doc_id:
                        job["status"] = new_status
                        job["status_changed"] = utc_now_iso()
                        if new_status == "applied":
                            if not job.get("follow_up"):
                                job["follow_up"] = (utc_today() + timedelta(days=FOLLOW_UP_DAYS)).isoformat()
                                job["follow_up_auto"] = True
                        elif job.get("follow_up_auto") is True:
                            job.pop("follow_up", None)
                            job.pop("follow_up_auto", None)
                        updated_job = dict(job)
                        break
                if updated_job is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, f"Job '{doc_id}' not found")
                    return
                atomic_write_json(JOBS_PATH, jobs)
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to save status: {exc}")
            return

        maybe_auto_commit(f"Update job status: {doc_id} -> {new_status}")
        self._send_json(HTTPStatus.OK, updated_job)

    def _handle_update_note(self, doc_id: str) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if "user_note" in body:
            raw_note = body.get("user_note")
        elif "note" in body:
            raw_note = body.get("note")
        else:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Missing 'user_note' or 'note' field")
            return

        if raw_note is None:
            raw_note = ""
        if not isinstance(raw_note, str):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Note must be a string")
            return
        if len(raw_note) > 10000:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Note is too long (max 10000 chars)")
            return

        mode = body.get("mode", "set")
        if mode not in ("set", "append"):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid mode; expected 'set' or 'append'")
            return

        text = raw_note.strip()
        updated_job: dict[str, Any] | None = None
        try:
            with DATA_LOCK:
                jobs = read_json_list(JOBS_PATH)
                for job in jobs:
                    if job.get("doc_id") == doc_id:
                        if mode == "append" and text:
                            existing = str(job.get("user_note") or "").strip()
                            final_text = f"{existing}\n{text}" if existing else text
                        else:
                            final_text = text

                        if final_text:
                            job["user_note"] = final_text
                            job["user_note_changed"] = utc_now_iso()
                        else:
                            job.pop("user_note", None)
                            job.pop("user_note_changed", None)

                        updated_job = dict(job)
                        break
                if updated_job is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, f"Job '{doc_id}' not found")
                    return
                atomic_write_json(JOBS_PATH, jobs)
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to save note: {exc}")
            return

        maybe_auto_commit(f"Update job note: {doc_id}")
        self._send_json(HTTPStatus.OK, updated_job)

    def _handle_follow_up(self, doc_id: str) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if "date" not in body:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Missing 'date' field")
            return
        new_date: str | None = None
        if body["date"] is not None:
            try:
                new_date = parse_date_field(body["date"])
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return

        updated_job: dict[str, Any] | None = None
        try:
            with DATA_LOCK:
                jobs = read_json_list(JOBS_PATH)
                for job in jobs:
                    if job.get("doc_id") == doc_id:
                        if new_date:
                            job["follow_up"] = new_date
                            job["follow_up_auto"] = False
                        else:
                            job.pop("follow_up", None)
                            job.pop("follow_up_auto", None)
                        updated_job = dict(job)
                        break
                if updated_job is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, f"Job '{doc_id}' not found")
                    return
                atomic_write_json(JOBS_PATH, jobs)
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to save follow-up: {exc}")
            return

        maybe_auto_commit(f"Update follow-up date: {doc_id}")
        self._send_json(HTTPStatus.OK, updated_job)

    def _handle_letter_request(self, doc_id: str) -> None:
        try:
            body = self._read_json_body()
            opts = cover_letter.clean_options(body)
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        with DATA_LOCK:
            if not any(j.get("doc_id") == doc_id for j in read_json_list(JOBS_PATH)):
                self._send_error_json(HTTPStatus.NOT_FOUND, f"Job '{doc_id}' not found")
                return
        if not LETTER_QUEUE.is_dir():
            self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, "Письма на этом сервере пока не подключены")
            return
        try:
            pending = sum(1 for p in LETTER_QUEUE.iterdir() if p.name.startswith("req-"))
            if pending >= LETTER_MAX_PENDING:
                self._send_error_json(HTTPStatus.TOO_MANY_REQUESTS, "Уже пишутся другие письма, подождите минуту")
                return
            rid = secrets.token_hex(12)
            tmp = LETTER_QUEUE / f".req-{rid}.tmp"
            tmp.write_text(json.dumps({"doc_id": doc_id, **opts}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, LETTER_QUEUE / f"req-{rid}.json")  # the worker only sees finished files
        except OSError as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Не удалось поставить письмо в очередь: {exc}")
            return
        self._send_json(HTTPStatus.ACCEPTED, {"request_id": rid})

    def _handle_letter_poll(self, rid: str) -> None:
        res_path = LETTER_QUEUE / f"res-{rid}.json"
        if not res_path.is_file():
            self._send_json(HTTPStatus.OK, {"status": "pending"})
            return
        try:
            res = json.loads(res_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._send_json(HTTPStatus.OK, {"status": "pending"})
            return
        if not isinstance(res, dict) or not res.get("ok"):
            error = str(res.get("error") or "не получилось") if isinstance(res, dict) else "не получилось"
            res_path.unlink(missing_ok=True)
            self._send_json(HTTPStatus.OK, {"status": "error", "error": error[:300]})
            return
        letter = {
            "text": str(res.get("letter") or "")[: cover_letter.MAX_LETTER],
            "lang": res.get("lang"), "tone": res.get("tone"), "length": res.get("length"),
            "emphasis": str(res.get("emphasis") or "")[: cover_letter.MAX_EMPHASIS],
            "resume": str(res.get("resume") or "")[:10],
            "described": bool(res.get("description")),
            "generated": utc_now_iso(), "edited": False,
        }
        doc_id = str(res.get("doc_id") or "")
        try:
            with DATA_LOCK:
                jobs = read_json_list(JOBS_PATH)
                job = next((j for j in jobs if j.get("doc_id") == doc_id), None)
                if job is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, f"Job '{doc_id}' not found")
                    return
                job["cover_letter"] = letter
                atomic_write_json(JOBS_PATH, jobs)
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to save letter: {exc}")
            return
        res_path.unlink(missing_ok=True)
        maybe_auto_commit(f"Cover letter: {doc_id}")
        self._send_json(HTTPStatus.OK, {"status": "done", "doc_id": doc_id, "cover_letter": letter})

    def _handle_letter_save(self, doc_id: str) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        text = body.get("text")
        if not isinstance(text, str) or len(text) > cover_letter.MAX_LETTER:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Текст письма слишком длинный или не строка")
            return
        updated: dict[str, Any] | None = None
        try:
            with DATA_LOCK:
                jobs = read_json_list(JOBS_PATH)
                for job in jobs:
                    if job.get("doc_id") == doc_id and isinstance(job.get("cover_letter"), dict):
                        if text.strip() != job["cover_letter"].get("text", "").strip():
                            job["cover_letter"]["text"] = text
                            job["cover_letter"]["edited"] = True
                        updated = job["cover_letter"]
                        break
                if updated is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "Письма для этой вакансии нет")
                    return
                atomic_write_json(JOBS_PATH, jobs)
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to save letter: {exc}")
            return
        maybe_auto_commit(f"Cover letter edited: {doc_id}")
        self._send_json(HTTPStatus.OK, updated)

    def _handle_where_checked(self, site_id: str) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if "date" not in body:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Missing 'date' field")
            return
        new_date: str | None = None
        if body["date"] is not None:
            try:
                new_date = parse_date_field(body["date"])
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return

        updated_site: dict[str, Any] | None = None
        try:
            with DATA_LOCK:
                sites = read_json_list(WHERE_PATH)
                for site in sites:
                    if site.get("id") == site_id:
                        if new_date:
                            site["checked"] = new_date
                        else:
                            site.pop("checked", None)
                        updated_site = dict(site)
                        break
                if updated_site is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, f"Site '{site_id}' not found")
                    return
                atomic_write_json(WHERE_PATH, sites)
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to save mark: {exc}")
            return

        maybe_auto_commit(f"Update where-to-look mark: {site_id}", WHERE_PATH)
        self._send_json(HTTPStatus.OK, updated_site)

    def _handle_update_reject_reason(self, doc_id: str) -> None:
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        reasons = body.get("reasons", [])
        text = body.get("text", "")
        if reasons is None:
            reasons = []
        if text is None:
            text = ""
        if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "'reasons' must be a list of strings")
            return
        bad = [r for r in reasons if r not in REJECT_REASON_CODES]
        if bad:
            self._send_error_json(HTTPStatus.BAD_REQUEST, f"Unknown reason code(s): {', '.join(bad)}")
            return
        if not isinstance(text, str):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "'text' must be a string")
            return
        text = text.strip()
        if len(text) > 300:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Text is too long (max 300 chars)")
            return
        unique_reasons = [r for i, r in enumerate(reasons) if r not in reasons[:i]]

        updated_job: dict[str, Any] | None = None
        try:
            with DATA_LOCK:
                jobs = read_json_list(JOBS_PATH)
                for job in jobs:
                    if job.get("doc_id") == doc_id:
                        if unique_reasons:
                            job["reject_reasons"] = unique_reasons
                        else:
                            job.pop("reject_reasons", None)
                        if text:
                            job["reject_text"] = text
                        else:
                            job.pop("reject_text", None)
                        if unique_reasons or text:
                            job["reject_changed"] = utc_now_iso()
                        else:
                            job.pop("reject_changed", None)
                        updated_job = dict(job)
                        break
                if updated_job is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, f"Job '{doc_id}' not found")
                    return
                atomic_write_json(JOBS_PATH, jobs)
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to save reason: {exc}")
            return

        maybe_auto_commit(f"Update reject reason: {doc_id}")
        self._send_json(HTTPStatus.OK, updated_job)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Job-Search active web tracker server")
    parser.add_argument("--host", default="0.0.0.0", help="Host/IP to bind (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8787, help="Port to listen on (default: 8787)")
    parser.add_argument(
        "--auto-commit",
        action="store_true",
        default=os.environ.get("JOB_SEARCH_AUTO_COMMIT", "").strip().lower() in ("1", "true", "yes"),
        help="Automatically commit data/jobs.json updates to git",
    )
    parser.add_argument(
        "--no-auth",
        action="store_true",
        default=os.environ.get("JOB_SEARCH_NO_AUTH", "").strip().lower() in ("1", "true", "yes"),
        help="Disable Telegram OTP authentication",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    global AUTO_COMMIT_ENABLED, AUTH_ENABLED, SESSION_SECRET
    args = parse_args(argv)
    AUTO_COMMIT_ENABLED = bool(args.auto_commit)
    AUTH_ENABLED = not bool(args.no_auth)
    SESSION_SECRET = load_or_create_session_secret()

    server = ReusableThreadingHTTPServer((args.host, args.port), TrackerHandler)
    actual_port = server.server_address[1]
    print(
        f"Job-Search web tracker listening on http://{args.host}:{actual_port} "
        f"(auto_commit={'on' if AUTO_COMMIT_ENABLED else 'off'}, auth={'on' if AUTH_ENABLED else 'off'})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
