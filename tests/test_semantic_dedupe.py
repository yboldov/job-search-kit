"""Tests for marking possible duplicate vacancies by title meaning. The model is faked: no network."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import semantic  # noqa: E402
import tracker  # noqa: E402

# Fake vectors: titles that "mean the same" point the same way.
VEC = {
    "Director of Operations": [1.0, 0.0, 0.0],
    "Operations Director": [0.99, 0.1, 0.0],
    "Head of Technology Recruitment": [0.0, 1.0, 0.0],
    "Head of Business Recruitment": [0.0, 0.87, 0.49],
    "Chief People Officer": [0.0, 0.0, 1.0],
}


def fake_embed(texts):
    return [VEC[t] for t in texts]


def job(title, company="Acme", doc_id=None, **extra):
    return {"title": title, "company": company, "country": "Германия", "role": "cpo", "url": f"https://x.test/{title}-{company}",
            "source": "Test", "note": "Заметка. Резюме: PM.", "doc_id": doc_id or tracker.slugify(f"{company}-{title}"), **extra}


class DedupeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "jobs.json"
        self.addCleanup(self.tmp.cleanup)

    def run_add(self, existing, candidates, embed=fake_embed):
        self.path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(tracker, "JOBS_PATH", self.path), mock.patch.object(semantic, "embed", embed):
            result = tracker.validate_and_add_jobs(candidates)
        return result, json.loads(self.path.read_text(encoding="utf-8"))

    def old(self, title="Director of Operations", company="Acme"):
        return {**job(title, company, doc_id="old-1"), "status": "applied", "user_note": "моя заметка"}

    def test_d1_near_identical_title_is_marked(self):
        result, jobs = self.run_add([self.old()], [job("Operations Director")])
        new = jobs[-1]
        self.assertEqual(new["possible_duplicate_of"], "old-1")
        self.assertGreaterEqual(new["possible_duplicate_score"], 0.9)
        self.assertTrue(new["note"].startswith("Возможный дубль: Director of Operations. "))
        self.assertEqual(new["status"], "new")
        self.assertEqual(result["possible_duplicates"][0]["of"], "old-1")
        self.assertEqual(jobs[0], self.old())  # the older job is untouched

    def test_d2_different_roles_not_marked(self):
        result, jobs = self.run_add([self.old("Head of Technology Recruitment", "Globex")], [job("Head of Business Recruitment", "Globex")])
        self.assertEqual(len(jobs), 2)
        self.assertNotIn("possible_duplicate_of", jobs[-1])
        self.assertEqual(result["possible_duplicates"], [])

    def test_d3_model_unavailable_works_as_before(self):
        for bad in (lambda t: None, lambda t: (_ for _ in ()).throw(OSError("down"))):
            with self.subTest(bad=bad):
                try:
                    result, jobs = self.run_add([self.old()], [job("Operations Director")], embed=bad)
                except OSError:
                    self.fail("exception leaked")
                self.assertEqual(result["added_count"], 1)
                self.assertNotIn("possible_duplicate_of", jobs[-1])
                self.assertEqual(jobs[-1]["note"], "Заметка. Резюме: PM.")

    def test_embed_returns_none_on_any_failure(self):
        with mock.patch.dict("os.environ", {"JOB_SEARCH_EMBED_URL": "http://127.0.0.1:9/none"}):
            self.assertIsNone(semantic.embed(["a"]))
        with mock.patch("urllib.request.urlopen", side_effect=ValueError("bad")):
            self.assertIsNone(semantic.embed(["a"]))

    def test_same_batch_detected(self):
        result, jobs = self.run_add([], [job("Director of Operations", doc_id="a-1"), job("Operations Director", doc_id="a-2")])
        self.assertNotIn("possible_duplicate_of", jobs[0])
        self.assertEqual(jobs[1]["possible_duplicate_of"], "a-1")

    def test_other_company_and_unknown_company_skipped(self):
        unk = tracker.UNKNOWN_COMPANY
        _, jobs = self.run_add([self.old(company=unk)], [job("Operations Director", company=unk)])
        self.assertNotIn("possible_duplicate_of", jobs[-1])
        _, jobs = self.run_add([self.old(company="Acme")], [job("Operations Director", company="Other")])
        self.assertNotIn("possible_duplicate_of", jobs[-1])

    def test_company_name_variants_count_as_same(self):
        _, jobs = self.run_add([self.old(company="Acme Ltd")], [job("Operations Director", company="Acme")])
        self.assertEqual(jobs[-1]["possible_duplicate_of"], "old-1")

    def test_one_request_for_all_titles(self):
        calls = []
        def counting(texts):
            calls.append(texts)
            return fake_embed(texts)
        self.run_add([self.old()], [job("Operations Director"), job("Chief People Officer")], embed=counting)
        self.assertEqual(len(calls), 1)

    def test_possible_duplicates_command(self):
        jobs = [self.old(), job("Operations Director", doc_id="new-1"), job("Chief People Officer", doc_id="cpo")]
        self.path.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
        before = self.path.read_text(encoding="utf-8")
        with mock.patch.object(tracker, "JOBS_PATH", self.path), mock.patch.object(semantic, "embed", fake_embed):
            pairs = tracker.possible_duplicates()
        self.assertEqual(len(pairs), 1)
        self.assertEqual(set(pairs[0]["doc_ids"]), {"old-1", "new-1"})
        self.assertEqual(pairs[0]["company"], "Acme")
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)


class ModelServerTests(unittest.TestCase):
    """The model server address comes from JOB_SEARCH_EMBED_URL (off when unset); a failure means "not checked"."""

    REPLY = [{"index": 0, "embedding": [1.0, 0.0]}]

    def url_used(self, env):
        with mock.patch.dict("os.environ", env, clear=True), \
                mock.patch.object(semantic, "_post", return_value=self.REPLY) as post:
            self.assertEqual(semantic.embed(["a"]), [[1.0, 0.0]])
        return post.call_args.args[0]

    def test_off_without_address_and_override(self):
        with mock.patch.dict("os.environ", {}, clear=True), mock.patch.object(semantic, "_post") as post:
            self.assertIsNone(semantic.embed(["a"]))
        post.assert_not_called()
        self.assertEqual(self.url_used({"JOB_SEARCH_EMBED_URL": "http://x:1/v1/embeddings"}), "http://x:1/v1/embeddings")

    def test_server_down_is_one_attempt_and_none(self):
        import urllib.error
        for reason in (ConnectionRefusedError(111, "refused"), TimeoutError()):
            with self.subTest(reason=reason), mock.patch.dict("os.environ", {"JOB_SEARCH_EMBED_URL": "http://x:1/e"}), \
                    mock.patch.object(semantic, "_post", side_effect=urllib.error.URLError(reason)) as post:
                self.assertIsNone(semantic.embed(["a"]))
                self.assertEqual(post.call_count, 1)

    def test_result_says_whether_checked(self):
        t = DedupeTests("test_possible_duplicates_command")
        t.setUp()
        try:
            ok = t.run_add([t.old()], [job("Operations Director")])[0]
            down = t.run_add([t.old()], [job("Operations Director")], embed=lambda texts: None)[0]
        finally:
            t.doCleanups()
        self.assertTrue(ok["duplicates_checked"])
        self.assertFalse(down["duplicates_checked"])


if __name__ == "__main__":
    unittest.main()
