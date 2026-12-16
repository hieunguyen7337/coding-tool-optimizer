"""The brief lint of bin/lane: a credential-looking string refuses the run, missing parts and unvalidated data files warn.

Run: python tests/test_brief_lint.py -v
"""
import glob
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_lane as tl  # noqa: E402  (its fixture: fake CLIs, temp workspace; its own tests are not collected here)

lane = tl.lane

FULL_BRIEF = (
    "# Goal\nDone means the lint runs.\n# Scope\nFiles in scope: bin/lane.\n"
    "# Constraints\nVerifier: python tests/test_x.py\n# Return contract\nReport the files changed.\n"
)


class BriefLintFunctionTests(unittest.TestCase):
    def test_full_brief_passes_with_plain_words_or_headings(self):
        self.assertEqual(lane.brief_lint(FULL_BRIEF), ([], []))
        plain = "The objective is x. Edit these files. Test it by running y. Reply when done."
        self.assertEqual(lane.brief_lint(plain), ([], []))

    def test_each_missing_part_warns_once(self):
        _, warnings = lane.brief_lint("Hello there.")
        self.assertEqual(warnings, ["brief has no goal", "brief has no scope",
                                    "brief has no constraints with a verifier command",
                                    "brief has no return contract"])
        _, warnings = lane.brief_lint("GOAL: x. SCOPE: y. VERIFIER: z.")
        self.assertEqual(warnings, ["brief has no return contract"])

    def test_data_file_without_validator_warns(self):
        text = FULL_BRIEF + "Write findings.jsonl with one object per line.\n"
        self.assertEqual(len(lane.brief_lint(text)[1]), 1)
        self.assertIn("validator", lane.brief_lint(text)[1][0])
        for ok in ("Check it with jq .", "python -m json.tool", "validate the file", "read it with json.loads",
                   "parse it with csv.reader"):
            self.assertEqual(lane.brief_lint(text + ok + "\n")[1], [], ok)
        self.assertEqual(len(lane.brief_lint(FULL_BRIEF + "Write out.csv\n")[1]), 1)
        self.assertEqual(lane.brief_lint(FULL_BRIEF)[1], [])

    def test_credential_lines_are_found_with_a_kind_and_never_the_text(self):
        for line, kind in (("key sk-abcdef123456", "key or token prefix"),
                           ("a ghp_" + "aB3" * 12 + " b", "key or token prefix"),
                           ("xoxb-1234567890-abcdef", "key or token prefix"),
                           ("AKIA" + "ABCD1234" * 2, "key or token prefix"),
                           ("-----BEGIN RSA PRIVATE KEY-----", "private key block"),
                           ("-----BEGIN PRIVATE KEY-----", "private key block"),
                           ("see https://user:hunter2@host/x", "password in a URL"),
                           ("z" * 20 + "9" * 20, "long key-like string")):
            secrets, _ = lane.brief_lint("fine line\n" + line + "\n")
            self.assertEqual(secrets, [(2, kind)], line)
        self.assertEqual(lane.brief_lint(FULL_BRIEF)[0], [])

    def test_plain_words_hashes_paths_and_noreply_pass(self):
        for line in ("A 40-char SHA " + "ab12" * 10, "uuid 123e4567-e89b-12d3-a456-426614174000",
                     "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>",
                     "token secret password credential cookie authorization api key bearer",
                     "tests/test_" + "abcdefghij1" * 4 + ".py", "https://example.com/" + "aB3" * 15,
                     "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "short key abc123",
                     "run 20261216-011039-sonnet-launch-fix", "gemini_4_hydrogen_high_medium_low_2026"):
            secrets, warnings = lane.brief_lint(FULL_BRIEF + line + "\n")
            self.assertEqual(secrets, [], line)
            self.assertEqual(warnings, [], line)

    def test_email_only_warns_and_noreply_does_not(self):
        secrets, warnings = lane.brief_lint(FULL_BRIEF + "mail me@example.com\n")
        self.assertEqual(secrets, [])
        self.assertEqual(warnings, ["brief holds an e-mail address on line 9"])
        self.assertEqual(lane.brief_lint(FULL_BRIEF + "<noreply@anthropic.com>\n"), ([], []))


class BriefLintRunTests(unittest.TestCase):
    write = tl.LaneTests.write
    read_json = tl.LaneTests.read_json
    install_cli = tl.LaneTests.install_cli
    run_lane = tl.LaneTests.run_lane

    def setUp(self):
        tl.LaneTests.setUp(self)
        self.env.pop("LANES_BRIEF_LINT", None)  # the fixture turns the lint off; these tests are about it

    def meta(self):
        paths = glob.glob(os.path.join(self.state, "runs", "*", "meta.json"))
        self.assertEqual(len(paths), 1, paths)
        return self.read_json(paths[0])

    def test_passing_brief_runs_quietly_and_records_an_empty_lint(self):
        self.write(self.brief, FULL_BRIEF)
        result = self.run_lane("haiku")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("warning: brief", result.stderr)
        self.assertEqual(self.meta()["brief_lint"], [])

    def test_warnings_print_and_land_in_meta(self):
        self.write(self.brief, "Edit worker.txt please.\n")
        result = self.run_lane("haiku")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: brief has no goal", result.stderr)
        self.assertIn("warning: brief has no return contract", result.stderr)
        self.assertIn("brief has no goal", self.meta()["brief_lint"])

    def test_lint_runs_on_a_dry_run_too(self):
        self.write(self.brief, "Edit worker.txt please.\n")
        result = self.run_lane("haiku", ["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: brief has no goal", result.stderr)

    def test_credential_refuses_with_line_and_kind_but_not_the_text(self):
        secret = "sk-" + "Zq9Xv" * 4
        self.write(self.brief, FULL_BRIEF + "Use " + secret + " to log in.\n")
        result = self.run_lane("haiku")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("line 9", result.stderr)
        self.assertIn("key or token prefix", result.stderr)
        self.assertNotIn(secret, result.stderr + result.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.state, "runs")))

    def test_switches_skip_the_lint(self):
        self.write(self.brief, "Use sk-" + "Zq9Xv" * 4 + " now.\n")
        for extra, env in (((), {"LANES_BRIEF_LINT": "off"}), (["--no-brief-lint"], None)):
            edited = os.path.join(self.workspace, "worker.txt")
            if os.path.exists(edited):
                os.remove(edited)  # the fake worker's edit must be new each time, or the run is NOOP (exit 3)
            result = self.run_lane("haiku", extra, env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("warning: brief", result.stderr)
        for path in glob.glob(os.path.join(self.state, "runs", "*", "meta.json")):
            self.assertNotIn("brief_lint", self.read_json(path))


if __name__ == "__main__":
    unittest.main()
