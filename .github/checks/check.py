#!/usr/bin/env python3
"""Repository checks for GitHub Actions (signal only).

Run from the repository root:  python3 -I .github/checks/check.py
Needs PyYAML. Reads tracked files only and never executes repository code.

BASE_SHA (optional): the commit before the push; HEAD^1 for a pull request (the base the merge was
built on). The size check looks at every commit after it. Without a usable BASE_SHA it uses the merge base with origin/main; if that leaves nothing
to look at, it checks the size of every tracked file.
Optional exceptions: .github/checks/big-files.json  {"path": allowed size in bytes}
"""
import csv
import io
import json
import os
import re
import subprocess
import sys
import warnings

import yaml

LIMIT = 5 * 1024 * 1024
MARKER = re.compile(rb"^(<<<<<<<|>>>>>>>) ")
ALLOWED = ".github/checks/big-files.json"

errors = []


def fail(path, message, line=None):
    errors.append((path, line, message))


def git(*args, check=True):
    res = subprocess.run(["git", *args], capture_output=True)
    if check and res.returncode != 0:
        sys.exit(f"git {args[0]} failed: {res.stderr.decode(errors='replace').strip()}")
    return res


def names(raw):
    return [os.fsdecode(p) for p in raw.split(b"\0") if p]


# ---------- content of tracked files ----------

def check_markers(path, data):
    if b"\0" in data[:8192]:  # binary
        return
    for number, line in enumerate(data.split(b"\n"), 1):
        if MARKER.match(line):
            fail(path, "маркер конфликта слияния", number)


def check_python(path, data):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(data, path, "exec", dont_inherit=True)
    except SyntaxError as e:
        fail(path, f"Python не компилируется: {e.msg}", e.lineno)
    except Exception as e:
        fail(path, f"Python не компилируется: {type(e).__name__}")


def check_json(path, data):
    try:
        json.loads(data.decode("utf-8"))
    except json.JSONDecodeError as e:
        fail(path, f"JSON не разбирается: {e.msg}", e.lineno)
    except (ValueError, RecursionError) as e:
        fail(path, f"JSON не разбирается: {type(e).__name__}")


def check_jsonl(path, data):
    for number, line in enumerate(data.split(b"\n"), 1):
        if not line.strip():
            continue
        try:
            json.loads(line.decode("utf-8"))
        except json.JSONDecodeError as e:
            fail(path, f"JSONL: строка не разбирается: {e.msg}", number)
        except (ValueError, RecursionError) as e:
            fail(path, f"JSONL: строка не разбирается: {type(e).__name__}", number)


def check_csv(path, data):
    """Broken quoting, or a row whose number of fields differs from the header."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        fail(path, "CSV не в кодировке UTF-8")
        return
    csv.field_size_limit(LIMIT * 2)
    # not str.splitlines: it also breaks on form feed, U+2028 and the like, which csv writes unquoted
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    width = None
    try:
        for row in reader:
            if not row:
                continue
            if width is None:
                width = len(row)
            elif len(row) != width:
                fail(path, f"CSV: в строке {len(row)} полей, в заголовке {width}", reader.line_num)
    except csv.Error as e:
        fail(path, f"CSV не разбирается: {e}", reader.line_num)


def check_yaml(path, data):
    try:
        for _ in yaml.safe_load_all(data):
            pass
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        # only the problem and the line: the full text would quote the file into the log
        fail(path, f"YAML не разбирается: {getattr(e, 'problem', None) or type(e).__name__}",
             mark.line + 1 if mark else None)
    except (ValueError, RecursionError) as e:
        fail(path, f"YAML не разбирается: {type(e).__name__}")


PARSERS = {".py": check_python, ".json": check_json, ".jsonl": check_jsonl, ".csv": check_csv,
           ".yml": check_yaml, ".yaml": check_yaml}


def check_contents(files):
    for path in files:
        if os.path.islink(path) or not os.path.isfile(path):  # symlink, submodule, deleted locally
            continue
        with open(path, "rb") as fh:
            data = fh.read()
        check_markers(path, data)
        parser = PARSERS.get(os.path.splitext(path)[1].lower())
        if parser:
            parser(path, data)


# ---------- big files ----------

def commit_id(ref):
    res = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return res.stdout.decode().strip() if res.returncode == 0 else None


def find_base():
    asked = os.environ.get("BASE_SHA", "").strip()
    if asked.strip("0") and commit_id(asked):
        return asked
    # new branch (all zeros), rewritten history, or a local run
    res = git("merge-base", "origin/main", "HEAD", check=False)
    base = res.stdout.decode().strip() if res.returncode == 0 else ""
    return base if base and base != commit_id("HEAD") else None


def tree(commit, paths=None):
    """{path: (blob, size)} of the files in a commit."""
    args = ["--literal-pathspecs", "ls-tree", "-r", "-l", "-z", "--full-tree", commit]
    if paths:
        args += ["--", *paths]
    found = {}
    for entry in git(*args).stdout.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        _, kind, blob, size = meta.split()
        if kind == b"blob":
            found[os.fsdecode(path)] = (blob, int(size))
    return found


def check_size(path, size, allowed, commit=None):
    if size > LIMIT and size > allowed.get(path, 0):
        where = f" (коммит {commit[:7]})" if commit else ""
        fail(path, f"файл больше 5 МБ: {size / 1024 / 1024:.1f} МБ{where}")


def check_commits(base, allowed):
    """Every commit after base: a file over the limit that this commit added or made bigger."""
    log = git("rev-list", "--parents", f"{base}..HEAD").stdout.decode()
    count = 0
    for line in log.splitlines():
        commit, *parents = line.split()
        count += 1
        changed = None  # for a merge: only what differs from every parent
        for parent in parents:
            paths = set(names(git("diff-tree", "-r", "--no-renames", "--name-only", "-z",
                                  parent, commit).stdout))
            changed = paths if changed is None else changed & paths
        new = tree(commit)
        if changed is None:  # first commit of the history
            changed = set(new)
        big = sorted(p for p in changed if p in new and new[p][1] > LIMIT)
        if not big:
            continue
        before = [tree(parent, big) for parent in parents]
        for path in big:
            size = new[path][1]
            if any(path in old and old[path][1] >= size for old in before):
                continue  # not added and not grown
            check_size(path, size, allowed, commit)
    return count


def check_big_files():
    allowed = {}
    if os.path.isfile(ALLOWED):
        try:
            with open(ALLOWED, encoding="utf-8") as fh:
                allowed = {str(k): int(v) for k, v in json.load(fh).items()}
        except (ValueError, TypeError, AttributeError):
            fail(ALLOWED, "список исключений не читается: нужен объект {путь: размер в байтах}")
    base = find_base()
    if base:
        count = check_commits(base, allowed)
        return f"размеры: коммитов после {base[:7]}: {count}"
    for path, (_, size) in tree("HEAD").items():
        check_size(path, size, allowed)
    return "размеры: все файлы в HEAD (не с чем сравнить)"


def escape(text, prop=False):
    text = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def main():
    files = names(git("ls-files", "-z").stdout)
    check_contents(files)
    sizes = check_big_files()
    for path, line, message in errors:
        place = f"file={escape(path, True)}" + (f",line={line}" if line else "")
        shown = path.encode("utf-8", "backslashreplace").decode()
        print(f"::error {place}::{escape(f'{shown}: {message}')}")
    print(f"файлов: {len(files)}; {sizes}; ошибок: {len(errors)}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
