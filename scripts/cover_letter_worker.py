#!/usr/bin/env python3
"""Host worker for cover letters: turns queue requests from the tracker site into letters.

The site (jobtracker container) can't reach the model itself. So the site writes `req-<id>.json`
into a queue folder, systemd (a .path unit) runs this script as root on the host, and the script
writes `res-<id>.json` back. The model is called as a bare completion: the command from
--model-cmd / JOB_SEARCH_MODEL_CMD gets the prompt on stdin and prints the letter (plain text, or
JSON {"ok": true, "outputs": [{"text": ...}]}), with no tools and no session.

Everything in the queue is untrusted: only regular files with a strict name and size are read,
only doc_id and fixed options are used. Setup: docs/server-setup.md and deploy/.

Run: python3 -I cover_letter_worker.py [--queue DIR] [--data DIR] [--repo DIR]
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cover_letter as cl  # noqa: E402

REQ_RE = re.compile(r"^req-([a-f0-9]{16,32})\.json$")
MAX_REQ_BYTES = 64 * 1024
STALE_SECONDS = 3600
MAX_PER_RUN = 5


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_result(queue: Path, rid: str, payload: dict[str, Any], owner: tuple[int, int]) -> None:
    # The queue is writable by the site (untrusted): never chmod/chown by path, only by descriptor.
    fd, tmp = tempfile.mkstemp(dir=queue, prefix=".res-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o640)
        os.fchown(fd, *owner)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    os.replace(tmp, queue / f"res-{rid}.json")


def read_request(path: Path) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, MAX_REQ_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_REQ_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def resume_text(repo: Path, job: dict[str, Any]) -> str:
    pdf = repo / "resumes" / cl.resume_file(job)
    if not pdf.is_file():
        return ""
    try:
        out = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True,
                             text=True, timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return cl.strip_contacts(out)[:12000]


def call_model(prompt: str, args: argparse.Namespace) -> str:
    cmd = shlex.split(args.model_cmd or "")
    if not cmd:
        raise RuntimeError("не задана команда модели (--model-cmd или JOB_SEARCH_MODEL_CMD)")
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=args.timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"модель вернула ошибку (код {proc.returncode})")
    letter = cl.extract_letter(proc.stdout)
    if len(letter) < 200:
        raise RuntimeError("модель вернула пустой или слишком короткий ответ")
    return letter


def process(path: Path, rid: str, args: argparse.Namespace, owner: tuple[int, int]) -> None:
    req = read_request(path)
    path.unlink(missing_ok=True)
    base = {"id": rid, "finished": now_iso()}
    if req is None:
        write_result(args.queue, rid, {**base, "ok": False, "error": "запрос не читается"}, owner)
        return
    try:
        opts = cl.clean_options(req)
        doc_id = str(req.get("doc_id") or "")
        jobs = json.loads((args.data / "jobs.json").read_text(encoding="utf-8"))
        job = next((j for j in jobs if j.get("doc_id") == doc_id), None)
        if job is None:
            raise ValueError("вакансия не найдена")
        description = opts["description"] or cl.fetch_description(job.get("url", ""))
        rules = (args.data / "rules.md")
        profile = cl.profile_from_rules(rules.read_text(encoding="utf-8")) if rules.is_file() else ""
        resume = resume_text(args.repo, job)
        if not resume and not profile:
            raise ValueError("не нашёл резюме")
        prompt = cl.build_prompt(job, opts, resume, profile, description)
        letter = call_model(prompt, args)
    except subprocess.TimeoutExpired:
        write_result(args.queue, rid, {**base, "ok": False, "error": "модель не ответила вовремя"}, owner)
        return
    except Exception as exc:  # noqa: BLE001 - every failure goes back to the site as text
        msg = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "внутренняя ошибка"
        print(f"cover-letter {rid}: {type(exc).__name__}: {exc}", file=sys.stderr)
        write_result(args.queue, rid, {**base, "ok": False, "error": msg}, owner)
        return
    write_result(args.queue, rid, {
        **base, "ok": True, "doc_id": doc_id, "letter": letter,
        "lang": opts["lang"], "tone": opts["tone"], "length": opts["length"],
        "emphasis": opts["emphasis"], "resume": cl.resume_tag(job),
        "description": bool(description),
    }, owner)


def cleanup(queue: Path) -> None:
    cutoff = time.time() - STALE_SECONDS
    for p in queue.iterdir():
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if p.name == ".lock":
            continue
        if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
            p.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--queue", type=Path, default=Path("/var/lib/jobtracker/letters"))
    ap.add_argument("--data", type=Path, default=Path("/opt/job-search/data"))
    ap.add_argument("--repo", type=Path, default=Path("/opt/job-search"))
    ap.add_argument("--model-cmd", default=os.environ.get("JOB_SEARCH_MODEL_CMD", ""),
                    help="model command; reads the prompt on stdin, prints the letter")
    ap.add_argument("--timeout", type=int, default=180)
    args = ap.parse_args(argv)
    queue: Path = args.queue
    if not queue.is_dir():
        print(f"no queue dir {queue}", file=sys.stderr)
        return 1
    qst = os.stat(queue)
    owner = (qst.st_uid, qst.st_gid)
    lock_fd = -1
    for _ in range(2):
        try:
            lock_fd = os.open(queue / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            break
        except OSError:
            (queue / ".lock").unlink(missing_ok=True)  # a symlink or a stray object planted under the lock name
    if lock_fd < 0:
        print("cannot open the lock file", file=sys.stderr)
        return 1
    with os.fdopen(lock_fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # another run is busy; the .path unit fires again on the next change
        done = 0
        while done < MAX_PER_RUN:
            for p in queue.glob("req-*"):  # foreign names would keep the .path unit firing forever
                if not REQ_RE.match(p.name):
                    shutil.rmtree(p, ignore_errors=True) if p.is_dir() and not p.is_symlink() else p.unlink(missing_ok=True)
            reqs = []
            for p in queue.iterdir():
                if not REQ_RE.match(p.name):
                    continue
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    reqs.append((st.st_mtime, p))
                else:
                    p.unlink(missing_ok=True)  # a symlink or device under a request name
            reqs = [p for _, p in sorted(reqs)]
            if not reqs:
                break
            path = reqs[0]
            process(path, REQ_RE.match(path.name).group(1), args, owner)
            done += 1
        cleanup(queue)
    return 0


if __name__ == "__main__":
    sys.exit(main())
