"""Semantic closeness of vacancy titles via the local embedding model (stdlib only).

Optional: the check works only when `JOB_SEARCH_EMBED_URL` points at an OpenAI-compatible embeddings endpoint
(for example a local llama.cpp server). Every function degrades quietly: with no address or an unreachable model,
embed() returns None and find_similar() finds nothing, so the daily run works exactly as without this module.
"""

from __future__ import annotations

import json
import math
import os
import urllib.request
from typing import Any

DEFAULT_THRESHOLD = 0.90  # measured on the real base, see docs/features/semantic-dedupe.md
MODEL = os.environ.get("JOB_SEARCH_EMBED_MODEL", "embeddinggemma-300m-qat-q8_0")
PREFIX = "task: sentence similarity | query: "
TIMEOUT = 20  # local endpoint, the model stays loaded
BATCH = 64
UNKNOWN_COMPANY = "не указано"


def threshold() -> float:
    try:
        return float(os.environ.get("JOB_SEARCH_DUP_THRESHOLD", DEFAULT_THRESHOLD))
    except ValueError:
        return DEFAULT_THRESHOLD


def _post(url: str, body: bytes) -> Any:
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))["data"]


def embed(texts: list[str]) -> list[list[float]] | None:
    """Vectors in input order (requests of up to BATCH texts), or None on ANY failure."""
    if not texts:
        return []
    try:
        url = os.environ.get("JOB_SEARCH_EMBED_URL", "").strip()
        if not url:
            return None
        out: list[list[float]] = []
        for start in range(0, len(texts), BATCH):
            part = texts[start:start + BATCH]
            body = json.dumps({"model": MODEL, "input": [PREFIX + t for t in part]}).encode()
            data = _post(url, body)
            vectors: list[Any] = [None] * len(part)
            for row in data:
                idx = int(row["index"])
                if not 0 <= idx < len(part):
                    return None
                vectors[idx] = [float(x) for x in row["embedding"]]
            if any(not v for v in vectors):
                return None
            out.extend(vectors)
        if len({len(v) for v in out}) != 1:
            return None
        return out
    except Exception:
        return None


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _same_company(a: str, b: str) -> bool:
    import tracker  # late: tracker imports this module

    if not a or not b or a == UNKNOWN_COMPANY or b == UNKNOWN_COMPANY:
        return False
    ka = tracker.company_key(a)
    return bool(ka) and ka == tracker.company_key(b)


class Vectors:
    """Title -> vector cache. After one failure the model is not asked again (no repeated timeouts)."""

    def __init__(self) -> None:
        self.cache: dict[str, list[float]] = {}
        self.failed = False

    def warm(self, titles: list[str]) -> None:
        """Embed all titles not yet known in ONE request."""
        todo = list(dict.fromkeys(t for t in titles if t and t not in self.cache))
        if not todo or self.failed:
            return
        try:
            vectors = embed(todo)
        except Exception:
            vectors = None
        if vectors is None or len(vectors) != len(todo):
            self.failed = True
            return
        self.cache.update(zip(todo, vectors))

    def get(self, title: str) -> list[float] | None:
        self.warm([title])
        return self.cache.get(title)


def find_similar(
    title: str,
    company: str,
    existing_jobs: list[dict[str, Any]],
    threshold_value: float | None = None,
    vectors: Vectors | None = None,
) -> dict[str, Any] | None:
    """Best job of the same company whose title is close enough: {"job", "score"}, or None."""
    limit = threshold() if threshold_value is None else threshold_value
    same = [j for j in existing_jobs if j.get("title") and _same_company(company, j.get("company", ""))]
    if not same or not title:
        return None
    vec = vectors or Vectors()
    vec.warm([title] + [j["title"] for j in same])
    mine = vec.cache.get(title)
    if mine is None:
        return None
    scored = [(cosine(mine, vec.cache[j["title"]]), j) for j in same if j["title"] in vec.cache]
    if not scored:
        return None
    score, job = max(scored, key=lambda p: p[0])
    return {"job": job, "score": score} if score >= limit else None
