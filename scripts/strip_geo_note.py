#!/usr/bin/env python3
"""One-off: remove the old «Вне основных географий: <страна>.» prefix from job notes (geography no longer matters).

Usage: strip_geo_note.py [--write] [path]   (dry run by default; default path data/jobs.json)
Scores are not touched: they need a new assessment by the agent.
"""
import json
import re
import sys
from pathlib import Path

PREFIX = re.compile(r"Вне основных географий:[^.]*\.\s*")


def strip_note(note: str) -> str:
    return PREFIX.sub("", note).strip()


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--write"]
    path = Path(args[0]) if args else Path(__file__).resolve().parent.parent / "data" / "jobs.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    jobs = data["jobs"] if isinstance(data, dict) else data
    changed = 0
    for j in jobs:
        note = j.get("note")
        if isinstance(note, str) and "Вне основных географий" in note:
            j["note"] = strip_note(note)
            changed += 1
    print(f"{changed} of {len(jobs)} notes changed" + ("" if "--write" in sys.argv else " (dry run, pass --write)"))
    if "--write" in sys.argv and changed:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
