"""Tests: title groups and places are separate lists; worldwide keeps the API quota. No network."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import fetch_api_jobs  # noqa: E402
import strip_geo_note  # noqa: E402
import search_config  # noqa: E402

BASE = {"search_titles": [{"keywords": "PM"}, {"keywords": "PO", "enabled": False}],
        "places": [{"location": "Spain"}, {"location": "Germany", "enabled": False}]}


class Places(unittest.TestCase):
    def test_product_of_titles_and_places(self):
        rows = search_config.validate(BASE)["searches"]
        self.assertEqual([(r["keywords"], r["location"], r["enabled"]) for r in rows],
                         [("PM", "Spain", True), ("PO", "Spain", False), ("PM", "Germany", False), ("PO", "Germany", False)])

    def test_worldwide_first_and_places_only_on_linkedin(self):
        rows = search_config.validate({**BASE, "worldwide": True})["searches"]
        self.assertEqual((rows[0]["location"], rows[0]["where"]), ("Worldwide", "both"))
        self.assertTrue(all(r["where"] == "linkedin" for r in rows if r["location"] != "Worldwide"))

    def test_worldwide_off_keeps_where(self):
        rows = search_config.validate(BASE)["searches"]
        self.assertTrue(all(r["where"] == "both" for r in rows))

    def test_old_file_is_split(self):
        cfg = search_config.validate({"searches": [{"keywords": "PM", "location": "Spain"}, {"keywords": "PO", "location": "Spain"}]})
        self.assertEqual(([g["keywords"] for g in cfg["search_titles"]], [p["location"] for p in cfg["places"]], cfg["worldwide"]),
                         (["PM", "PO"], ["Spain"], False))

    def test_too_many_searches(self):
        big = {"search_titles": [{"keywords": f"t{i}"} for i in range(10)], "places": [{"location": f"p{i}"} for i in range(10)]}
        with self.assertRaises(ValueError):
            search_config.validate(big)

    def test_worldwide_has_no_place_in_the_query(self):
        self.assertEqual(fetch_api_jobs.place_text("Worldwide"), "")
        self.assertEqual(fetch_api_jobs.place_text("Spain"), "Spain")

    def test_default_config_is_valid(self):
        cfg = search_config.default_config()
        self.assertEqual(search_config.validate(cfg)["searches"], cfg["searches"])

    def test_old_geo_note_is_stripped(self):
        self.assertEqual(strip_geo_note.strip_note("★ обязательная компания Вне основных географий: Казахстан. Руководство подбором."),
                         "★ обязательная компания Руководство подбором.")
        self.assertEqual(strip_geo_note.strip_note("Без пометки."), "Без пометки.")


if __name__ == "__main__":
    unittest.main()
