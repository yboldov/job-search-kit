"""Tests: the limits, the mandatory query and the mandatory companies edited on the site. No network."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
import urllib.parse
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "web"))
import deadline  # noqa: E402
import detect_ats  # noqa: E402
import fetch_api_jobs as api  # noqa: E402
import fetch_company_ats  # noqa: E402
import fetch_linkedin_guest as guest  # noqa: E402
import fetch_mandatory_ats as mandatory  # noqa: E402
import search_config  # noqa: E402
import server  # noqa: E402
import tracker  # noqa: E402

BASE = {"searches": [{"keywords": "a", "location": "b"}]}
NEW_QUERY = search_config.DEFAULT_MANDATORY_QUERY
# built-in LinkedIn places of the companies with their own check (Workday blocked: NVIDIA goes to LinkedIn too)
PLACES = {
    "Google": ["European Union"], "NVIDIA": ["European Union", "United Kingdom", "Switzerland"],
    "Revolut": ["European Union", "United Kingdom"],
}


def config(**limits) -> dict:
    cfg = search_config.default_config()
    cfg["limits"].update(limits)
    return cfg


def companies_file() -> list[dict]:
    return json.loads((ROOT / "data" / "companies.json").read_text(encoding="utf-8"))


class ConfigTests(unittest.TestCase):
    def test_old_file_gets_the_defaults(self):
        cfg = search_config.validate(BASE)
        self.assertEqual(cfg["limits"], {"serpapi_queries": 8, "jsearch_reserve": 4, "linkedin_pages": 1,
                                         "web_searches": 10, "window_days": 2})
        self.assertEqual(cfg["mandatory_query"], NEW_QUERY)
        self.assertEqual(search_config.validate({**BASE, "limits": {"window_days": 5}})["limits"]["serpapi_queries"], 8)

    def test_limit_ranges(self):
        for key, low, high in (("serpapi_queries", 0, 9), ("jsearch_reserve", 0, 6), ("linkedin_pages", 1, 3),
                               ("web_searches", 0, 20), ("window_days", 1, 14)):
            for good in (low, high):
                self.assertEqual(search_config.validate({**BASE, "limits": {key: good}})["limits"][key], good)
            for bad in (low - 1, high + 1, None, "3", 1.5, True):
                with self.assertRaises(ValueError, msg=f"{key}={bad!r}"):
                    search_config.validate({**BASE, "limits": {key: bad}})
        with self.assertRaises(ValueError):
            search_config.validate({**BASE, "limits": []})

    def test_mandatory_query(self):
        for good in ('PM OR (CPO AND "Ops (EU)")', "  PM  ", "x" * 300):
            self.assertEqual(search_config.validate({**BASE, "mandatory_query": good})["mandatory_query"], good.strip())
        for bad in ("", "  ", "x" * 301, "PM\nCOO", "PM\x00", "(PM", "PM)", ")PM(", '"PM', 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                search_config.validate({**BASE, "mandatory_query": bad})


class ApiLimitTests(unittest.TestCase):
    def calls(self, cfg: dict, *argv: str, keys: tuple = ("SERPAPI_KEY", "JSEARCH_KEY", "JOOBLE_KEY", "CAREERJET_KEY")) -> dict:
        cfg["searches"] = [{"keywords": f"Head of Product {i}", "location": "Germany", "enabled": True, "where": "both"}
                           for i in range(15)]
        calls: dict[str, int] = {}

        def fake(name):
            def fn(*_a, **_k):
                calls[name] = calls.get(name, 0) + 1
                return []
            return fn
        with mock.patch.object(search_config, "load", return_value=cfg), \
                mock.patch.object(api, "load_keys", return_value={k: "k" for k in keys}), \
                mock.patch.object(api, "serpapi", fake("SerpApi")), mock.patch.object(api, "jsearch", fake("JSearch")), \
                mock.patch.object(api, "careerjet", fake("Careerjet")), mock.patch.object(api, "jooble", fake("Jooble")), \
                mock.patch.object(sys, "argv", ["x", *argv]), contextlib.redirect_stdout(io.StringIO()):
            api.main()
        return calls

    def test_limits_are_the_defaults(self):
        got = self.calls(config(serpapi_queries=3, jsearch_reserve=1))
        self.assertEqual(got, {"SerpApi": 3, "JSearch": 1, "Careerjet": 15, "Jooble": 15})

    def test_command_line_wins(self):
        got = self.calls(config(serpapi_queries=3, jsearch_reserve=1), "--max-queries", "5", "--max-reserve", "2")
        self.assertEqual((got["SerpApi"], got["JSearch"]), (5, 2))

    def test_zero_searches(self):
        for argv in ((), ("--all",)):
            self.assertEqual(self.calls(config(serpapi_queries=0), *argv), {"Careerjet": 15, "Jooble": 15})
        got = self.calls(config(serpapi_queries=0), keys=("JSEARCH_KEY", "JOOBLE_KEY", "CAREERJET_KEY"))
        self.assertNotIn("JSearch", got)


def card(job_id: int, title: str = "Head of Product", company: str = "Acme", location: str = "Germany") -> str:
    return (f'<li><a href="https://www.linkedin.com/jobs/view/x-{job_id}">x</a>'
            f'<h3 class="base-search-card__title">{title}</h3>'
            f'<h4 class="base-search-card__subtitle"><a href="#">{company}</a></h4>'
            f'<span class="job-search-card__location">{location}</span></li>')


class LinkedInPagesTests(unittest.TestCase):
    def tearDown(self):
        deadline.start(0)

    def run_guest(self, pages: int, fetch, *argv: str) -> dict:
        buf = io.StringIO()
        with mock.patch.object(search_config, "load", return_value=config(linkedin_pages=pages)), \
                mock.patch.object(guest, "QUERIES", [("PM", "Germany"), ("PO", "Spain")]), \
                mock.patch.object(guest, "fetch_page", side_effect=fetch), mock.patch.object(deadline, "sleep"), \
                mock.patch.object(sys, "argv", ["x", *argv]), contextlib.redirect_stdout(buf):
            guest.main()
        return json.loads(buf.getvalue())

    def test_pages_and_empty_page_stops(self):
        asked = []

        def fetch(kw, loc, seconds, start=0):
            asked.append((kw, start))
            return "" if kw == "PO" and start else card(len(asked))
        out = self.run_guest(3, fetch)
        self.assertEqual(asked, [("PM", 0), ("PM", 25), ("PM", 50), ("PO", 0), ("PO", 25)])
        self.assertEqual(out["count"], 4)

    def test_one_page_by_default(self):
        asked = []
        self.run_guest(1, lambda kw, loc, seconds, start=0: asked.append(start) or card(len(asked)))
        self.assertEqual(asked, [0, 0])

    def test_failure_on_page_two_keeps_page_one(self):
        def fetch(kw, loc, seconds, start=0):
            if start:
                raise RuntimeError("HTTP 429")
            return card(1 if kw == "PM" else 2)
        out = self.run_guest(2, fetch)
        self.assertEqual((out["count"], out["errors"], len(out["page_errors"])), (2, [], 2))

    def test_no_next_page_after_the_budget(self):
        asked = []

        def fetch(kw, loc, seconds, start=0):
            asked.append(start)
            deadline.start(0.001)  # the budget is used up
            return card(1)
        out = self.run_guest(3, fetch)
        self.assertEqual((asked, out["count"], out["skipped"]), ([0], 1, 1))

    def test_start_is_in_the_url(self):
        with mock.patch.object(guest.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b""
            guest.fetch_page("PM", "Germany", 100, 50)
        self.assertIn("start=50", urlopen.call_args[0][0].full_url)


class WindowTests(unittest.TestCase):
    def window(self, cfg: dict, runs: list) -> str:
        files = {tracker.RUNS_PATH: runs, tracker.COMPANIES_PATH: []}
        with mock.patch.object(search_config, "load", return_value=cfg), \
                mock.patch.object(tracker, "load_json", side_effect=lambda p: files[p]):
            return tracker.compute_window(date(2026, 11, 29))["default_since"]

    def test_window_days(self):
        runs = [{"date": "2026-11-28"}]
        self.assertEqual(self.window(config(), runs), "2026-11-26")
        self.assertEqual(self.window(config(window_days=7), runs), "2026-11-21")
        self.assertEqual(self.window(config(window_days=7), []), "2026-10-30")  # the first run: 30 days

    def test_search_notes_print_the_web_budget(self):
        for n, line in ((10, "web_searches_budget: 10"), (0, "web_searches_budget: 0 (skip web search")):
            with mock.patch.object(search_config, "load", return_value=config(web_searches=n)):
                self.assertIn(line, tracker.search_notes())


class MandatoryTests(unittest.TestCase):
    def tearDown(self):
        deadline.start(0)

    def run_main(self, companies: list, cfg: dict | None = None, workday: dict | None = None) -> tuple[list, dict]:
        """The whole script with every request mocked: returns the LinkedIn (company, place) pairs and the output."""
        asked: list[tuple[str, str]] = []

        def linkedin(company, place, seconds):
            asked.append((company, place))
            return []

        def post(url, payload, timeout=15):
            if workday is None:
                raise RuntimeError("blocked")
            return workday
        buf = io.StringIO()
        with mock.patch.object(mandatory, "mandatory_companies", return_value=companies), \
                mock.patch.object(mandatory, "fetch_linkedin_company", side_effect=linkedin), \
                mock.patch.object(mandatory, "http_get", return_value="{}"), \
                mock.patch.object(mandatory, "http_post_json", side_effect=post), mock.patch.object(deadline, "sleep"), \
                mock.patch.object(sys, "argv", ["x", "--since", "2026-11-26"]), contextlib.redirect_stdout(buf):
            mandatory.main()
        return asked, json.loads(buf.getvalue())

    def expected(self, places: dict) -> list:
        return sorted((name, p) for name, ps in places.items() for p in ps)

    def test_example_file_uses_the_built_in_places(self):
        rows = [c for c in companies_file() if c.get("must_check") and c["name"] in PLACES]
        self.assertEqual({c["name"] for c in rows}, set(PLACES))
        asked, _ = self.run_main(rows)
        self.assertEqual(sorted(asked), self.expected(PLACES))

    def test_places_come_from_the_data(self):
        places = {name: [f"{name} city"] for name in PLACES}
        companies = [{"name": n, "search_places": p, "must_check": True} for n, p in places.items()]
        companies += [{"name": "Own Places", "search_places": ["Qatar"], "must_check": True},
                      {"name": "No Places", "search_places": [], "must_check": True}]
        asked, _ = self.run_main(companies)
        self.assertEqual(sorted(asked), self.expected({**places, "Own Places": ["Qatar"],
                                                       "No Places": ["European Union"]}))

    def test_empty_places_of_a_known_company_mean_its_usual_ones(self):
        asked, _ = self.run_main([{"name": n, "must_check": True} for n in PLACES])
        self.assertEqual(sorted(asked), self.expected(PLACES))

    def test_query_from_the_settings(self):
        seen = []

        def get(url, *a, **k):
            seen.append(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["keywords"][0])
            return card(1, location="Germany") + card(2, location="Austin, TX")
        cfg = {**config(), "mandatory_query": 'CPO OR "Chief of Staff"'}
        with mock.patch.object(search_config, "load", return_value=cfg), mock.patch.object(mandatory, "http_get", side_effect=get), \
                mock.patch.object(mandatory, "is_target_title", return_value=True):
            jobs = mandatory.fetch_linkedin_company("Acme", "Germany", 100)
        self.assertEqual(seen, ['"Acme" (CPO OR "Chief of Staff")'])
        self.assertEqual([j["location"] for j in jobs], ["Germany"])  # the excluded places stay excluded

    def nvidia(self, places: list, max_age: int, jobs: list[tuple[str, str]]) -> list[str]:
        data = {"jobPostings": [{"externalPath": f"/{i}", "title": "Head of Product", "locationsText": loc, "postedOn": posted}
                                for i, (loc, posted) in enumerate(jobs)]}
        with mock.patch.object(mandatory, "http_post_json", return_value=data), mock.patch.object(deadline, "sleep"), \
                mock.patch.object(mandatory, "is_target_title", return_value=True):
            return [j["location"] for j in mandatory.check_nvidia("2026-11-26", places, max_age)]

    def test_nvidia_country_filter(self):
        jobs = [(loc, "Posted Today") for loc in
                ("Poland, Warsaw", "UK, Remote", "Ukraine, Kyiv", "Israel, Tel Aviv", "US, CA, Santa Clara")]
        self.assertEqual(self.nvidia(["European Union"], 4, jobs), ["Poland, Warsaw"])
        self.assertEqual(self.nvidia(["uk", "Tel Aviv, Israel"], 4, jobs), ["UK, Remote", "Israel, Tel Aviv"])
        self.assertEqual(self.nvidia(["US"], 4, jobs), [])

    def test_nvidia_age(self):
        jobs = [("Poland", "Posted 4 Days Ago"), ("Germany", "Posted 5 Days Ago"), ("Malta", "Posted 30+ Days Ago")]
        self.assertEqual(self.nvidia(["European Union"], 4, jobs), ["Poland"])
        self.assertEqual(self.nvidia(["European Union"], 10, jobs), ["Poland", "Germany"])

    def test_nvidia_settings_reach_the_check(self):
        company = {"name": "NVIDIA", "must_check": True, "search_places": ["Israel"], "max_age_days": 9}
        data = {"jobPostings": [{"externalPath": "/1", "title": "Head of Product", "locationsText": "Israel, Tel Aviv",
                                 "postedOn": "Posted 9 Days Ago"}]}
        _, out = self.run_main([company], workday=data)
        self.assertEqual(out["count"], 1)
        asked, _ = self.run_main([company])  # Workday blocked: LinkedIn in the same places
        self.assertEqual(asked, [("NVIDIA", "Israel")])

    def test_places_stop_at_the_end_of_the_budget(self):
        job = {"url": "https://example.test/1"}

        def one(*_a):
            deadline.start(0.001)
            return [job]
        with mock.patch.object(mandatory, "fetch_linkedin_company", side_effect=one), mock.patch.object(deadline, "sleep"), \
                self.assertRaises(mandatory.OutOfTime) as err:
            mandatory.linkedin_lookup("Acme", ["a", "b"], 100, [])
        self.assertEqual(err.exception.jobs, [job])

    def test_switched_off_company_is_a_regular_one(self):
        rows = [{"doc_id": "a", "name": "A", "must_check": False, "mandatory_listed": True, "search_places": ["Germany"],
                 "max_age_days": 4, "ats": "greenhouse", "ats_slug": "a"}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "companies.json"
            path.write_text(json.dumps(rows), encoding="utf-8")
            self.assertEqual(mandatory.mandatory_companies(path), [])
            buf = io.StringIO()
            with mock.patch.object(fetch_company_ats, "COMPANIES", path), \
                    mock.patch.dict(fetch_company_ats.ADAPTERS, {"greenhouse": lambda slug: []}), \
                    mock.patch.object(fetch_company_ats.time, "sleep"), mock.patch.object(sys, "argv", ["x"]), \
                    contextlib.redirect_stdout(buf):
                fetch_company_ats.main()
            with mock.patch.object(tracker, "COMPANIES_PATH", path):
                self.assertEqual(tracker.add_companies([{"name": "A Ltd", "country": "Germany"}])["added"], [])
        self.assertEqual(json.loads(buf.getvalue())["sources_checked"], ["A"])

    def test_detect_ats_keeps_edits_made_while_it_ran(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "companies.json"
            path.write_text(json.dumps([{"doc_id": "a", "name": "A"}]), encoding="utf-8")

            def detect(_company):  # the site saves in the middle of the check
                path.write_text(json.dumps([{"doc_id": "a", "name": "A", "search_places": ["Germany"]},
                                            {"doc_id": "b", "name": "B"}]), encoding="utf-8")
                return "lever", "a", "found", False
            with mock.patch.object(detect_ats, "COMPANIES", path), mock.patch.object(detect_ats, "detect", side_effect=detect), \
                    mock.patch.object(sys, "argv", ["x"]), contextlib.redirect_stdout(io.StringIO()):
                detect_ats.main()
            rows = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((rows[0]["search_places"], rows[0]["ats"], rows[0]["ats_slug"]), (["Germany"], "lever", "a"))
        self.assertEqual(rows[1], {"doc_id": "b", "name": "B"})


class CompaniesSaveTests(unittest.TestCase):
    ROWS = [
        {"doc_id": "acme", "name": "Acme", "careers_url": "https://acme.test/", "country": "Германия", "must_check": True,
         "ats": "none", "ats_note": "x"},
        {"doc_id": "nvidia", "name": "NVIDIA", "must_check": True, "max_age_days": 4},
        {"doc_id": "beta", "name": "Beta.io", "must_check": False},
    ]

    def merge(self, items):
        return tracker.merge_site_companies(self.ROWS, items, "2026-11-29")

    def test_only_editable_fields_change(self):
        out = self.merge([{"doc_id": "acme", "name": "Renamed", "must_check": False, "careers_url": "", "country": "x",
                           "ats": "lever", "search_places": [" Germany ", "", "Germany"], "check_scope": "только Германия",
                           "max_age_days": 7}, {"doc_id": "nvidia", "max_age_days": 7}])
        self.assertEqual(out[0], {"doc_id": "acme", "name": "Acme", "careers_url": "", "country": "Германия", "must_check": False,
                                  "ats": "none", "ats_note": "x", "search_places": ["Germany"], "check_scope": "только Германия",
                                  "mandatory_listed": True})
        self.assertEqual(out[1]["max_age_days"], 7)
        self.assertEqual(out[2], self.ROWS[2])
        self.assertTrue(self.ROWS[0]["must_check"])  # the input is not changed

    def test_empty_fields_are_not_added(self):
        out = self.merge([{"doc_id": "nvidia", "careers_url": "", "search_places": [], "check_scope": ""}])
        self.assertEqual(set(out[1]), {"doc_id", "name", "must_check", "max_age_days", "mandatory_listed"})

    def test_new_company(self):
        new = {"doc_id": "", "name": "Новая Компания", "must_check": False, "careers_url": "http://new.test/jobs",
               "search_places": [], "check_scope": ""}
        out = self.merge([new, {**new, "name": "Nvidia Labs"}])
        self.assertEqual(len(out), 5)
        self.assertEqual(out[3], {"doc_id": "company", "name": "Новая Компания", "careers_url": "http://new.test/jobs",
                                  "must_check": True, "mandatory_listed": True, "added": "2026-11-29"})
        taken = tracker.merge_site_companies([{"doc_id": "gamma", "name": "Other"}], [{"name": "Gamma"}], "2026-11-29")
        self.assertEqual(taken[1]["doc_id"], "gamma-2")

    def test_validation(self):
        bad = [
            "x", [1], [{"name": ""}], [{"name": "  "}], [{"name": "!!!"}], [{"name": 'A "B"'}], [{"name": "x" * 81}],
            [{"name": "ACME Ltd"}], [{"name": "Beta"}], [{"name": "New"}, {"name": "new"}], [{"doc_id": "missing"}],
            [{"doc_id": "acme"}, {"doc_id": "acme"}], [{"doc_id": "acme", "must_check": "yes"}],
            [{"doc_id": "acme", "careers_url": "javascript:alert(1)"}], [{"doc_id": "acme", "careers_url": "acme.test"}],
            [{"doc_id": "acme", "careers_url": "https://a.test/" + "x" * 500}],
            [{"doc_id": "acme", "search_places": "Germany"}], [{"doc_id": "acme", "search_places": ["x" * 81]}],
            [{"doc_id": "acme", "search_places": [str(i) for i in range(7)]}],
            [{"doc_id": "acme", "check_scope": "x" * 601}],
            *[[{"doc_id": "nvidia", "max_age_days": v}] for v in (0, 31, None, "4", True)],
        ]
        for items in bad:
            with self.assertRaises(ValueError, msg=repr(items)[:80]) as err:
                self.merge(items)
            self.assertRegex(str(err.exception), "[а-яА-Я]")

    def test_at_most_forty(self):
        self.assertEqual(len(self.merge([{"name": f"C{i}"} for i in range(38)])), 41)
        with self.assertRaises(ValueError):
            self.merge([{"name": f"C{i}"} for i in range(39)])

    def test_server_saves_in_the_same_style(self):
        original = (ROOT / "data" / "companies.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "companies.json"
            path.write_text(original, encoding="utf-8")
            with mock.patch.object(server, "COMPANIES_PATH", path):
                shown = server.search_payload()["companies"]
                self.assertEqual(len(shown), 5)
                server.save_companies(shown)  # nothing edited: the file stays as it was
                self.assertEqual(path.read_text(encoding="utf-8"), original)
                server.save_companies([{"doc_id": "revolut", "must_check": False}])
                text = path.read_text(encoding="utf-8")
                self.assertEqual(text, original.replace(*self.revolut_off(original)))
                shown = server.search_payload()["companies"]
                self.assertEqual([c["must_check"] for c in shown if c["doc_id"] == "revolut"], [False])
                with self.assertRaises(ValueError):
                    server.save_companies(None)

    def revolut_off(self, text: str) -> tuple[str, str]:
        start = text.index('"doc_id": "revolut"')
        block = text[start:text.index("}", start)]
        return block, block.replace('"must_check": true', '"must_check": false')

    def test_endpoint_is_routed_and_needs_a_login(self):
        self.assertTrue(server.SEARCH_RE.match("/api/search/companies"))
        handler = mock.Mock(path="/api/search/companies")
        handler._verify_same_origin.return_value = True
        handler._is_authenticated.return_value = False
        server.TrackerHandler.do_POST(handler)
        handler._handle_search_write.assert_not_called()
        handler._is_authenticated.return_value = True
        server.TrackerHandler.do_POST(handler)
        handler._handle_search_write.assert_called_once_with("companies")


class RestoreTests(unittest.TestCase):
    def test_old_version_keeps_settings_it_did_not_have(self):
        old = {k: v for k, v in search_config.default_config().items()
               if k not in ("titles", "title_stop", "limits", "mandatory_query")}
        current = {**search_config.default_config(), "mandatory_query": "CPO", "titles": ["CPO"]}
        current["limits"] = {**current["limits"], "web_searches": 3}
        saved: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "20261128T000000000000Z-search.json").write_text(json.dumps(old), encoding="utf-8")
            with mock.patch.object(server, "HISTORY_DIR", Path(tmp)), mock.patch.object(search_config, "load", return_value=current), \
                    mock.patch.object(server, "save_versioned", side_effect=lambda kind, text: saved.append(text)):
                server.restore_version("search", "20261128T000000000000Z")
        back = json.loads(saved[0])
        self.assertEqual((back["mandatory_query"], back["titles"], back["limits"]["web_searches"]), ("CPO", ["CPO"], 3))


class SiteListsTests(unittest.TestCase):
    def test_defaults_validation_and_notes(self):
        cfg = search_config.default_config()
        old = {k: v for k, v in cfg.items() if k not in ("visit_sites", "web_places")}
        self.assertEqual(search_config.validate(old)["web_places"], search_config.DEFAULT_WEB_PLACES)
        self.assertEqual(search_config.validate({**cfg, "visit_sites": [" a.am ", "", "a.am"]})["visit_sites"], ["a.am"])
        for bad in ("a.am", ["x" * 121], ["a\nb"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                search_config.validate({**cfg, "visit_sites": bad})
        with mock.patch.object(search_config, "load", return_value={**cfg, "web_places": ["Germany", "Qatar"], "visit_sites": []}):
            notes = tracker.search_notes()
        self.assertIn("web_search_places: Germany; Qatar", notes)
        self.assertIn("visit_sites: none", notes)


class PageTests(unittest.TestCase):
    def test_the_page_has_the_new_controls(self):
        page = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        for key in search_config.LIMITS:
            self.assertIn(f'limitInput("{key}"', page)
        for text in ('["sources", "Источники"], ["companies", "Компании"]', "+ Добавить компанию",
                     "Где искать в LinkedIn (через ;)", "Пометка для агента", "Бесплатно 250 в месяц", "/api/search/${action}"):
            self.assertIn(text, page)
        self.assertNotIn("первые 9", page)


if __name__ == "__main__":
    unittest.main()
