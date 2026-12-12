"""agy (Gemini) usage: `agy usage --json` parse in bin/usage-status and the gemini-latest.json cache."""

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_script(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(ROOT, "bin", filename))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


usage = load_script("usage_status_agy", "usage-status")

AGY_JSON = {
    "command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.97, "reset_time": "2026-12-12T15:04:00Z"},
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.99,
             "reset_time": "2026-12-19T10:04:00Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "other-weekly", "window": "weekly", "remaining_fraction": 0.9,
             "reset_time": "2026-12-19T10:04:00Z"}]},
    ]}},
    "usage": {"total_tokens": 0, "num_turns": 0},
}


def completed(payload):
    return subprocess.CompletedProcess([], 0, json.dumps(payload), "")


class AgyUsageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def read(self, payload):
        with mock.patch.object(usage.shutil, "which", return_value="agy"), \
                mock.patch.object(usage.subprocess, "run", return_value=completed(payload)) as run:
            result, line = usage.agy_section()
        return result, line, run

    def test_json_form_is_used_and_buckets_carry_their_group(self):
        result, line, run = self.read(AGY_JSON)
        self.assertEqual(run.call_args[0][0], ["agy", "usage", "--json"])
        by_id = {bucket["id"]: bucket for bucket in result["buckets"]}
        self.assertEqual(set(by_id), {"gemini-5h", "gemini-weekly", "other-weekly"})
        self.assertAlmostEqual(by_id["gemini-5h"]["used_percentage"], 3.0)
        self.assertAlmostEqual(by_id["gemini-weekly"]["used_percentage"], 1.0)
        self.assertEqual(by_id["gemini-weekly"]["window"], "weekly")
        self.assertEqual(by_id["gemini-weekly"]["group"], "Gemini Models")
        self.assertEqual(by_id["other-weekly"]["group"], "Claude and GPT models")
        self.assertTrue(by_id["gemini-5h"]["reset_time"])
        self.assertFalse(result["warning"])
        self.assertNotIn("WARNING", line)

    def test_nonzero_token_counts_keep_the_billed_warning(self):
        payload = dict(AGY_JSON, usage={"total_tokens": 12, "num_turns": 1})
        result, line, _ = self.read(payload)
        self.assertTrue(result["warning"])
        self.assertIn("WARNING", line)

    def test_refresh_writes_the_cache_atomically_and_prints_nothing(self):
        directory = os.path.join(self.temp.name, "usage")
        with mock.patch.object(usage.shutil, "which", return_value="agy"), \
                mock.patch.object(usage.subprocess, "run", return_value=completed(AGY_JSON)):
            cache = usage.gemini_refresh(directory)
        with open(os.path.join(directory, "gemini-latest.json"), encoding="utf-8") as handle:
            written = json.load(handle)
        self.assertEqual(written, cache)
        self.assertEqual(written["status"], "ok")
        self.assertTrue(written["observed_at"].endswith("Z"))
        self.assertEqual(len(written["buckets"]), 3)
        self.assertEqual([name for name in os.listdir(directory)], ["gemini-latest.json"])

    def test_refresh_without_agy_records_no_cli_and_a_failure_records_error(self):
        directory = os.path.join(self.temp.name, "usage")
        with mock.patch.object(usage.shutil, "which", return_value=None):
            self.assertEqual(usage.gemini_refresh(directory)["status"], "no_cli")
        with mock.patch.object(usage.shutil, "which", return_value="agy"), \
                mock.patch.object(usage.subprocess, "run", side_effect=OSError("boom")):
            self.assertEqual(usage.gemini_refresh(directory)["status"], "error")

    def test_a_fresh_lock_skips_the_refresh(self):
        directory = os.path.join(self.temp.name, "usage")
        os.makedirs(directory)
        open(os.path.join(directory, "gemini-refresh.lock"), "w").close()
        with mock.patch.object(usage.subprocess, "run") as run:
            self.assertIsNone(usage.gemini_refresh(directory))
        run.assert_not_called()

    def test_codex_line_notes_a_skipped_plan(self):
        cache = {"status": "ok", "source": "live", "plan_type": "free", "windows": [], "reading_at": None}
        directory = self.temp.name
        with open(os.path.join(directory, "codex-latest.json"), "w", encoding="utf-8") as handle:
            json.dump(dict(cache, observed_at=usage.dt.datetime.now(usage.UTC).isoformat()), handle)
        now = usage.dt.datetime.now(usage.UTC)
        with mock.patch.object(usage, "codex_ttl", return_value=10 ** 9):
            _, line = usage.codex_section(self.temp.name, now, directory, no_live=False)
        self.assertIn("free plan: left out of picks and the statusline", line)


if __name__ == "__main__":
    unittest.main()
