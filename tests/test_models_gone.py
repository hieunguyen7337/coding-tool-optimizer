import contextlib
import datetime
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
loader = importlib.machinery.SourceFileLoader("lane_stats_gone", os.path.join(ROOT, "bin", "lane-stats"))
stats = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(stats)

GONE_LINE = "pick: gemini gemini-4-hydrogen-medium: the CLI no longer lists this model"


class ModelsGoneTests(unittest.TestCase):
    def setUp(self):
        self.old_env = os.environ.copy()
        self.temp = os.path.join(os.path.dirname(__file__), ".models-gone-{}-{}".format(
            os.getpid(), uuid.uuid4().hex))
        os.mkdir(self.temp)
        self.state = os.path.join(self.temp, "lanes")
        os.makedirs(os.path.join(self.state, "runs"))
        for name in ("LANES_MODEL_CHECK", "LANES_CLI_CHECK", "USAGE_OPTIMIZER_MODE"):  # other modules set these at import
            os.environ.pop(name, None)
        os.environ.update({"LANES_STATE": self.state, "PYTHONUTF8": "1", "LANES_CODEX_BIN": "codex", "LANES_AGY_BIN": "agy", "CODEX_HOME": self.temp,
                           "LANES_ARMS": os.path.join(self.temp, "arms.json"),
                           "LANES_ARMS_LOCAL": os.path.join(self.temp, "arms.local.json"),
                           "LANES_MACHINE": "this-machine", "LANES_CONFIG": os.path.join(self.temp, "config")})
        # The fake models_cache.json Codex writes.
        with open(os.path.join(self.temp, "models_cache.json"), "w", encoding="utf-8") as stream:
            json.dump({"models": [{"slug": "luna"}, {"slug": "gpt-reserve", "visibility": "hide"}]}, stream)
        catalog = {
            "lanes": {"luna": {"model": "luna", "provider": "codex"},
                      "gemini": {"model": "gemini-4-hydrogen-medium", "provider": "gemini"}},
            "providers": {"codex": {"scarcity": 0.3}, "gemini": {"scarcity": 0.2}},
            "explore": {"min_runs": 2, "floor": 0.2, "half_life_days": 60, "shrink": 2.0,
                        "review_points": 0.01, "fix_points_per_minute": 0.003,
                        "targets": {"hard": 0.5},
                        "pace": {"low_pct": 60, "high_pct": 90, "low_factor": 0.25, "high_factor": 3.0},
                        "exclude_weekly_pct": 95, "exclude_5h_pct": 90, "claude_guard_pct": 85,
                        "lock": {"leaning_p": 0.5, "leaning_runs": 4, "locked_p": 0.8, "locked_runs": 8},
                        "measured_weight": 4, "measured_shrink": 4.0, "measured_min_n": 10},
            "arms": [{"lane": lane, "model": model, "effort": "medium", "status": status, "classes": ["hard"],
                      "weight": 1.0, "prior_pct": 0.1, "prior_usable": 0.7}
                     for lane, model, status in (("luna", "luna", "active"),
                                                 ("gemini", "gemini-4-hydrogen-medium", "active"),
                                                 ("gemini", "gemini-4-hydrogen-high", "manual"),
                                                 ("gemini", "gemini-new-high", "retired"))]}
        with open(os.environ["LANES_ARMS"], "w", encoding="utf-8") as stream:
            json.dump(catalog, stream)
        self.agy_out = "Fetching available models...\ngemini-new-high\tGemini New (High)\nclaude-sonnet-4-6\tSonnet\n"
        self.calls = []

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        shutil.rmtree(self.temp)

    def fake_run(self, command, **kwargs):
        # The fake agy: prints the list, or fails when self.agy_out is None.
        self.calls.append(command[0])
        if command[0] != "agy" or self.agy_out is None:
            raise FileNotFoundError(command[0])
        return subprocess.CompletedProcess(command, 0, self.agy_out, "")

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(stats, "read_live_usage", return_value={}), \
                mock.patch.object(stats.subprocess, "run", side_effect=self.fake_run), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = stats.main(list(args))
        self.assertEqual(code, 0, err.getvalue())
        return out.getvalue(), err.getvalue()

    def pick(self, seed, *extra):
        return self.cli("pick", "--class", "hard", "--no-usage", "--seed", str(seed), *extra)

    def cache_path(self):
        return os.path.join(self.state, "cli-models.json")

    def test_pick_skips_arm_the_cli_dropped_with_one_line(self):
        for seed in range(12):
            out, err = self.pick(seed)
            self.assertNotIn("arm  gemini", out)
            self.assertIn("luna", out)
            self.assertEqual(err.count(GONE_LINE), 1, err)
        with open(self.cache_path(), encoding="utf-8") as stream:
            cache = json.load(stream)
        self.assertEqual(cache["gemini"]["models"], ["claude-sonnet-4-6", "gemini-new-high"])
        self.assertEqual(cache["codex"]["models"], ["gpt-reserve", "luna"])
        self.assertIn("read_at", cache["gemini"])

    def test_json_pick_stays_one_document(self):
        out, err = self.pick(1, "--json")
        self.assertEqual(json.loads(out)["arms"], ["luna/luna/medium"])
        self.assertNotIn("no longer lists", err)

    def test_listed_model_is_drawn(self):
        self.agy_out = "gemini-4-hydrogen-medium\tGemini 3.8 Flash\n"
        seen = set()
        for seed in range(30):
            out, err = self.pick(seed)
            self.assertNotIn("no longer lists", err)
            seen.add("arm  gemini" in out)
        self.assertEqual(seen, {True, False})

    def test_failed_read_is_not_an_empty_list(self):
        self.agy_out = None
        seen = set()
        for seed in range(30):
            out, err = self.pick(seed)
            self.assertNotIn("no longer lists", err)
            seen.add("arm  gemini" in out)
        self.assertIn(True, seen)
        with open(self.cache_path(), encoding="utf-8") as stream:
            self.assertNotIn("gemini", json.load(stream))
        # An agy that lists nothing, or exits non-zero, is a failed read too.
        self.agy_out = "Fetching available models...\n"
        with mock.patch.object(stats.subprocess, "run", side_effect=self.fake_run):
            self.assertEqual(stats.read_cli_models(["gemini"]), {})

    def test_cache_is_reused_for_24_hours_then_read_again(self):
        with mock.patch.object(stats.subprocess, "run", side_effect=self.fake_run):
            now = stats.parse_time("2026-12-16T00:00:00Z")
            stats.cached_cli_models(["gemini"], now)
            stats.cached_cli_models(["gemini"], now + datetime.timedelta(hours=23))
            self.assertEqual(self.calls, ["agy"])
            self.agy_out = "gemini-4-hydrogen-medium\tBack\n"
            listed = stats.cached_cli_models(["gemini"], now + datetime.timedelta(hours=25))
        self.assertEqual(self.calls, ["agy", "agy"])
        self.assertEqual(listed, {"gemini": {"gemini-4-hydrogen-medium"}})

    def test_only_a_provider_with_a_drawable_arm_is_read(self):
        self.pick(1, "--exclude", "gemini")
        self.assertEqual(self.calls, [])
        with open(self.cache_path(), encoding="utf-8") as stream:
            self.assertEqual(list(json.load(stream)), ["codex"])

    def test_model_check_off(self):
        os.environ["LANES_MODEL_CHECK"] = "off"
        seen = set()
        for seed in range(30):
            out, err = self.pick(seed)
            self.assertNotIn("no longer lists", err)
            seen.add("arm  gemini" in out)
        self.assertIn(True, seen)
        self.assertEqual(self.calls, [])
        self.assertFalse(os.path.exists(self.cache_path()))

    def test_arms_discover_lists_gone_arms(self):
        out, _ = self.cli("arms", "--discover")
        self.assertIn("gone: gemini gemini gemini-4-hydrogen-medium medium (active)", out)
        self.assertIn("gone: gemini gemini gemini-4-hydrogen-high medium (manual)", out)
        # A retired arm is not reported, and a model the CLI lists is not gone.
        self.assertNotIn("gone: gemini gemini gemini-new-high", out)
        self.assertNotIn("gone: codex", out)
        out, _ = self.cli("arms", "--discover", "--json")
        gone = json.loads(out)["gone"]
        self.assertEqual([(row["model"], row["status"]) for row in gone],
                         [("gemini-4-hydrogen-medium", "active"), ("gemini-4-hydrogen-high", "manual")])
        self.assertNotIn("gone", json.loads(self.cli("arms", "--json")[0]))

    def test_grok_listing(self):
        text = "You are logged in with grok.com.\n\nDefault model: grok-4.7\n\nAvailable models:\n  * grok-4.7 (default)\n  grok-5\n"
        with mock.patch.object(stats.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, text, "")):
            self.assertEqual(stats.grok_models(), ["grok-4.7", "grok-5"])
        signed_out = "You are not authenticated.\n\nAvailable models:\n  * grok-4.7 (default)\n"
        with mock.patch.object(stats.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, signed_out, "")):
            self.assertIsNone(stats.grok_models())


if __name__ == "__main__":
    unittest.main()
