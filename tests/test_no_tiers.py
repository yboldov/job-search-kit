"""Tests: there are no tiers any more; page order and the score decide the priority. No network."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import build_tracker  # noqa: E402
import search_config  # noqa: E402


class NoTiers(unittest.TestCase):
    def test_old_tier_is_dropped_and_not_required(self):
        cfg = search_config.validate({"searches": [
            {"keywords": "PM", "location": "Spain", "tier": 2},
            {"keywords": "PO", "location": "Germany"},
        ]})
        self.assertEqual([s["location"] for s in cfg["searches"]], ["Spain", "Germany"])  # order kept
        self.assertTrue(all("tier" not in s for s in cfg["searches"]))

    def test_rules_do_not_need_the_word_tier(self):
        text = (ROOT / "data" / "rules.md").read_text(encoding="utf-8")
        self.assertEqual(search_config.validate_rules(text), [])
        self.assertNotIn("tier", search_config.REQUIRED_WORDS)

    def test_tracker_sorts_by_score_after_mandatory(self):
        jobs = [
            {"title": "a", "note": "", "assessment": {"score": 60}},
            {"title": "b", "note": "", "assessment": {"score": 90}},
            {"title": "c", "note": ""},
            {"title": "d", "note": "★ обязательная компания", "assessment": {"score": 10}},
        ]
        self.assertEqual([j["title"] for j in build_tracker.sort_jobs(jobs)], ["d", "b", "a", "c"])
        md = build_tracker.build_markdown(jobs, [])
        self.assertIn("## Вакансии (4)", md)
        self.assertNotIn("Tier", md)


if __name__ == "__main__":
    unittest.main()
