"""Tests: status changes from the CLI and the site follow one rule set; no automatic follow-up date."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import tracker  # noqa: E402


class ApplyStatusTest(unittest.TestCase):
    def test_applied_sets_no_follow_up(self):
        job = {"doc_id": "a", "status": "new"}
        tracker.apply_status(job, "applied", "2026-12-04T10:00:00Z")
        self.assertEqual(job["status"], "applied")
        self.assertEqual(job["status_changed"], "2026-12-04T10:00:00Z")
        self.assertNotIn("follow_up", job)

    def test_old_auto_follow_up_dropped(self):
        job = {"doc_id": "a", "status": "applied", "follow_up": "2026-12-10", "follow_up_auto": True}
        tracker.apply_status(job, "applied", "t")
        self.assertNotIn("follow_up", job)
        self.assertNotIn("follow_up_auto", job)

    def test_manual_follow_up_kept(self):
        job = {"doc_id": "a", "follow_up": "2026-12-10", "follow_up_auto": False}
        tracker.apply_status(job, "rejected", "t")
        self.assertEqual(job["follow_up"], "2026-12-10")

    def test_bad_status(self):
        with self.assertRaises(ValueError):
            tracker.apply_status({}, "done", "t")


class SetStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "jobs.json"
        self.path.write_text(json.dumps([{"doc_id": "x1", "status": "new"}, {"doc_id": "x2"}]), encoding="utf-8")
        patcher = mock.patch.object(tracker, "JOBS_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_writes_file(self):
        job = tracker.set_status("x2", "applied")
        self.assertEqual(job["status"], "applied")
        self.assertTrue(job["status_changed"].endswith("Z"))
        saved = {j["doc_id"]: j for j in json.loads(self.path.read_text(encoding="utf-8"))}
        self.assertEqual(saved["x2"]["status"], "applied")
        self.assertNotIn("follow_up", saved["x2"])
        self.assertEqual(saved["x1"]["status"], "new")

    def test_unknown_doc_id(self):
        with self.assertRaises(ValueError):
            tracker.set_status("nope", "applied")


class SiteUsesSameRulesTest(unittest.TestCase):
    def test_server_statuses_and_no_auto_date(self):
        sys.path.insert(0, str(ROOT / "web"))
        import server  # noqa: E402
        self.assertEqual(server.ALLOWED_STATUSES, tracker.ALLOWED_STATUSES)
        self.assertFalse(hasattr(server, "FOLLOW_UP_DAYS"))


if __name__ == "__main__":
    unittest.main()
