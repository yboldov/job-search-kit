"""Tests for the time budget of the daily run (scripts/run_sources.py, scripts/deadline.py). No network."""
import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import deadline  # noqa: E402
import fetch_mandatory_ats  # noqa: E402
import run_sources as rs  # noqa: E402


def script(seconds: float, name: str) -> list[str]:
    job = {"title": "Head of Product", "company": name, "location": "Germany", "url": f"https://example.test/{name}"}
    return [sys.executable, "-c", f"import time; time.sleep({seconds}); print({json.dumps(json.dumps({'jobs': [job]}))})"]


def fake(sid: str, seconds: float, lane: str = "", cap: float = 60, done: list | None = None) -> dict:
    def fn(ctx):
        jobs = ctx.run(script(seconds, sid), budget=False)["jobs"]
        if done is not None:
            done.append(sid)
        return [rs.norm(j) for j in jobs]
    return {"id": sid, "group": "x", "label": sid, "toggle": True, "fn": fn, "lane": lane or sid, "cap": cap}


class CollectTests(unittest.TestCase):
    def collect(self, collectors: list[dict], budget: float) -> tuple[dict, list, dict]:
        with tempfile.TemporaryDirectory() as tmp:
            health, cand = Path(tmp) / "health.json", Path(tmp) / "cand.json"
            with mock.patch.object(rs, "COLLECTORS", collectors), mock.patch.object(rs, "HEALTH_PATH", health), \
                    mock.patch.object(rs, "CANDIDATES_PATH", cand), mock.patch.object(rs, "MIN_SECONDS", 0.5), \
                    mock.patch.object(rs.daily_report, "STATE_PATH", Path(tmp) / "state.json"), \
                    mock.patch.object(rs.daily_report, "PREFILTER_LOG", Path(tmp) / "prefilter.jsonl"):
                out = rs.collect(None, budget)
            return out, json.loads(cand.read_text()), json.loads(health.read_text())

    def test_slow_source_does_not_lose_the_others(self):
        started = time.monotonic()
        out, cand, health = self.collect([fake("slow", 30), fake("a", 1), fake("b", 1)], 3)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual({j["company"] for j in cand}, {"a", "b"})
        self.assertEqual(sorted(out["sources_checked"]), ["a", "b"])
        self.assertTrue(out["sources_failed"][0].startswith("slow: timeout"), out["sources_failed"])
        self.assertEqual(health["slow"]["fails_in_row"], 1)
        self.assertIn("seconds", health["a"])
        self.assertEqual(set(out["info"]["seconds"]), {"slow", "a", "b", "total"})

    def test_parallel_lanes_and_order_inside_a_lane(self):
        done: list[str] = []
        items = [fake("second", 1, "li", 50, done), fake("first", 1, "li", 40, done), fake("other", 2, done=done)]
        out, cand, _ = self.collect(items, 20)
        self.assertLess(done.index("first"), done.index("second"))
        self.assertLess(out["info"]["seconds"]["total"], 3.5)  # 4 s of work, two lanes at once
        self.assertEqual(len(cand), 3)

    def test_nothing_starts_after_the_budget(self):
        out, _, _ = self.collect([fake("a", 5, "l", 10), fake("b", 1, "l", 20)], 1)
        self.assertEqual(len(out["sources_failed"]), 2)
        self.assertIn("не запущен", out["sources_failed"][1])


class DeadlineTests(unittest.TestCase):
    def tearDown(self):
        deadline.start(0)

    def test_without_budget_nothing_changes(self):
        deadline.start(0)
        self.assertFalse(deadline.expired())
        self.assertEqual(deadline.timeout(15), 15)

    def test_budget_cuts_timeouts(self):
        deadline.start(5)
        self.assertLessEqual(deadline.timeout(90), 5)
        self.assertTrue(deadline.expired(10))

    def test_mandatory_reports_companies_it_did_not_reach(self):
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["x", "--budget", "0.01"]), \
                mock.patch.object(fetch_mandatory_ats, "http_get", side_effect=AssertionError("network")), \
                contextlib.redirect_stdout(buf):
            fetch_mandatory_ats.main()
        checked = json.loads(buf.getvalue())["checked_companies"]
        self.assertEqual(len(checked), len(fetch_mandatory_ats.mandatory_companies()))
        self.assertTrue(all(c["status"] == "failed" and "не успели" in c["error"] for c in checked))

    def test_nvidia_keeps_jobs_found_before_the_budget_ended(self):
        job = {"title": "Product Director", "company": "NVIDIA", "location": "Poland", "url": "https://example.test/n", "posted": ""}
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["x"]), mock.patch.object(fetch_mandatory_ats, "http_get", return_value="{}"), \
                mock.patch.object(fetch_mandatory_ats, "check_nvidia", side_effect=fetch_mandatory_ats.OutOfTime([job])), \
                mock.patch.object(deadline, "sleep"), contextlib.redirect_stdout(buf):
            fetch_mandatory_ats.main()
        out = json.loads(buf.getvalue())
        nvidia = next(c for c in out["checked_companies"] if c["name"] == "NVIDIA")
        self.assertEqual((nvidia["status"], nvidia["found_count"]), ("failed", 1))
        self.assertIn(job, out["jobs"])


if __name__ == "__main__":
    unittest.main()
