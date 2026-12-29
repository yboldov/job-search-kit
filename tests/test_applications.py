"""Tests: what happens after applying (stage, channel, resume, interview) and jobs added by hand."""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "web"))
import server  # noqa: E402
import tracker  # noqa: E402

T = "2026-12-23T10:00:00Z"


def applied(**extra) -> dict:
    job = {"doc_id": "a", "title": "Head of Product", "company": "Acme Ltd", "role": "head_product", "status": "new", "note": "x. Резюме: «Lead».", **extra}
    tracker.apply_status(job, "applied", T)
    return job


class StageTests(unittest.TestCase):
    def test_applying_starts_the_history(self):
        job = applied()
        self.assertEqual((job["stage"], job["channel"], job["resume_sent"], len(job["stage_log"])), ("sent", "applied", "LEAD", 1))

    def test_mistaken_click_leaves_no_trace_but_answers_stay(self):
        job = applied()
        tracker.apply_status(job, "new", T)
        self.assertFalse(set(tracker.APPLICATION_KEYS) & set(job))
        job = applied()
        tracker.update_application(job, {"stage": "interview"}, T)
        tracker.apply_status(job, "rejected", T)
        tracker.apply_status(job, "applied", T)
        self.assertEqual(job["stage"], "interview")

    def test_interview_date_moves_the_stage(self):
        job = applied()
        tracker.update_application(job, {"interview_at": "2026-12-24T15:00"}, T)
        self.assertEqual((job["stage"], job["interview_at"]), ("interview", "2026-12-24T15:00"))
        tracker.update_application(job, {"interview_at": None}, T)
        self.assertNotIn("interview_at", job)

    def test_old_application_without_a_stage(self):
        job = {"doc_id": "a", "status": "applied"}
        tracker.update_application(job, {"stage": "declined"}, T)
        self.assertEqual(job["stage"], "declined")
        self.assertFalse(tracker.was_answered(job))

    def test_auto_never_goes_back(self):
        job = applied()
        tracker.update_application(job, {"stage": "interview"}, T)
        for stage in ("sent", "replied"):
            with self.assertRaises(ValueError):
                tracker.update_application(job, {"stage": stage}, T, "auto")
        tracker.update_application(job, {"stage": "declined"}, T, "auto")
        with self.assertRaises(ValueError):
            tracker.update_application(job, {"stage": "offer"}, T, "auto")
        self.assertTrue(tracker.was_answered(job))
        tracker.update_application(job, {"stage": "sent"}, T)  # by hand anything goes

    def test_bad_values(self):
        for bad in ({}, {"stage": "x"}, {"channel": "x"}, {"resume_sent": "x"}, {"interview_at": "tomorrow"}, {"interview_at": "2026-13-40T10:00"}, {"status": "new"}):
            with self.subTest(bad), self.assertRaises(ValueError):
                tracker.update_application(applied(), bad, T)
        with self.assertRaises(ValueError):
            tracker.update_application({"status": "new"}, {"stage": "sent"}, T)

    def test_find_by_company(self):
        jobs = [applied(), {**applied(), "doc_id": "b", "company": "Two"}, {**applied(), "doc_id": "c", "company": "Two"}]
        with mock.patch.object(tracker, "load_json", return_value=jobs):
            self.assertEqual(tracker.find_application("ACME")["doc_id"], "a")
            for name in ("Two", "None", ""):
                with self.assertRaises(ValueError):
                    tracker.find_application(name)

    def test_summary_for_the_agent(self):
        job = applied()
        tracker.update_application(job, {"stage": "replied"}, T)
        with mock.patch.object(tracker, "load_json", return_value=[job]):
            self.assertIn("Applied: 1, the employer answered: 1", tracker.rejections_summary())

    def test_verdict_follows_the_score(self):
        for score, verdict in ((80, "apply"), (79, "caution"), (50, "caution"), (49, "skip")):
            self.assertEqual(tracker.validate_assessment({"score": score, "verdict": "apply", "summary": "s"})["verdict"], verdict)


class ServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.path = Path(tmp.name) / "jobs.json"
        self.path.write_text(json.dumps([applied()]), encoding="utf-8")
        patch = mock.patch.object(server, "JOBS_PATH", self.path)
        patch.start()
        log = mock.patch.object(server.TrackerHandler, "log_message")
        log.start()
        srv = server.ReusableThreadingHTTPServer(("127.0.0.1", 0), server.TrackerHandler)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.base = f"http://127.0.0.1:{srv.server_address[1]}"
        for fn in (tmp.cleanup, patch.stop, log.stop, srv.server_close, srv.shutdown):
            self.addCleanup(fn)

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def test_stage_is_saved(self):
        self.assertEqual(self.post("/api/jobs/a/application", {"stage": "replied", "channel": "referral"})[0], 200)
        job = json.loads(self.path.read_text(encoding="utf-8"))[0]
        self.assertEqual((job["stage"], job["channel"]), ("replied", "referral"))
        self.assertEqual(self.post("/api/jobs/a/application", {"stage": "x"})[0], 400)
        self.assertEqual(self.post("/api/jobs/zz/application", {"stage": "sent"})[0], 404)

    def test_add_by_hand(self):
        new = {"title": "CPO", "company": "New Co", "role": "cpo", "channel": "recruiter"}
        code, job = self.post("/api/jobs", new)
        self.assertEqual((code, job["status"], job["stage"], job["source"]), (201, "applied", "replied", tracker.MANUAL_SOURCE))
        self.assertEqual(self.post("/api/jobs", new)[0], 400)  # already there
        for bad in ({}, {**new, "company": "B", "role": "x"}, {**new, "company": "B", "url": "javascript:1"}, {**new, "company": "B", "interview_at": "x"}):
            self.assertEqual(self.post("/api/jobs", bad)[0], 400, bad)
        self.assertEqual(len(json.loads(self.path.read_text(encoding="utf-8"))), 2)


if __name__ == "__main__":
    unittest.main()
