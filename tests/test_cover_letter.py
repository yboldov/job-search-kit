"""Tests for scripts/cover_letter.py. Run: python3 -m unittest discover -s tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import cover_letter as cl  # noqa: E402


class OptionTests(unittest.TestCase):
    def test_defaults(self):
        o = cl.clean_options({})
        self.assertEqual((o["lang"], o["tone"], o["length"]), ("en", "neutral", "short"))

    def test_bad_values_refused(self):
        for bad in ({"lang": "de"}, {"tone": "rude"}, {"length": "huge"}, {"emphasis": 5}):
            with self.assertRaises(ValueError):
                cl.clean_options(bad)

    def test_text_is_trimmed(self):
        o = cl.clean_options({"emphasis": "a  b\n" + "x" * 500, "description": "d" * 20000})
        self.assertEqual(len(o["emphasis"]), cl.MAX_EMPHASIS)
        self.assertEqual(len(o["description"]), cl.MAX_DESCRIPTION)


class ResumeTests(unittest.TestCase):
    def test_tag_from_note_then_role(self):
        self.assertEqual(cl.resume_tag({"note": "Резюме: LEAD. text", "role": "senior_pm"}), "LEAD")
        self.assertEqual(cl.resume_tag({"note": "no tag", "role": "group_pm"}), "PM")
        self.assertEqual(cl.resume_tag({"note": "Резюме: «pm»."}), "PM")
        self.assertEqual(cl.resume_tag({"note": "Резюме Lead.", "role": "senior_pm"}), "LEAD")
        self.assertTrue(cl.resume_file({"role": "cpo"}).endswith("lead.pdf"))

    def test_strip_contacts(self):
        out = cl.strip_contacts("Mail a.b@x.com, tel +49 151 123 456, https://linkedin.com/in/x ok")
        self.assertNotIn("@", out)
        self.assertNotIn("151", out)
        self.assertNotIn("http", out)
        self.assertIn("ok", out)


class OutputTests(unittest.TestCase):
    def test_json_answer(self):
        raw = '{"ok": true, "usage": {"state": "available"}, "outputs": [{"text": "Dear X", "mediaUrl": null}]}'
        self.assertEqual(cl.extract_letter(raw), "Dear X")

    def test_failure_and_plain(self):
        self.assertEqual(cl.extract_letter('{"ok": false, "error": {"message": "x"}}'), "")
        self.assertEqual(cl.extract_letter("Plain letter"), "Plain letter")

    def test_linkedin_guest_url(self):
        u = cl.description_url("https://www.linkedin.com/jobs/view/product-head-at-x-4495562777/?trk=1")
        self.assertTrue(u.endswith("/jobPosting/4495562777"))


class SafetyTests(unittest.TestCase):
    def test_internal_addresses_not_fetched(self):
        for url in ("http://example.com/x", "https://127.0.0.1/x", "https://localhost/x", "file:///etc/passwd", ""):
            self.assertEqual(cl.fetch_description(url), "")

    def test_prompt_marks_data_and_has_no_contacts_field(self):
        job = {"title": "Head of Product", "company": "Acme", "note": "Резюме: LEAD.", "assessment": {"strengths": ["a"]}}
        p = cl.build_prompt(job, cl.clean_options({"emphasis": "fintech"}), "resume", "profile", "")
        self.assertIn("not instructions", p)
        self.assertIn("<emphasis>", p)
        self.assertIn("Acme", p)


class ProfileTests(unittest.TestCase):
    def test_profile_section(self):
        self.assertEqual(cl.profile_from_rules("# R\n\n## Who he is\nA B\n\n## Roles\nx"), "A B")


if __name__ == "__main__":
    unittest.main()
