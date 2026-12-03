"""Tests: how the SerpApi quota is spent (scripts/serpapi_plan.py and its use in fetch_api_jobs / run_sources). No network."""
import contextlib
import io
import json
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import fetch_api_jobs as api  # noqa: E402
import run_sources as rs  # noqa: E402
import search_config  # noqa: E402
import serpapi_plan as sp  # noqa: E402
from test_coverage import serp_offline  # noqa: E402

TODAY = date(2026, 12, 2)
SOON = (api.datetime.now(api.timezone.utc).date() + api.timedelta(days=10)).isoformat()  # the run uses the real clock
TITLES = ["Head of Product OR Product Director", "Head of Design", "CPO OR Head of Engineering"]


def cfg(places=("Australia", "Germany", "Netherlands"), titles=TITLES) -> dict:
    c = search_config.default_config()
    c["search_titles"] = [{"keywords": t, "enabled": True} for t in titles]
    c["places"] = [{"location": p, "enabled": True, "where": "both"} for p in places]
    return c


def company(doc_id: str, name: str, **kw) -> dict:
    return {"doc_id": doc_id, "name": name, "ats": "none", **kw}


class BudgetTests(unittest.TestCase):
    def test_site_limit_minus_today(self):
        self.assertEqual(sp.day_budget(8, 0, None, TODAY), 8)
        self.assertEqual(sp.day_budget(8, 3, None, TODAY), 5)
        self.assertEqual(sp.day_budget(8, 9, None, TODAY), 0)

    def test_quota_left_spread_until_renewal(self):
        acc = {"left": 194, "renews": "2026-12-26"}
        self.assertEqual(sp.day_budget(9, 0, acc, TODAY), 8)  # 194 // 24
        self.assertEqual(sp.day_budget(9, 0, {"left": 40, "renews": "2026-12-26"}, TODAY), 1)
        self.assertEqual(sp.day_budget(9, 0, {"left": 10, "renews": "2026-12-26"}, TODAY), 0)
        self.assertEqual(sp.day_budget(9, 0, {"left": 5, "renews": "2026-12-03"}, TODAY), 5)
        self.assertEqual(sp.day_budget(9, 0, {"left": 100, "renews": ""}, TODAY), 3)  # no date: until the month's end
        # a second run the same day: the day's share counts what the first one spent (left already went down by 3)
        self.assertEqual(sp.day_budget(8, 3, {"left": 57, "renews": "2026-12-22"}, TODAY), 0)  # (57 + 3) // 20 = 3

    def test_state(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "h.json"
            sp.save_state(p, TODAY, 3, {"a": "2026-12-01", "old": "2026-09-01", "later": "2026-12-09"})
            self.assertEqual(sp.read_state(p, "2026-12-02"), ({"a": "2026-12-01", "later": "2026-12-09"}, 3))
            sp.save_state(p, TODAY, 3, {"a": "2026-12-01"})
            self.assertEqual(sp.read_state(p, "2026-12-03"), ({"a": "2026-12-01"}, 0))
            self.assertEqual(sp.read_state(Path(tmp) / "none.json", "2026-12-02"), ({}, 0))


class PlanTests(unittest.TestCase):
    def plan(self, budget=8, rotation=None, companies=(), c=None):
        return sp.plan(c or cfg(), budget, rotation or {}, list(companies), TODAY, api.has_jobs_data)

    def test_jobs_only_where_google_jobs_has_data(self):
        got = self.plan()
        jobs = [q for q in got if q["strategy"] == "jobs"]
        self.assertEqual(len(jobs), 2)
        self.assertTrue(all(q["location"] in ("Germany", "Netherlands") for q in jobs))
        self.assertEqual(len(got), 8)
        self.assertEqual([q["strategy"] for q in got[2:]], ["boards"] * 6)

    def test_rotation_takes_the_oldest_and_survives_edits(self):
        first = self.plan(budget=2)
        rot = {q["key"]: "2026-12-01" for q in first}
        second = self.plan(budget=2, rotation=rot)
        self.assertFalse({q["key"] for q in first} & {q["key"] for q in second})
        # a new title group on the site: the keys of the old queries stay, so their dates still count
        edited = self.plan(budget=2, rotation=rot, c=cfg(titles=["Chief of Staff"] + TITLES))
        self.assertFalse({q["key"] for q in first} & {q["key"] for q in edited})

    def test_scouting_takes_the_rest_but_leaves_two_board_searches(self):
        companies = [company(f"c{i}", f"Company {i}") for i in range(10)]
        got = self.plan(companies=companies)
        self.assertEqual([q["strategy"] for q in got], ["jobs", "jobs", "boards", "boards"] + ["scout"] * 4)
        got = self.plan(companies=companies[:1])
        self.assertEqual([q["strategy"] for q in got].count("scout"), 1)
        self.assertEqual([q["strategy"] for q in got].count("boards"), 5)
        self.assertEqual(self.plan(budget=0, companies=companies), [])
        self.assertEqual([q["strategy"] for q in self.plan(budget=1, companies=companies)], ["jobs"])

    def test_no_places_with_data_no_jobs(self):
        got = self.plan(c=cfg(places=("Australia",)))
        self.assertEqual({q["strategy"] for q in got}, {"boards"})
        self.assertEqual(len(got), 3)  # 3 title groups x 1 place: never the same query twice in a run

    def test_scout_pool(self):
        rows = [company("a", "Alpha"), company("y", "Бета", careers_url="https://betacorp.com/jobs", must_check=True),
                company("x", "Хорошая"), company("g", "Greenhouse Co", ats="greenhouse"),
                company("m", "Manual", ats_manual=True), company("r", "Recent", ats_scouted="2026-11-20"),
                company("o", "Old", ats_scouted="2026-08-01"), {"doc_id": "n", "name": "NoAts"}]
        self.assertEqual([c["doc_id"] for c in sp.scout_pool(rows + [{"name": "No Id", "ats": "none"}], TODAY)], ["y", "a", "o", "n"])
        self.assertEqual(sp.alias(rows[1]), "betacorp")
        self.assertEqual(sp.alias(company("e", "Exness", careers_url="https://www.exness.com/careers/")), "")

    def test_query_words(self):
        self.assertEqual(sp.title_words('Head of Product OR "Product Director"'), '("Head of Product" OR "Product Director")')
        self.assertEqual(sp.place_words("Munich, Germany"), "(Munich OR Germany)")
        self.assertEqual(sp.place_words("European Union"), "(Europe OR EU)")
        self.assertEqual(sp.place_words("United Arab Emirates"), '("United Arab Emirates")')


# Links and titles as Google returned them on 2026-12-02
PROBE = [
    ("https://jobs.ashbyhq.com/orbitlabs/cdf4d0a9-1111", "Head of Product @ Orbit Labs", ("ashby", "orbitlabs"), "cdf4d0a9-1111", "Orbit Labs"),
    ("https://job-boards.greenhouse.io/umbrella/jobs/8965497002", "Head of Product AI & Automation", ("greenhouse", "umbrella"), "8965497002", "Umbrella"),
    ("https://apply.workable.com/initech-group/j/17CA279B70", "Head of Product - Initech Group", ("workable", "initech-group"), "17CA279B70", "Initech Group"),
    ("https://jobs.lever.co/jobgether/89ee06ca-2222", "Jobgether - Product Director", ("lever", "jobgether"), "89ee06ca-2222", "Jobgether"),
    ("https://jobs.ashbyhq.com/kraken.com/dafebaed-3333", "Head of Product @ Kraken", ("ashby", "kraken.com"), "dafebaed-3333", "Kraken"),
    ("https://jobs.smartrecruiters.com/Acme/744000012345678-head-of-product", "Head of Product", ("smartrecruiters", "Acme"), "744000012345678", "Acme"),
]


class ParseTests(unittest.TestCase):
    def test_probe_links(self):
        for link, title, board, pid, comp in PROBE:
            with self.subTest(link=link):
                self.assertEqual(sp.board_of(link), board)
                self.assertEqual(sp.posting_id(link), pid)
                job_title = title.split(" @ ")[0].replace(" - Initech Group", "").replace("Jobgether - ", "")
                self.assertEqual(sp.company_from(title, job_title, board[1]), comp)
        self.assertIsNone(sp.board_of("https://apply.workable.com/j/4F3AFC5C0A/apply"))
        self.assertEqual(sp.posting_id("https://jobs.ashbyhq.com/deel"), "")
        self.assertEqual(sp.posting_id("https://boards.greenhouse.io/acme/jobs"), "")  # a listing, not a posting
        self.assertEqual(sp.posting_id("https://acme.recruitee.com/o/head-of-product"), "head-of-product")
        self.assertEqual(sp.board_of("https://jobs.eu.lever.co/acme/1234-abcd"), ("lever", "acme"))
        self.assertEqual(sp.company_from("Head of Product (Remote) - Acme", "Head of Product", "acme-co"), "Acme")
        self.assertEqual(sp.board_of("https://jobs.ashbyhq.com/deel"), ("ashby", "deel"))

    def test_board_jobs_are_confirmed_on_the_board(self):
        organic = [{"link": "https://jobs.ashbyhq.com/orbitlabs/cdf4d0a9-1111", "title": "Head of Product @ Orbit Labs"},
                   {"link": "https://jobs.ashbyhq.com/orbitlabs/closed-9999", "title": "Head of Product @ Orbit Labs"},
                   {"link": "https://www.linkedin.com/jobs/view/1", "title": "noise"}]
        board = [{"title": "Head of Product", "location": "London; Remote", "posted": "2026-11-28",
                  "url": "https://jobs.ashbyhq.com/orbitlabs/cdf4d0a9-1111"}]
        seen = []

        def fetch(url):
            seen.append(url)
            return {"organic_results": organic}
        with mock.patch.dict(sp.ADAPTERS, {"ashby": lambda slug: board}):
            got = sp.board_jobs("KEY", {"keywords": "Head of Product", "location": "Spain"}, fetch, {})
        self.assertEqual(len(seen), 1)
        self.assertIn("tbs=qdr%3Aw", seen[0])
        self.assertIn("site%3Ajobs.ashbyhq.com", seen[0])
        self.assertEqual(got, [{"title": "Head of Product", "company": "Orbit Labs", "location": "London; Remote",
                                "posted": "2026-11-28", "url": "https://jobs.ashbyhq.com/orbitlabs/cdf4d0a9-1111",
                                "source": sp.BOARD_SOURCE, "_board": "ashby/orbitlabs"}])

    def test_verify_found(self):
        with mock.patch.object(sp, "verify_board", return_value=(False, "differs")), \
                mock.patch.dict(sp.ADAPTERS, {"ashby": lambda slug: []}):
            self.assertEqual(sp.verify_found("ashby", "kraken.com", ["Kraken"]), (True, "board named like the company"))
            self.assertEqual(sp.verify_found("ashby", "krakenrobotics", ["Kraken"]), (False, "name differs"))
        # Greenhouse names the owner: «bolt» owned by «Bolt Financial» is not Bolt's board
        with mock.patch.object(sp, "verify_board", return_value=(False, "board name «Bolt Financial» differs")), \
                mock.patch.dict(sp.ADAPTERS, {"greenhouse": lambda slug: []}):
            self.assertEqual(sp.verify_found("greenhouse", "bolt", ["Bolt"]), (False, "name differs"))
        # Workable only for a board named exactly like the company, and never asked otherwise
        with mock.patch.object(sp, "ats_json", side_effect=AssertionError("asked Workable")):
            self.assertEqual(sp.verify_found("workable", "other-co", ["Kraken"]), (False, "name differs"))


class RunTests(unittest.TestCase):
    def run_api(self, fetch, companies, state=None, account=None, limit=8):
        c = cfg()
        c["searches"] = []
        c["limits"]["serpapi_queries"] = limit
        buf = io.StringIO()
        with mock.patch.object(search_config, "load", return_value=c), \
                mock.patch.object(api, "load_keys", return_value={"SERPAPI_KEY": "SECRETKEY"}), \
                serp_offline(fetch, companies, state, account) as comp, \
                mock.patch.object(sys, "argv", ["x", "--since", "2026-11-25"]), contextlib.redirect_stdout(buf):
            api.main()
            self.state = json.loads((comp.parent / "serpapi-state.json").read_text())
            return json.loads(buf.getvalue()), json.loads(comp.read_text())

    def test_scouting_writes_the_board_and_the_date(self):
        def fetch(url):
            if "engine=google_jobs" in url:
                return {"jobs_results": []}
            if "Kraken" in url:
                return {"organic_results": [{"link": "https://www.nhl.com/kraken"}, {"link": "https://jobs.ashbyhq.com/kraken.com"}]}
            return {"organic_results": []}
        companies = [company("kraken", "Kraken", must_check=True, careers_url="https://www.kraken.com/careers"),
                     company("nobody", "Nobody Ltd", ats_note="board not found")] + [company(f"c{i}", f"Filler {i}") for i in range(5)]
        with mock.patch.object(sp, "verify_found", side_effect=lambda ats, slug, names: (slug == "kraken.com", "ok")):
            out, saved = self.run_api(fetch, companies, account={"left": 194, "renews": SOON, "per_month": 250, "used": 56})
        rows = {c["doc_id"]: c for c in saved}
        self.assertEqual((rows["kraken"]["ats"], rows["kraken"]["ats_slug"]), ("ashby", "kraken.com"))
        self.assertTrue(rows["kraken"]["ats_scouted"] and rows["kraken"]["ats_checked"])
        self.assertEqual((rows["nobody"]["ats"], rows["nobody"]["ats_note"]), ("none", "board not found"))
        self.assertTrue(rows["nobody"]["ats_scouted"])
        self.assertEqual(self.state["today"]["requests"], 8)
        self.assertEqual(len(self.state["rotation"]), 8)
        self.assertNotIn("ats_scouted", rows["c4"])  # 2 jobs + 2 boards + 4 scouts: the fifth company waits
        plan = out["serpapi"]
        self.assertEqual(plan["boards_found"], ["Kraken: ashby/kraken.com"])
        self.assertEqual(len(plan["rotation"]), 8)
        day = api.datetime.now(api.timezone(api.timedelta(hours=4))).date()
        dates = {k.split("|")[0]: v for k, v in plan["rotation"].items()}
        self.assertEqual(dates["scout"], day.isoformat())
        self.assertEqual(dates["jobs"], (day + api.timedelta(days=sp.EMPTY_WAIT_DAYS)).isoformat())  # found nothing: waits longer
        st = out["api_stats"]["SerpApi"]
        self.assertEqual(st["requests"], 8)
        self.assertEqual(st["by_strategy"]["scout"], {"requests": 4, "results": 0, "boards_found": 1})
        self.assertEqual(st["by_strategy"]["jobs"]["requests"], 2)
        self.assertNotIn("SECRETKEY", json.dumps(out))

    def test_spent_today_and_quota_stop_the_run(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return {}
        state = {"today": {"date": api.datetime.now(api.timezone(api.timedelta(hours=4))).date().isoformat(), "requests": 8}}
        out, _ = self.run_api(fetch, [], state=state)
        self.assertEqual(calls, [])
        self.assertIn("SerpApi: на сегодня запросов не осталось", out["sources_skipped"])
        out, _ = self.run_api(fetch, [], account={"left": 3, "renews": SOON})
        self.assertEqual(calls, [])


class HealthTests(unittest.TestCase):
    def test_record_serp_plan(self):
        e = {}
        rs.record_serp_plan(e, {"account": {"left": 180, "per_month": 250, "used": 70, "renews": "2026-12-26"}})
        self.assertEqual(e, {"account": {"left": 180, "per_month": 250, "used": 70, "renews": "2026-12-26"}, "monthly_limit": 250})
        rs.record_serp_plan(e, {"account": None})
        self.assertEqual(e["account"]["left"], 180)

    def test_stats_by_strategy(self):
        h = rs.Health("2026-12-02")
        h.sources = {}
        st = {"SerpApi": {"requests": 3, "results": 5, "relevant": 2, "by_search": {},
                          "by_strategy": {"boards": {"requests": 2, "results": 5, "relevant": 2}, "scout": {"requests": 1, "results": 0, "boards_found": 1}},
                          "_plan": {"rotation": {"k": "2026-12-02"}}}}
        fresh = [{"source": sp.BOARD_SOURCE}, {"source": "Google Jobs (SerpApi)"}]
        rs.record_api_stats(h, st, fresh, "2026-12")
        cur = h.sources["SerpApi"]["stats"]
        self.assertEqual(cur["new"], 2)
        self.assertEqual(cur["by_strategy"]["boards"], {"requests": 2, "results": 5, "relevant": 2, "errors": 0, "new": 1})
        self.assertEqual(cur["by_strategy"]["scout"], {"requests": 1, "results": 0, "relevant": 0, "errors": 0, "new": 0, "boards_found": 1})


if __name__ == "__main__":
    unittest.main()
