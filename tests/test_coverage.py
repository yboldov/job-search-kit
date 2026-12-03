"""Tests: which searches each API gets and which countries the remote feeds keep. No network."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_aggregators as agg  # noqa: E402
import fetch_api_jobs as api  # noqa: E402
import search_config  # noqa: E402
import serpapi_plan  # noqa: E402


@contextlib.contextmanager
def serp_offline(fetch, companies: list | None = None, state: dict | None = None, account: dict | None = None):
    """SerpApi without network or repository files: `fetch` answers every search, the quota check fails unless given."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        comp, hp = Path(tmp) / "companies.json", Path(tmp) / "serpapi-state.json"
        comp.write_text(json.dumps(companies or []), encoding="utf-8")
        hp.write_text(json.dumps(state or {}), encoding="utf-8")

        def acc(_key):
            if account is None:
                raise OSError("offline")
            return account
        with mock.patch.object(api, "serp_fetch", fetch), mock.patch.object(serpapi_plan, "COMPANIES_PATH", comp), \
                mock.patch.object(serpapi_plan, "STATE_PATH", hp), mock.patch.object(serpapi_plan, "account", acc):
            yield comp


class ApiTests(unittest.TestCase):
    def test_quota_apis_get_eight_searches_free_apis_get_all(self):
        cfg = search_config.default_config()
        cfg["searches"] = [{"keywords": f"Head of Product {i}", "location": "Germany", "enabled": True, "where": "both"} for i in range(20)]
        calls: dict[str, int] = {}

        def fake(name):
            def fn(*_a, **_k):
                calls[name] = calls.get(name, 0) + 1
                return []
            return fn
        buf = io.StringIO()
        keys = {"SERPAPI_KEY": "k", "JSEARCH_KEY": "k", "JOOBLE_KEY": "k", "CAREERJET_KEY": "k"}
        with mock.patch.object(search_config, "load", return_value=cfg), mock.patch.object(api, "load_keys", return_value=keys), \
                serp_offline(fake("SerpApi")), mock.patch.object(api, "jsearch", fake("JSearch")), \
                mock.patch.object(api, "careerjet", fake("Careerjet")), mock.patch.object(api, "jooble", fake("Jooble")), \
                mock.patch.object(sys, "argv", ["x"]), contextlib.redirect_stdout(buf):
            api.main()
        self.assertEqual(calls, {"SerpApi": 8, "JSearch": 4, "Careerjet": 20, "Jooble": 20})
        self.assertEqual(json.loads(buf.getvalue())["free_queries"], 20)


class FeedCountryTests(unittest.TestCase):
    def test_only_the_excluded_places_are_dropped(self):
        geos = ["UK", "Singapore", "", "Anywhere", "USA", "Atlanta, Georgia, USA"]
        data = {"jobs": [{"jobTitle": "Head of Product", "jobGeo": g, "companyName": g, "url": f"u{i}", "pubDate": "2026-11-29"}
                         for i, g in enumerate(geos)]}
        with mock.patch.object(agg, "http_get", return_value=json.dumps(data)):
            kept = [j["company"] for j in agg.check_jobicy("2026-11-01")]
        self.assertEqual(kept, ["UK", "Singapore", "", "Anywhere"])


if __name__ == "__main__":
    unittest.main()
