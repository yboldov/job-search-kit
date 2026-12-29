"""Tests for the mechanical end of the daily run: descriptions, run record, message skeleton,
title pre-filter shadow log, run lock. No network, no real data files."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import daily_report as dr  # noqa: E402
import describe_jobs as dj  # noqa: E402
import run_sources as rs  # noqa: E402
import tracker  # noqa: E402

LI_BODY = ('<section><div class="show-more-less-html__markup relative">'
           '<p>About us</p><ul><li>Lead a team of 5</li><li>English &amp; Russian</li></ul>'
           '<p>Fluent German is a must.</p></div></section>')


class DescribeTests(unittest.TestCase):
    def test_linkedin_markup_to_text_keeps_the_end(self):
        text = dj.linkedin_text(LI_BODY)
        self.assertIn("- Lead a team of 5", text)
        self.assertIn("English & Russian", text)
        self.assertTrue(text.endswith("Fluent German is a must."))

    def test_key_of(self):
        self.assertEqual(dj.key_of("1234567890")[0], "li-1234567890")
        self.assertEqual(dj.key_of("https://www.linkedin.com/jobs/view/head-of-product-at-x-1234567890/?trk=1"),
                         ("li-1234567890", "https://www.linkedin.com/jobs/view/1234567890/"))

    def run_describe(self, fetcher, items, max_chars=5000):
        with tempfile.TemporaryDirectory() as tmp:
            rows = dj.describe(items, max_chars, Path(tmp), fetcher, gap=0)
            files = {p.name: p.read_text() for p in Path(tmp).iterdir()}
        return rows, files

    def test_statuses_and_retry_after_the_others(self):
        calls = []

        def fetcher(url):
            calls.append(url)
            if url.endswith("/1/"):
                return {"text": "x" * 6000, "closed": False, "error": ""}
            if url.endswith("/2/") and calls.count(url) == 1:
                return {"text": "", "closed": False, "error": "HTTP 429"}
            if url.endswith("/3/"):
                return {"text": "", "closed": False, "error": "HTTP 429"}
            return {"text": "short text", "closed": True, "error": ""}

        rows, files = self.run_describe(fetcher, ["1", "2", "3", "2"], max_chars=5000)
        by = {r["url"].split("/")[-2]: r for r in rows}
        self.assertEqual(len(rows), 3)  # the same job twice is fetched once
        self.assertEqual(files["li-2.state"], "closed")
        self.assertNotIn("li-3.state", files)  # unknown: add-jobs asks again
        self.assertEqual(by["1"]["status"], "truncated")
        self.assertEqual(len(by["1"]["text"]), 5000)
        head, text = files["li-1.txt"].strip().split("\n", 1)
        self.assertEqual(len(text), 6000)  # the file keeps the whole text
        self.assertEqual(head, "[open or unknown] [posted: unknown]")
        self.assertEqual(by["2"]["status"], "ok")  # second try after the others worked
        self.assertTrue(by["2"]["closed"])
        self.assertEqual(by["3"]["status"], "fetch_failed")
        self.assertEqual(by["3"]["error"], "HTTP 429")
        self.assertEqual([c.split("/")[-2] for c in calls], ["1", "2", "3", "2", "3"])

    def test_linkedin_404_means_gone_and_long_links_do_not_collide(self):
        with mock.patch.object(dj, "fetch", lambda url, timeout=20: (404, "")):
            r = dj.fetch_one("https://www.linkedin.com/jobs/view/42/")
        self.assertTrue(r["closed"])
        base = "https://example.wd3.myworkdayjobs.com/en-US/careers/job/Germany-Munich/Senior-Product-Manager_"
        self.assertNotEqual(dj.key_of(base + "JR123")[0], dj.key_of(base + "JR456")[0])
        self.assertEqual(dj.key_of("https://www.linkedin.com/jobs/search/?currentJobId=77&x=1")[0], "li-77")

    def test_nested_div_does_not_cut_the_description(self):
        body = ('<div class="show-more-less-html__markup">Intro<div>inner</div>Must speak German'
                '</div><button class="show-more-less-html__button">more</button>')
        self.assertTrue(dj.linkedin_text(body).endswith("Must speak German"))

    def test_other_sites_prefer_jsonld_and_flag_whole_pages(self):
        desc = "Head of Product. " * 20
        page = ('<html><body><nav>Menu Careers Login</nav><script type="application/ld+json">'
                + json.dumps({"@type": "JobPosting", "description": f"<p>{desc}</p>"}) + "</script></body></html>")
        text, sure = dj.page_text(page)
        self.assertTrue(sure)
        self.assertNotIn("Menu", text)
        text, sure = dj.page_text("<html><body><nav>Menu</nav>" + "word " * 100 + "</body></html>")
        self.assertFalse(sure)

    def test_429_backoff_inside_one_fetch(self):
        answers = iter([(429, ""), (429, ""), (200, LI_BODY)])
        slept = []
        with mock.patch.object(dj, "fetch", lambda url, timeout=20: next(answers)):
            r = dj.fetch_one("https://www.linkedin.com/jobs/view/42/", sleep=slept.append)
        self.assertEqual(slept, dj.BACKOFFS[:2])
        self.assertIn("Fluent German", r["text"])


def job(**kw):
    base = {"doc_id": kw.get("doc_id", "x"), "title": "Head of Product", "company": "Acme", "country": "Германия",
            "format": "офис", "source": "LinkedIn", "found": TODAY, "note": "PM", "url": "u"}
    base.update(kw)
    return base


TODAY = tracker.today_utc().isoformat()
COLLECT = {
    "window": {"today": TODAY},
    "sources_checked": ["LinkedIn (алерты Gmail)", "Jobicy"],
    "sources_failed": ["Jobboard: 403"],
    "health_alerts": ["Jobboard: не работает 3 запусков подряд"],
    "info": {"mandatory": {"Initech": "workday-api: 0", "Globex": "НЕ ПРОВЕРЕНА: HTTP 429", "Umbrella": "linkedin: 1"},
             "company_sites": {"checked": 33, "failed": []}, "gmail_alerts": 40, "linkedin_guest": 12},
}


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.jobs_path, self.runs_path = t / "jobs.json", t / "runs.json"
        self.runs_path.write_text("[]")
        (t / "companies.json").write_text(json.dumps([{"name": "Globex", "must_check": True}, {"name": "Acme"},
                                                           {"name": "Hooli Labs (HL)", "must_check": True, "aliases": ["HOOLI"]}]))
        self.patches = [mock.patch.object(tracker, "COMPANIES_PATH", t / "companies.json"),
                        mock.patch.object(dr, "STATE_PATH", t / "state.json"),
                        mock.patch.object(dr, "PREFILTER_LOG", t / "pre.jsonl"),
                        mock.patch.object(tracker, "JOBS_PATH", self.jobs_path),
                        mock.patch.object(tracker, "RUNS_PATH", self.runs_path),
                        mock.patch.object(dr.search_config, "rules_hash", lambda *a, **k: "h1")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def set_jobs(self, jobs):
        self.jobs_path.write_text(json.dumps(jobs, ensure_ascii=False))

    def test_record_fills_must_checked_and_web(self):
        self.set_jobs([job(doc_id="a"), job(doc_id="b", found="2000-01-01")])
        dr.save_collect(COLLECT, [{"source": "сайт компании (Greenhouse)"}, {"source": "LinkedIn"}])
        run = dr.record({"queries": 3, "results": 2, "failed": False})
        self.assertEqual(run["must_checked"], ["Initech", "Umbrella"])  # Globex keeps its 30-day window
        self.assertEqual(run["new_jobs"], 1)
        self.assertIn("веб-поиск", run["sources_checked"])
        self.assertEqual(run["sources_failed"], ["Jobboard: 403"])  # collect's own lines, nothing twice
        self.assertEqual(json.loads(self.runs_path.read_text())[0]["date"], TODAY)

    def test_record_without_collect_refuses(self):
        with self.assertRaises(SystemExit):
            dr.record({"queries": 0})

    def test_notification_with_jobs(self):
        self.set_jobs([job(doc_id="a", country="Германия", assessment={"score": 66}, title="Group Product Manager", company="HL"),
                       job(doc_id="b", country="Франция", assessment={"score": 55}),
                       job(doc_id="f", country="Испания", assessment={"score": 30}),
                       job(doc_id="g", country="Великобритания", assessment={"score": 20}),
                       job(doc_id="c", country="Сингапур", note="★ обязательная компания", source="сайт компании"),
                       job(doc_id="d", country="Германия", company="Globex Berlin", assessment={"score": 52}),
                       job(doc_id="e", country="Польша", company="HOOLI Europe", assessment={"score": 40})])
        self.runs_path.write_text(json.dumps([{"date": "2000-01-01", "rules_hash": "old"}]))
        dr.save_collect(COLLECT, [{"source": "сайт компании (Lever)"}])
        dr.record({"queries": 3, "results": 0, "failed": False})
        n = dr.notification(dr.load_state(), {"check_closed": {"marked_closed": ["x", "y"]}})
        lines = n["lines"]
        self.assertTrue(n["complete"])
        self.assertEqual(lines[0], "Вакансии: 7 новых — Германия 2, Нидерланды/Испания/Португалия 1, ЕС/удалёнка 2, Великобритания/Швейцария 1, "
                                   "другие страны 1 (из них с LinkedIn 6, из обязательных компаний 3). "
                                   "Лучшая: Group Product Manager, HL (66).")
        self.assertIn("Правила/поиск менялись с прошлого запуска", lines)
        self.assertIn("Не проверены обязательные компании: Globex", lines)
        self.assertIn("Закрылись: 2", lines)
        self.assertIn("Сайты компаний: 33 проверено, 1 новых", lines)
        self.assertIn("Сбои источников: Jobboard: 403", lines)
        self.assertIn("Jobboard: не работает 3 запусков подряд", lines)
        self.assertIn("веб-поиск: 3 запросов, 0 результатов", lines)
        self.assertEqual(lines[-1], dr.TRACKER_URL)

    def test_notification_without_jobs(self):
        self.set_jobs([])
        col = json.loads(json.dumps(COLLECT))
        dr.save_collect(col, [])
        n = dr.notification(dr.load_state(), {})
        self.assertTrue(n["lines"][0].startswith("Сегодня новых вакансий не нашёл. Проверено: обязательные компании (2 из 3), "
                                                 "LinkedIn (алерты Gmail (40), публичный поиск)"))
        self.assertIn("Не проверены обязательные компании: Globex", n["lines"])
        self.assertFalse(n["complete"])  # record was not run: no web-search line

    def test_stale_state_from_another_day_is_ignored(self):
        dr.save_collect(dict(COLLECT, window={"today": "2000-01-01"}), [])
        self.assertEqual(dr.load_state(), {})
        with self.assertRaises(SystemExit):
            dr.record({"queries": 0})

    def test_linkedin_counted_by_link(self):
        self.assertTrue(dr.is_linkedin({"source": "веб-поиск", "url": "https://de.linkedin.com/jobs/view/1/"}))
        self.assertTrue(dr.is_linkedin({"source": "LinkedIn (алерты)", "url": ""}))
        self.assertFalse(dr.is_linkedin({"source": "веб-поиск", "url": "https://notlinkedin.com/x"}))
        self.assertFalse(dr.is_linkedin({"source": "Jobicy", "url": "https://jobicy.com/j/1"}))
        self.set_jobs([job(doc_id="w", source="веб-поиск", url="https://www.linkedin.com/jobs/view/9/"),
                       job(doc_id="x", source="Jobicy", url="https://jobicy.com/j/1")])
        dr.save_collect(COLLECT, [])
        self.assertIn("из них с LinkedIn 1,", dr.notification(dr.load_state(), {})["lines"][0])

    def test_mandatory_company_by_name(self):
        names = ["globex", "meta", "hooli labs"]
        self.assertTrue(dr.is_must_company("Globex Blue GmbH", names))
        self.assertTrue(dr.is_must_company("Hooli Labs", names))
        self.assertFalse(dr.is_must_company("Metaplay", names))
        self.assertFalse(dr.is_must_company("", names))

    def test_groups(self):
        self.assertEqual(dr.group_of({"country": "Germany"}), dr.GROUP_DE)
        self.assertEqual(dr.group_of({"country": "Германия / Испания"}), dr.GROUP_DE)
        self.assertEqual(dr.group_of({"country": "Португалия"}), dr.GROUP_NL_ES_PT)
        self.assertEqual(dr.group_of({"location": "Amsterdam, Netherlands"}), dr.GROUP_NL_ES_PT)
        self.assertEqual(dr.group_of({"country": "Великобритания"}), dr.GROUP_UK_CH)
        self.assertEqual(dr.group_of({"country": "Польша"}), dr.GROUP_EU)
        self.assertEqual(dr.group_of({"country": "США", "location": "Berlin, New Hampshire, United States"}), dr.GROUP_OTHER)
        self.assertEqual(dr.group_of({"country": "США", "format": "удалённо"}), dr.GROUP_EU)
        self.assertEqual(dr.group_of({"country": "Австралия"}), dr.GROUP_OTHER)

    def test_prefilter_marks_only_and_report(self):
        cands = [{"title": "Head of Product", "url": "u1"}, {"title": "Junior Product Manager", "url": "u2"},
                 {"title": "Lead Designer", "url": "u3"}, {"title": "Software Engineer", "url": "u4"}]
        counts = dr.prefilter_log(cands, "2099-01-01")
        self.assertEqual(counts, {"pass": 1, "reject": 3})  # «Lead Designer» names no target role at all
        rows = [json.loads(x) for x in dr.PREFILTER_LOG.read_text().splitlines()]
        self.assertEqual({r["url"]: r["mark"] for r in rows}, {"u1": "pass", "u2": "reject", "u3": "reject", "u4": "reject"})
        self.set_jobs([job(url="u1"), job(url="u2", title="Junior Product Manager", assessment={"score": 50})])
        rep = dr.prefilter_report(days=100000)
        self.assertEqual((rep["pass_saved"], rep["reject_saved"], rep["reject_not_saved"]), (1, 1, 2))
        self.assertEqual(rep["reject_but_saved"][0]["title"], "Junior Product Manager")


CLOSED_BODY = ('<span class="posted-time-ago__text topcard">  5 months ago </span><p>No longer accepting applications</p>'
               '<div class="show-more-less-html__markup">Head of Product role</div></section>')


class ClosedJobTests(ReportTests.__bases__[0]):
    setUp, tearDown, set_jobs = ReportTests.setUp, ReportTests.tearDown, ReportTests.set_jobs

    def test_closed_page_and_age_shown_first(self):
        with mock.patch.object(dj, "fetch", lambda url, timeout=20: (200, CLOSED_BODY)):
            with tempfile.TemporaryDirectory() as tmp:
                rows = dj.describe(["1234567890"], out_dir=Path(tmp), gap=0)
                first = Path(rows[0]["file"]).read_text().splitlines()[0]
                self.assertEqual(dj.open_state("https://de.linkedin.com/jobs/view/head-of-product-1234567890",
                                               out_dir=Path(tmp)), "closed")
        self.assertEqual(first, "[CLOSED: no longer accepting applications] [posted: 5 months ago]")
        rep = dj.report(rows)
        self.assertEqual(list(rep)[0], "summary")
        self.assertEqual(rep["summary"]["closed"], 1)
        self.assertIn("| CLOSED | 5 months ago |", rep["summary"]["overview"][0])

    def test_429_is_unverified_and_other_sites_are_not_checked(self):
        with mock.patch.object(dj, "fetch", lambda url, timeout=20: (429, "")), mock.patch.object(dj, "BACKOFFS", []):
            self.assertEqual(dj.open_state("https://www.linkedin.com/jobs/view/1/", out_dir=Path("/nonexistent")), "unverified")
        self.assertEqual(dj.open_state("https://jobs.smartrecruiters.com/x/1"), "")

    def test_describe_result_is_reused_and_quoted_phrase_is_not_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "li-7.state").write_text("closed")
            self.assertEqual(dj.open_state("https://www.linkedin.com/comm/jobs/view/7/", lambda u: self.fail("no request"),
                                           Path(tmp)), "closed")
        body = ('<div class="show-more-less-html__markup">We are No longer accepting applications by post.'
                '</div><button class="show-more-less-html__button">more</button>')
        with mock.patch.object(dj, "fetch", lambda url, timeout=20: (200, body)):
            self.assertFalse(dj.fetch_one("https://www.linkedin.com/jobs/view/8/")["closed"])

    def test_add_jobs_skips_closed_and_notes_unverified(self):
        self.set_jobs([])
        states = {"https://www.linkedin.com/jobs/view/1/": "closed", "https://www.linkedin.com/jobs/view/2/": "unverified"}

        def state(url):
            if url.endswith("/3/"):
                raise OSError("boom")
            return states.get(url, "open")

        items = [{"title": f"Head of Product {n}", "company": f"Globex {n}", "country": "Германия", "role": "head_product", "source": "веб-поиск",
                  "url": f"https://www.linkedin.com/jobs/view/{n}/", "note": "Роль. Резюме: «Lead»."} for n in (1, 2, 3, 4)]
        with mock.patch.object(tracker.semantic, "find_similar", lambda *a, **k: None), \
                mock.patch.object(tracker.semantic.Vectors, "warm", lambda *a, **k: None):
            out = tracker.validate_and_add_jobs(items, state)
        self.assertEqual([i["company"] for i in out["skipped_closed"]], ["Globex 1"])
        self.assertEqual((out["added_count"], out["skipped_duplicates"]), (3, 0))
        saved = {j["company"]: j["note"] for j in json.loads(self.jobs_path.read_text())}
        self.assertNotIn("Globex 1", saved)
        self.assertTrue(saved["Globex 2"].startswith("Не проверена") and saved["Globex 2"].endswith("«Lead»."))
        self.assertTrue(saved["Globex 3"].startswith("Не проверена"))
        self.assertEqual(saved["Globex 4"], "Роль. Резюме: «Lead».")

    def test_notification_never_names_a_closed_job_as_best(self):
        self.set_jobs([job(doc_id="a", company="Globex", assessment={"score": 86}, closed_suspect=TODAY),
                       job(doc_id="b", company="Hooli", assessment={"score": 52})])
        dr.save_collect(COLLECT, [])
        dr.add_skipped_closed([{"title": "CPO", "company": "Initech", "url": "u"}])
        lines = dr.notification(dr.load_state(), {})["lines"]
        self.assertIn("Лучшая: Head of Product, Hooli (52).", lines[0])
        self.assertIn("Возможно закрыты: Globex — Head of Product", lines)
        self.assertIn("Закрытые не сохранены: 1 (Initech — CPO)", lines)
        self.set_jobs([job(doc_id="a", closed=TODAY, assessment={"score": 86})])
        self.assertIn("Лучшая: нет (все новые возможно закрыты).", dr.notification(dr.load_state(), {})["lines"][0])


class LockTests(unittest.TestCase):
    def test_second_run_exits_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "run.lock"
            with mock.patch.object(rs, "LOCK_PATH", lock), rs.RunLock():
                code = subprocess.run([sys.executable, "-c",
                                       "import sys, fcntl; f=open(sys.argv[1],'w'); fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB)",
                                       str(lock)], capture_output=True).returncode
                self.assertNotEqual(code, 0)
                with self.assertRaises(SystemExit) as ctx, mock.patch("sys.stdout"):
                    with rs.RunLock():
                        pass
                self.assertEqual(ctx.exception.code, 3)
            with mock.patch.object(rs, "LOCK_PATH", lock), rs.RunLock():
                pass  # free again


if __name__ == "__main__":
    unittest.main()
