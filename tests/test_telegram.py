"""Tests for scripts/fetch_telegram.py and the Telegram part of search_config.

All pages in tests/fixtures are synthetic: invented channels and companies.
Run: python3 -m unittest discover -s tests
"""
import json
import sys
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_telegram as ft  # noqa: E402
import run_sources  # noqa: E402
import search_config  # noqa: E402
import tracker  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
JOBS = ("tg_example_product_jobs.html", "example_product_jobs")
VACANCIES = ("tg_example_pm_vacancies.html", "example_pm_vacancies")


def jobs_from(source: tuple[str, str], since: str = "2026-01-01", added: str = "") -> list[dict]:
    fixture, channel = source
    return ft.read_channel(channel, since, added, str(FIX / fixture))


class ParseTests(unittest.TestCase):
    def test_expected_titles(self):
        got = {(j["title"], j["company"]) for j in jobs_from(JOBS)}
        self.assertEqual(got, {
            ("Head of Product", "Example Foods"),
            ("Директор по продукту", "Пример Софт"),
            ("Senior Product Manager", "Example Pay"),
            ("Group Product Manager", "Example Travel"),  # two identical 🔹 lines give one candidate
            ("VP, Product", "Example Cloud"),
            ("Product Lead", "Пример Банк"),
        })

    def test_second_layout(self):
        js = jobs_from(VACANCIES)
        self.assertEqual(sorted(j["company"] for j in js),
                         ["Example Energy Group (Sample)", "Example Health", "Example Mobility"])
        for j in js:
            # only a LinkedIn short post and an invite link: falls back to the channel post
            self.assertTrue(j["url"].startswith("https://t.me/example_pm_vacancies/"))
        by = {j["company"]: j for j in js}
        self.assertEqual(by["Example Mobility"]["location"], "Lisbon, Portugal")
        self.assertEqual(by["Example Energy Group (Sample)"]["location"], "Madrid, Spain")  # format cut off

    def test_fields(self):
        foods = next(j for j in jobs_from(JOBS) if j["company"] == "Example Foods")
        self.assertEqual(foods["location"], "On-site (Berlin, Germany)")  # salary cut off
        self.assertEqual(foods["posted"], "2026-01-11")
        self.assertEqual(foods["source"], "Telegram: @example_product_jobs")
        self.assertEqual(foods["url"], "https://example.com/jobs/102")
        pay = next(j for j in jobs_from(JOBS) if j["company"] == "Example Pay")
        self.assertEqual(pay["url"], "https://www.linkedin.com/jobs/view/1000000106/")  # query string dropped

    def test_window(self):
        self.assertEqual(len(jobs_from(JOBS, since="2026-01-17")), 3)
        self.assertEqual(len(jobs_from(JOBS, since="2026-01-01", added="2026-01-17")), 3)
        self.assertEqual(jobs_from(JOBS, since="2026-02-01"), [])

    def test_channel_title(self):
        page = (FIX / JOBS[0]).read_text(encoding="utf-8")
        self.assertEqual(ft.channel_title(page), "Example Product Jobs")

    def test_no_body_text_in_output(self):
        for j in jobs_from(JOBS):
            self.assertEqual(set(j), {"title", "company", "location", "posted", "url", "source"})
            self.assertNotIn("|", "".join(j.values()))
            self.assertLessEqual(len(j["title"]), 120)

    def test_no_company_is_kept(self):
        post = {"num": 1, "id": "x/1", "dt": datetime(2026, 1, 15, tzinfo=timezone.utc),
                "text": "Head of Product\nRemote work.\n", "links": []}
        j = ft.post_to_jobs(post, "x")[0]
        self.assertEqual((j["company"], j["location"]), ("не указано", "Remote work"))

    def test_reply_quote_is_ignored(self):
        page = ('<div class="tgme_widget_message_wrap"><div data-post="x/7"><div class="tgme_widget_message_reply">'
                '<div class="tgme_widget_message_text js-message_reply_text">Product Analyst</div></div>'
                '<div class="tgme_widget_message_text js-message_text">Head of Product<br/>Acme<br/>Remote.</div>'
                '<time datetime="2026-01-15T10:00:00+00:00"></time></div></div>')
        post = ft.parse_posts(page)[0]
        self.assertTrue(post["text"].startswith("Head of Product"))

    def test_clean(self):
        self.assertEqual(ft.clean("a|b​\x07  c", 10), "a/b c")
        self.assertEqual(ft.clean_url("javascript:alert(1)"), "")

    def test_role_filter(self):
        for t in ("CPO", "Chief Product Officer", "Head of Product", "Head of Platform", "Product Director",
                  "Director of Product & Design", "Group Product Manager", "Sr. Product Manager", "Product Lead",
                  "Директор по продукту", "Продуктовый директор", "Руководитель продукта",
                  "Старший продакт-менеджер", "Ведущий менеджер по продукту"):
            self.assertTrue(ft.ROLE_RE.search(t), t)
        for t in ("Product Manager", "Junior Product Manager", "Product Owner", "Product Analyst",
                  "Product Marketing Manager", "Head of Product Marketing", "Product Designer",
                  "Senior Project Manager", "Директор по продуктовому маркетингу", "Менеджер по продукту", "CMO"):
            self.assertFalse(ft.ROLE_RE.search(t), t)

    def test_broken_page(self):
        with self.assertRaises(RuntimeError):
            ft.read_channel("x", "2026-01-01", "", str(FIX / "empty.html"))


class ConfigTests(unittest.TestCase):
    def test_normalize(self):
        name = "example_product_jobs"
        for raw in (f"@{name}", name, f"t.me/{name}", f"https://t.me/s/{name}", f"t.me/{name}/123", f"https://t.me/{name}?x=1"):
            self.assertEqual(search_config.normalize_channel(raw), name)
            self.assertEqual(ft.normalize_channel(raw), name)
        self.assertEqual(search_config.normalize_channel("t.me/+abc"), "")

    def test_added_is_canonical(self):
        base = {"searches": [{"keywords": "a", "location": "b", "tier": 1}]}
        r = search_config.validate({**base, "telegram_channels": [{"name": "foo_bar", "added": "20260115"}]})
        self.assertEqual(r["telegram_channels"][0]["added"], "2026-01-15")

    def test_validate(self):
        base = {"searches": [{"keywords": "a", "location": "b", "tier": 1}]}
        defaults = search_config.validate(base)["telegram_channels"]  # old file: defaults
        self.assertEqual(len(defaults), 2)
        self.assertFalse(any(c["enabled"] for c in defaults))  # the invented example channels are switched off
        ok = search_config.validate({**base, "telegram_channels": [{"name": "@Foo_bar", "added": "2026-01-15"}]})
        self.assertEqual(ok["telegram_channels"], [{"name": "Foo_bar", "enabled": True, "added": "2026-01-15"}])
        for bad in ([{"name": "ab"}], [{"name": "foo_bar"}, {"name": "FOO_BAR"}], [{"name": "foo_bar", "added": "x"}], "x"):
            with self.assertRaises(ValueError):
                search_config.validate({**base, "telegram_channels": bad})

    def test_repository_settings_are_valid(self):
        search_config.validate(json.loads(search_config.SEARCH_PATH.read_text(encoding="utf-8")))
        self.assertEqual(search_config.validate_rules(search_config.RULES_PATH.read_text(encoding="utf-8")), [])


class DedupeTests(unittest.TestCase):
    def test_same_vacancy_two_channels_once(self):
        a = {"title": "CPO", "company": "Example Labs", "location": "", "posted": "",
             "url": "https://t.me/example_product_jobs/1", "source": "Telegram: @example_product_jobs"}
        b = dict(a, url="https://t.me/example_pm_vacancies/9", source="Telegram: @example_pm_vacancies")
        self.assertEqual(len(tracker.dedupe_candidates([a, b])), 1)

    def test_unknown_company_not_a_key(self):
        a = {"title": "CPO", "company": "не указано", "url": "https://t.me/example_product_jobs/1"}
        b = dict(a, url="https://t.me/example_product_jobs/2")
        self.assertEqual(len(tracker.dedupe_candidates([a, b])), 2)


class HealthLabelTests(unittest.TestCase):
    def test_channel_failure_keeps_channel_name(self):
        ctx = mock.Mock()
        run_sources._per_source(ctx, {"sources_failed": ["Telegram: @example_product_jobs: HTTP 500: boom", "Jooble: no key"]}, "telegram")
        self.assertEqual([(c.args[0], c.args[2]) for c in ctx.health.fail.call_args_list],
                         [("Telegram: @example_product_jobs", "HTTP 500: boom"), ("Jooble", "no key")])


if __name__ == "__main__":
    unittest.main()
