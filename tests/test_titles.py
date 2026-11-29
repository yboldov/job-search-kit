"""Tests for the shared title filter (data/search.json «titles») and the mandatory companies list. No network."""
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
import ats_common  # noqa: E402
import fetch_mandatory_ats as mandatory  # noqa: E402
import search_config as sc  # noqa: E402
import tracker  # noqa: E402


def passes(title: str) -> bool:
    return sc.title_matches(title, sc.DEFAULT_TITLES, sc.DEFAULT_TITLE_STOP)


class TitleTests(unittest.TestCase):
    def test_example_roles_pass(self):
        for t in ("CPO", "Chief Product Officer", "Head of Product", "VP Product", "Vice President, Product",
                  "Product Director", "Director of Product", "Group Product Manager", "Product Lead",
                  "Senior Product Manager", "Sr. Product Manager (Payments)", "Principal Product Manager",
                  "Директор по продукту", "Продуктовый директор", "Руководитель продукта", "Старший продакт-менеджер"):
            with self.subTest(t):
                self.assertTrue(passes(t), t)

    def test_rejected(self):
        for t in ("Product Manager", "Junior Product Manager", "Product Owner", "Product Analyst",
                  "Product Marketing Manager", "Product Designer", "CMO", "Associate Product Manager",
                  "Junior Group Product Manager"):
            with self.subTest(t):
                self.assertFalse(passes(t), t)

    def test_two_roles_or_a_remark_in_one_title(self):
        for t in ("Group Product Manager / Product Owner", "Senior Product Manager (Growth)"):
            with self.subTest(t):
                self.assertTrue(passes(t), t)
        for t in ("Intern (Group Product Manager)", "Product Analyst / Product Owner"):
            with self.subTest(t):
                self.assertFalse(passes(t), t)

    def test_stars_cannot_freeze_a_run(self):
        started = time.monotonic()
        self.assertFalse(sc.title_matches("abc" + "x" * 60 + " ghi", ["abc" + "*" * 40 + " def", "abc*a*a*a*a*a*a*a*a* def"], []))
        self.assertLess(time.monotonic() - started, 1)
        for bad in ("abc** def", "a*bc def", "abc*a*"):
            with self.subTest(bad), self.assertRaises(ValueError):
                sc.validate({**sc.default_config(), "titles": [bad]})

    def test_list_from_the_site_is_used_by_every_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "search.json"
            cfg = sc.default_config()
            cfg["titles"], cfg["title_stop"] = ["Chief Vibes Officer"], []
            path.write_text(json.dumps(cfg), encoding="utf-8")
            self.assertTrue(sc.is_target_title("Chief Vibes Officer", path))
            self.assertFalse(sc.is_target_title("Head of Product", path))
        self.assertIs(ats_common.is_target_title, sc.is_target_title)
        self.assertIs(mandatory.is_target_title, sc.is_target_title)

    def test_validation(self):
        cfg = sc.default_config()
        for bad in (["*"], ["of"], ["a*"], []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sc.validate({**cfg, "titles": bad})
        old = {k: v for k, v in cfg.items() if k not in ("titles", "title_stop")}
        self.assertEqual(sc.validate(old)["titles"], sc.DEFAULT_TITLES)
        self.assertEqual(sc.validate({**cfg, "titles": ["", " CPO ", "CPO"], "title_stop": [""]})["titles"], ["CPO"])


class MandatoryTests(unittest.TestCase):
    def run_main(self, companies: list[dict]) -> dict:
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "companies.json"
            path.write_text(json.dumps(companies), encoding="utf-8")
            board = [{"title": "Head of Product", "location": "Germany", "posted": "", "url": "https://example.test/1"}]
            with mock.patch.object(mandatory, "COMPANIES", path), mock.patch.object(sys, "argv", ["x"]), \
                    mock.patch.dict(ats_common.ADAPTERS, {"lever": lambda slug: board}), \
                    mock.patch.object(mandatory, "fetch_linkedin_company", return_value=[]) as linkedin, \
                    mock.patch.object(mandatory.deadline, "sleep"), contextlib.redirect_stdout(buf):
                mandatory.main()
        self.linkedin = [c.args[:2] for c in linkedin.call_args_list]
        return json.loads(buf.getvalue())

    def test_list_comes_from_companies_json(self):
        out = self.run_main([{"name": "New Board", "must_check": True, "ats": "lever", "ats_slug": "n"},
                             {"name": "New Plain", "must_check": True, "ats": "none"},
                             {"name": "Revolut", "must_check": True}, {"name": "Google", "must_check": False}])
        got = {c["name"]: c["method"] for c in out["checked_companies"]}
        self.assertEqual(list(got), ["Revolut", "New Board", "New Plain"])
        self.assertEqual(got["New Board"], "Lever-api")
        self.assertEqual(got["New Plain"], "linkedin-fallback")
        self.assertEqual([j["company"] for j in out["jobs"]], ["New Board"])
        self.assertIn(("New Plain", "European Union"), self.linkedin)

    def test_every_example_company_has_a_method(self):
        companies = mandatory.mandatory_companies()
        custom = mandatory.custom_checks("2026-01-01", 86400)
        for c in companies:  # its own method, or a public job board
            with self.subTest(c["name"]):
                self.assertTrue(c["name"] in custom or (c.get("ats") in ats_common.ADAPTERS and c.get("ats_slug")))


class ClientOfTests(unittest.TestCase):
    def test_client_rows_are_added(self):
        saved: list = []
        with mock.patch.object(tracker, "load_json", return_value=[]), \
                mock.patch.object(tracker, "save_json", side_effect=lambda p, d: saved.extend(d)):
            out = tracker.add_companies([{"name": "Client of AMS", "country": "Германия"},
                                         {"name": "Acme (via Agency)", "country": "Испания"}])
        self.assertEqual(out["added"], ["Client of AMS", "Acme (via Agency)"])


if __name__ == "__main__":
    unittest.main()
