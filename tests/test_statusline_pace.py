import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATUSLINE = os.path.join(ROOT, "bin", "claude-statusline")
UTC = dt.timezone.utc
WEEK_MINUTES = 7 * 24 * 60
YELLOW = "\x1b[33m"
RED = "\x1b[31m"
GREEN = "\x1b[32m"
DIM = "\x1b[2m"
USE = " utilization"
RESET = "\x1b[0m"
WK = DIM + "wk" + RESET + " "


def load_statusline():
    loader = importlib.machinery.SourceFileLoader("claude_statusline_pace_tested", STATUSLINE)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


statusline = load_statusline()


def resets_for_pace(now, length_minutes, pace):
    # Remaining share is (100 − pace) percent of the window, in whole seconds, so the
    # elapsed share rounds to `pace` at `now`.
    length_seconds = int(length_minutes * 60)
    remaining = length_seconds * (100 - pace) // 100
    return now + dt.timedelta(seconds=remaining)


def iso(when):
    return when.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class StatuslinePaceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.usage = os.path.join(self.root, "usage")
        os.makedirs(self.usage)
        os.makedirs(os.path.join(self.root, ".claude"))
        self.arms = os.path.join(self.root, "arms.json")
        with open(self.arms, "w", encoding="utf-8") as handle:
            json.dump({"explore": {"mode": "auto", "modes": {"saving_pct": 110, "utilization_pct": 90}}}, handle)
        self.env = dict(os.environ)
        self.env.update({
            "HOME": self.root,
            "USERPROFILE": self.root,
            "TMPDIR": self.root,
            "CLAUDE_USAGE_DIR": self.usage,
            "CLAUDE_CONFIG_DIR": os.path.join(self.root, ".claude"),
            "CODEX_HOME": os.path.join(self.root, "codex"),
            "LANES_STATE": os.path.join(self.root, "state"),
            "USAGE_OPTIMIZER_CODEX": "off", "USAGE_OPTIMIZER_GEMINI": "off",
            "USAGE_OPTIMIZER_CODEX_BIN": os.path.join(self.root, "missing-codex"),
            "USAGE_OPTIMIZER_CLAUDE_JSON": "off",
            "USAGE_OPTIMIZER_KIT_LABEL": "off",
            "USAGE_OPTIMIZER_TURNS": "off",
            "USAGE_OPTIMIZER_UPDATE_CHECK": "off",
            "USAGE_OPTIMIZER_TZ": "UTC",
            "NO_COLOR": "1",
            "LANES_ARMS": self.arms, "LANES_ARMS_LOCAL": os.path.join(self.root, "none.json"),
            "LANES_CONFIG": os.path.join(self.root, "lanes-config"),
        })
        self.env.pop("USAGE_OPTIMIZER_MODE", None)
        for key in ("COLUMNS", "USAGE_OPTIMIZER_PACE", "USAGE_OPTIMIZER_COLOR",
                    "USAGE_OPTIMIZER_POLICY"):
            self.env.pop(key, None)
        self.now = dt.datetime.now(UTC).replace(microsecond=0)

    def shown_reset(self, when, weekly):
        # Format with the same zone the status line uses (UTC here), not the machine's zone.
        previous = os.environ.get("USAGE_OPTIMIZER_TZ")
        os.environ["USAGE_OPTIMIZER_TZ"] = "UTC"
        try:
            return statusline._format_reset(iso(when), weekly)
        finally:
            if previous is None:
                os.environ.pop("USAGE_OPTIMIZER_TZ", None)
            else:
                os.environ["USAGE_OPTIMIZER_TZ"] = previous

    def run_statusline(self, data, **env):
        run_env = dict(self.env, **env)
        if env.get("NO_COLOR") == "":
            run_env.pop("NO_COLOR")
        result = subprocess.run(
            [sys.executable, "-X", "utf8", STATUSLINE], input=json.dumps(data), text=True,
            encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=run_env, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def claude_data(self, five=9, week=23, five_at=None, week_at=None, scoped=None):
        five_at = five_at or (self.now + dt.timedelta(hours=3))
        week_at = week_at or resets_for_pace(self.now, WEEK_MINUTES, 31)
        limits = {
            "five_hour": {"used_percentage": five, "resets_at": iso(five_at)},
            "seven_day": {"used_percentage": week, "resets_at": iso(week_at)},
        }
        if scoped is not None:
            limits["limits"] = scoped
        return {"session_id": "s1", "model": {"display_name": "Opus 5.5"},
                "effort": {"level": "xhigh"}, "rate_limits": limits,
                "cost": {"total_cost_usd": 1.0}}

    def write_codex(self, windows, **extra):
        stamp = iso(self.now)
        cache = {"observed_at": stamp, "reading_at": stamp, "status": "ok", "windows": windows,
                 "reached": None, "ordinary_usage_allowed": True}
        cache.update(extra)
        with open(os.path.join(self.usage, "codex-latest.json"), "w", encoding="utf-8") as handle:
            json.dump(cache, handle)

    def test_pace_percent_is_the_elapsed_share_as_a_whole_percent(self):
        now = dt.datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
        self.assertEqual(statusline._pace_percent(resets_for_pace(now, WEEK_MINUTES, 31), WEEK_MINUTES, now), 31)
        self.assertEqual(statusline._pace_percent(resets_for_pace(now, WEEK_MINUTES, 52), WEEK_MINUTES, now), 52)
        self.assertEqual(statusline._pace_percent(resets_for_pace(now, 1440, 50), 1440, now), 50)
        # Same rounding as the used percent: int(round), half to even.
        self.assertEqual(statusline._pace_percent(resets_for_pace(now, WEEK_MINUTES, 30) - dt.timedelta(
            seconds=WEEK_MINUTES * 60 // 200), WEEK_MINUTES, now), 30)
        self.assertEqual(statusline._pace_percent(now + dt.timedelta(minutes=WEEK_MINUTES), WEEK_MINUTES, now), 0)
        self.assertEqual(statusline._pace_percent(now + dt.timedelta(minutes=WEEK_MINUTES + 90), WEEK_MINUTES, now), 0)
        self.assertIsNone(statusline._pace_percent(now, WEEK_MINUTES, now))
        self.assertIsNone(statusline._pace_percent(now - dt.timedelta(minutes=1), WEEK_MINUTES, now))
        self.assertIsNone(statusline._pace_percent("not-a-date", WEEK_MINUTES, now))
        self.assertIsNone(statusline._pace_percent(resets_for_pace(now, WEEK_MINUTES, 31), None, now))
        self.assertIsNone(statusline._pace_percent(resets_for_pace(now, WEEK_MINUTES, 31), 0, now))
        self.assertEqual(statusline._pace_marker(40, 31), " (pace 129%)")
        self.assertEqual(statusline._pace_marker(40.4, 31), " (pace 130%)")
        self.assertEqual(statusline._pace_marker(41, 31), " (pace 132%)")
        self.assertEqual(statusline._pace_marker(10, 0), " (pace 200%)")
        self.assertEqual(statusline._pace_marker(9, 0), " (pace 180%)")
        self.assertEqual(statusline._pace_marker("nope", 31), "")
        self.assertEqual(statusline._pace_marker(23, None), "")

    def test_weekly_windows_show_the_marker_and_five_hour_windows_the_number_only(self):
        week_at = resets_for_pace(self.now, WEEK_MINUTES, 31)
        five_at = self.now + dt.timedelta(hours=3)
        fable_at = resets_for_pace(self.now, WEEK_MINUTES, 31)
        scoped = [{"kind": "weekly_scoped", "name": "Fable", "used_percentage": 7,
                   "resets_at": iso(fable_at)}]
        lines = self.run_statusline(self.claude_data(five_at=five_at, week_at=week_at, scoped=scoped))
        # 5h: 2 of 5 hours gone (40%), 9% used: pace 22%, with no mode word after it.
        self.assertEqual(lines[1], ("Claude 5h 9% (pace 22%) resets {} · wk 23% (pace 74%) resets {} · "
                         "Fable 7% resets {} · utilization").format(
                             self.shown_reset(five_at, False), self.shown_reset(week_at, True),
                             self.shown_reset(fable_at, True)))
        self.assertNotRegex(lines[1], r"5h \d+% \(pace \d+%\) (utilization|use|ahead|saving)")
        self.assertNotIn("Fable 7% (pace", lines[1])

        day_at = resets_for_pace(self.now, 1440, 50)
        codex_week = resets_for_pace(self.now, WEEK_MINUTES, 52)
        codex_five = self.now + dt.timedelta(hours=4)
        self.write_codex([
            {"label": "5h", "window_minutes": 300, "used_percent": 3, "resets_at": iso(codex_five)},
            {"label": "weekly", "window_minutes": WEEK_MINUTES, "used_percent": 37,
             "resets_at": iso(codex_week)},
            {"label": "daily", "window_minutes": 1440, "used_percent": 10, "resets_at": iso(day_at)},
        ])
        codex_part = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_CODEX="auto")[2]
        self.assertEqual(codex_part, ("Codex 5h 3% (pace 15%) resets {} · wk 37% (pace 71%) resets {} · "
                         "1d 10% (pace 20%) resets {} · utilization").format(
                             self.shown_reset(codex_five, False), self.shown_reset(codex_week, True),
                             self.shown_reset(day_at, True)))
        self.assertNotRegex(codex_part, r"5h \d+% \(pace \d+%\) (utilization|use|ahead|saving)")

        self.write_codex([{"label": "weekly", "used_percent": 36, "resets_at": iso(codex_week)}])
        missing = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_CODEX="auto")[2]
        self.assertEqual(missing, "Codex wk 36% resets {}".format(self.shown_reset(codex_week, True)))
        self.assertNotIn("(pace", missing)

    def test_five_hour_number_keeps_the_absolute_colour_and_no_mode_word(self):
        color = dict(NO_COLOR="", USAGE_OPTIMIZER_COLOR="on")
        # 4 of 5 hours gone (80%): 85% used is pace 106%, yet the 5h bar stays on the 80/95 rule.
        five_at = self.now + dt.timedelta(hours=1)
        line = self.run_statusline(self.claude_data(five=85, five_at=five_at), **color)[1]
        self.assertIn(YELLOW + "85%" + RESET + " (pace 106%) " + DIM + "resets ", line)
        line = self.run_statusline(self.claude_data(five=40, five_at=five_at), **color)[1]
        self.assertIn("5h" + RESET + " 40% (pace 50%) " + DIM + "resets ", line)
        self.assertNotIn(GREEN + "40%", line)

    def test_a_five_hour_window_over_its_pace_puts_the_cli_in_saving(self):
        # Week 23% at 31% gone (pace 74%: utilization) but 5h 60% at 40% gone (pace 150%): the stricter wins.
        line = self.run_statusline(self.claude_data(five=60))[1]
        self.assertIn("5h 60% (pace 150%) resets", line)
        self.assertTrue(line.endswith(" · saving"), line)
        # 5h ahead but under 110% (pace 105%): normal, not utilization.
        self.assertTrue(self.run_statusline(self.claude_data(five=42))[1].endswith(" · normal"))

    def week_line(self, used, pace=50, **env):
        week_at = resets_for_pace(self.now, WEEK_MINUTES, pace)
        return self.run_statusline(self.claude_data(week=used, week_at=week_at), **env)[1]

    def test_no_hot_marker_any_more(self):
        self.assertNotIn("hot", self.week_line(80, 31))

    def test_each_band_colours_the_percent_and_names_the_mode(self):
        color = dict(NO_COLOR="", USAGE_OPTIMIZER_COLOR="on")
        # ratio 90 (not above 90): green, 100 and 105: yellow side, 110: red, between 90 and 100: plain.
        green = self.week_line(45, **color)
        # The band colours the weekly percent; the row ends with the CLI's status (from 2026-12-13.2).
        self.assertIn(WK + GREEN + "45%" + RESET + " (pace 90%) " + DIM + "resets ", green)
        self.assertTrue(green.endswith(" · " + GREEN + "utilization" + RESET), green)
        plain = self.week_line(47, **color)
        self.assertIn("wk" + RESET + " 47% (pace 94%) " + DIM + "resets ", plain)
        self.assertTrue(plain.endswith(" · normal"), plain)
        self.assertNotIn("utilization", plain)
        yellow = self.week_line(52, **color)
        self.assertIn(WK + YELLOW + "52%" + RESET + " (pace 104%) " + DIM + "resets ", yellow)
        self.assertTrue(yellow.endswith(" · normal"), yellow)
        red = self.week_line(56, **color)
        self.assertIn(WK + RED + "56%" + RESET + " (pace 112%) " + DIM + "resets ", red)
        self.assertTrue(red.endswith(" · " + RED + "saving" + RESET), red)
        # The edges, on the band rule itself: 90 green, above 90 plain, 100 yellow, 110 red, elapsed floored at 5%.
        band = statusline._pace_band
        self.assertEqual([band(45, 50), band(46, 50), band(49.9, 50), band(50, 50), band(54.9, 50), band(55, 50)],
                         ["green", None, None, "yellow", "yellow", "red"])
        self.assertEqual(band(5, 0), "yellow")
        self.assertEqual(band(5, 1), band(5, 5))
        self.assertIsNone(band(5, None))

    def test_used_at_95_stays_red_whatever_the_ratio(self):
        color = dict(NO_COLOR="", USAGE_OPTIMIZER_COLOR="on")
        line = self.week_line(96, pace=99, **color)
        self.assertIn(WK + RED + "96%" + RESET, line)
        # 96 over 99 is ratio 97 (plain band) yet the limit is near: the percent is red, the label is absent.
        self.assertNotIn("utilization", line)
        self.assertTrue(line.endswith(" · normal"), line)
        line = self.week_line(96, pace=20, **color)
        self.assertIn(WK + RED + "96%" + RESET + " (pace 480%) " + DIM + "resets ", line)
        self.assertTrue(line.endswith(" · " + RED + "saving" + RESET), line)

    def test_fixed_mode_shows_its_own_label_and_keeps_the_ratio_colour(self):
        color = dict(NO_COLOR="", USAGE_OPTIMIZER_COLOR="on")
        line = self.week_line(56, USAGE_OPTIMIZER_MODE="utilization", **color)
        # A fixed setting names its own mode, in that mode's colour; the percent keeps the ratio's colour.
        self.assertIn(WK + RED + "56%" + RESET + " (pace 112%) " + DIM + "resets ", line)
        self.assertTrue(line.endswith(" · " + GREEN + "utilization (set)" + RESET), line)
        self.assertNotIn(" saving", line)
        self.assertIn("saving (set)", self.week_line(20, USAGE_OPTIMIZER_MODE="saving"))
        self.assertTrue(self.week_line(47, USAGE_OPTIMIZER_MODE="default").endswith(" · normal (set)"))
        os.makedirs(os.path.join(self.root, "lanes-config"))
        with open(os.path.join(self.root, "lanes-config", "mode"), "w", encoding="utf-8") as handle:
            handle.write("saving  # note\n")
        self.assertIn("saving (set)", self.week_line(20))
        # auto in the environment hands the label back to the ratio.
        self.assertTrue(self.week_line(20, USAGE_OPTIMIZER_MODE="auto").endswith(" · utilization"))

    def test_catalog_thresholds_are_read(self):
        with open(self.arms, "w", encoding="utf-8") as handle:
            json.dump({"explore": {"mode": "auto", "modes": {"saving_pct": 150, "utilization_pct": 50}}}, handle)
        self.assertIn("(pace 80%) resets", self.week_line(40))
        self.assertTrue(self.week_line(40).endswith(" · normal"))
        self.assertTrue(self.week_line(60).endswith(" · normal"))
        self.assertTrue(self.week_line(80).endswith(" · saving"))
        self.assertTrue(self.week_line(20).endswith(" · utilization"))

    def test_no_color_keeps_the_label_text(self):
        line = self.week_line(23, 31)
        self.assertNotIn("\x1b", line)
        self.assertIn("wk 23% (pace 74%) resets", line)
        self.assertTrue(line.endswith(" · utilization"), line)

    def test_pace_off_restores_the_absolute_rule(self):
        color = dict(NO_COLOR="", USAGE_OPTIMIZER_COLOR="on", USAGE_OPTIMIZER_PACE="off")
        line = self.week_line(85, 20, **color)
        self.assertIn(WK + YELLOW + "85%" + RESET + " " + DIM + "resets ", line)
        self.assertNotIn("pace", line)
        self.assertNotIn("saving", line)
        self.assertNotIn(GREEN, self.week_line(23, 31, **color))

    def test_narrow_width_shows_the_short_word_before_pace_goes(self):
        week_at = resets_for_pace(self.now, WEEK_MINUTES, 31)
        five_at = self.now + dt.timedelta(hours=3)
        data = self.claude_data(five_at=five_at, week_at=week_at)
        full = "Claude 5h 9% (pace 22%) resets {} · wk 23% (pace 74%) resets {} · utilization".format(
            self.shown_reset(five_at, False), self.shown_reset(week_at, True))
        short = full.replace("utilization", "use")
        # The pace numbers go before the status word does.
        nopace = "Claude 5h 9% resets {} · wk 23% resets {} · use".format(
            self.shown_reset(five_at, False), self.shown_reset(week_at, True))
        self.assertEqual(self.run_statusline(data, COLUMNS=str(len(full) + 2))[1], full)
        self.assertEqual(self.run_statusline(data, COLUMNS=str(len(full) + 1))[1], short)
        self.assertEqual(self.run_statusline(data, COLUMNS=str(len(short) + 2))[1], short)
        self.assertEqual(self.run_statusline(data, COLUMNS=str(len(short) + 1))[1], nopace)
        # Dropping pace keeps the colour of the percent.
        coloured = self.run_statusline(data, COLUMNS=str(len(short) + 1), NO_COLOR="",
                                       USAGE_OPTIMIZER_COLOR="on")[1]
        self.assertIn(WK + GREEN + "23%" + RESET + " " + DIM + "resets", coloured)

    def test_pace_text_stays_plain_when_the_used_percent_is_coloured(self):
        week_at = resets_for_pace(self.now, WEEK_MINUTES, 80)
        codex_at = resets_for_pace(self.now, WEEK_MINUTES, 31)
        self.write_codex([{"label": "weekly", "window_minutes": WEEK_MINUTES, "used_percent": 96,
                           "resets_at": iso(codex_at)}])
        lines = self.run_statusline(self.claude_data(week=85, week_at=week_at),
                                    USAGE_OPTIMIZER_CODEX="auto", NO_COLOR="", USAGE_OPTIMIZER_COLOR="on")
        line = "\n".join(lines[1:])
        # 85 over 80 is ratio 106: yellow, and the label shares the colour.
        self.assertIn(YELLOW + "85%" + RESET + " (pace 106%) " + DIM + "resets ", line)
        self.assertIn(RED + "96%" + RESET + " (pace 310%) " + DIM + "resets ", line)
        self.assertIn(" · " + RED + "saving" + RESET, line)
        for marker in re.findall(r"\(pace [^)]*\)", line):
            self.assertNotIn("\x1b", marker)
        plain = self.run_statusline(self.claude_data(week=85, week_at=week_at),
                                    USAGE_OPTIMIZER_COLOR="off")[1]
        self.assertNotIn("\x1b", plain)
        self.assertIn("wk 85% (pace 106%) resets", plain)
        self.assertTrue(plain.endswith(" · normal"), plain)

    def test_narrow_line_drops_pace_before_resets(self):
        five_at = self.now + dt.timedelta(hours=3)
        week_at = resets_for_pace(self.now, WEEK_MINUTES, 31)
        codex_five = self.now + dt.timedelta(hours=4)
        codex_week = resets_for_pace(self.now, WEEK_MINUTES, 52)
        self.write_codex([
            {"label": "5h", "window_minutes": 300, "used_percent": 3, "resets_at": iso(codex_five)},
            {"label": "weekly", "window_minutes": WEEK_MINUTES, "used_percent": 37,
             "resets_at": iso(codex_week)},
        ])
        data = self.claude_data(five_at=five_at, week_at=week_at)
        def row(prefix, five, five_pace, five_at, week_pct, pace, week_at, word):
            tail = " (pace {}%)".format(pace) if pace else ""
            five_tail = " (pace {}%)".format(five_pace) if pace else ""
            return "{} 5h {}%{} resets {} · wk {}%{} resets {}{}".format(
                prefix, five, five_tail, self.shown_reset(five_at, False), week_pct, tail,
                self.shown_reset(week_at, True), " · " + word if word else "")
        claude_with = row("Claude", 9, 22, five_at, 23, 74, week_at, "utilization")
        claude_short = row("Claude", 9, 22, five_at, 23, 74, week_at, "use")
        claude_no = row("Claude", 9, 22, five_at, 23, None, week_at, "use")
        codex_with = row("Codex", 3, 15, codex_five, 37, 71, codex_week, "utilization")
        codex_short = row("Codex", 3, 15, codex_five, 37, 71, codex_week, "use")
        codex_no = row("Codex", 3, 15, codex_five, 37, None, codex_week, "use")
        self.assertGreater(len(claude_with), len(codex_with))
        wide = self.run_statusline(data, USAGE_OPTIMIZER_CODEX="auto", COLUMNS=str(len(claude_with) + 3))
        self.assertEqual(wide[1:], [claude_with, codex_with])
        # Each row is fitted on its own: the label shrinks first, then pace goes.
        mixed = self.run_statusline(data, USAGE_OPTIMIZER_CODEX="auto", COLUMNS=str(len(claude_short) + 2))
        self.assertEqual(mixed[1], claude_short)
        self.assertEqual(mixed[2], codex_with if len(codex_with) <= len(claude_short) else codex_short)
        shorter = self.run_statusline(data, USAGE_OPTIMIZER_CODEX="auto", COLUMNS=str(len(codex_short) + 2))
        self.assertEqual(shorter[1:], [claude_no, codex_short])
        dropped = self.run_statusline(data, USAGE_OPTIMIZER_CODEX="auto", COLUMNS=str(len(codex_short) + 1))
        self.assertEqual(dropped[1], claude_no)
        self.assertEqual(dropped[2], codex_no)
        self.assertNotIn("(pace", "\n".join(dropped[1:]))
        no_reset = ["Claude 5h 9% · wk 23% · use", "Codex 5h 3% · wk 37% · use"]
        self.assertEqual(self.run_statusline(data, USAGE_OPTIMIZER_CODEX="auto",
                                             COLUMNS=str(len(no_reset[0]) + 2))[1:], no_reset)

    def write_gemini(self, five=3, week=1, other_week=0, **extra):
        self.gemini_five = self.now + dt.timedelta(hours=4)
        self.gemini_week = resets_for_pace(self.now, WEEK_MINUTES, 2)
        cache = {"observed_at": iso(self.now), "status": "ok", "buckets": [
            {"id": "gemini-5h", "window": "5h", "group": "Gemini Models", "used_percentage": five,
             "reset_time": iso(self.gemini_five)},
            {"id": "gemini-weekly", "window": "weekly", "group": "Gemini Models", "used_percentage": week,
             "reset_time": iso(self.gemini_week)},
            {"id": "other-weekly", "window": "weekly", "group": "Claude and GPT models",
             "used_percentage": other_week, "reset_time": iso(self.gemini_week)}]}
        cache.update(extra)
        with open(os.path.join(self.usage, "gemini-latest.json"), "w", encoding="utf-8") as handle:
            json.dump(cache, handle)

    def agy_text(self, other=None):
        text = "agy 5h 3% (pace 15%) resets {} · wk 1% (pace 20%) resets {}".format(
            self.shown_reset(self.gemini_five, False), self.shown_reset(self.gemini_week, True))
        return text + (" · Claude/GPT wk {}%".format(other) if other else "") + " · utilization"

    def test_agy_row_reads_the_cache_and_shows_the_other_group_from_one_percent(self):
        self.write_gemini()
        lines = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_GEMINI="auto")
        self.assertEqual(lines[2], self.agy_text())
        self.write_gemini(other_week=7)
        lines = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_GEMINI="auto")
        self.assertEqual(lines[2], self.agy_text(7))
        self.write_gemini(observed_at=iso(self.now - dt.timedelta(minutes=20)))
        stale = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_GEMINI="auto",
                                    USAGE_OPTIMIZER_CODEX_TTL="99999999")
        self.assertTrue(stale[2].endswith("(20m old)"), stale)
        self.write_gemini(buckets=[])
        self.assertEqual(self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_GEMINI="auto")[2], "agy ?")

    def test_agy_row_is_hidden_when_off_or_without_the_cli(self):
        self.write_gemini()
        self.assertEqual(len(self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_GEMINI="off")), 2)
        self.write_gemini(status="no_cli")
        self.assertEqual(len(self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_GEMINI="auto")), 2)

    def test_codex_is_hidden_on_the_free_plan_unless_switched_on(self):
        self.write_codex([{"label": "weekly", "window_minutes": WEEK_MINUTES, "used_percent": 10,
                           "resets_at": iso(resets_for_pace(self.now, WEEK_MINUTES, 40))}], plan_type="Free")
        hidden = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_CODEX="auto")
        self.assertEqual(len(hidden), 2)
        self.assertNotIn("Codex", "\n".join(hidden))
        shown = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_CODEX="on")
        self.assertEqual(len(shown), 3)
        self.assertTrue(shown[2].startswith("Codex wk 10%"), shown)
        self.write_codex([{"label": "weekly", "window_minutes": WEEK_MINUTES, "used_percent": 10,
                           "resets_at": iso(resets_for_pace(self.now, WEEK_MINUTES, 40))}], plan_type="plus")
        self.assertEqual(len(self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_CODEX="auto")), 3)

    def test_three_providers_give_three_rows_after_the_session_row(self):
        codex_week = resets_for_pace(self.now, WEEK_MINUTES, 52)
        self.write_codex([{"label": "weekly", "window_minutes": WEEK_MINUTES, "used_percent": 37,
                           "resets_at": iso(codex_week)}], plan_type="plus")
        self.write_gemini()
        lines = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_CODEX="auto",
                                    USAGE_OPTIMIZER_GEMINI="auto")
        self.assertEqual(len(lines), 4, lines)
        self.assertTrue(lines[1].startswith("Claude 5h 9%"))
        self.assertEqual(lines[2], "Codex wk 37% (pace 71%) resets {} · utilization".format(
            self.shown_reset(codex_week, True)))
        self.assertEqual(lines[3], self.agy_text())
        print("\n".join(lines))
        # A narrow terminal drops pace per row, not for the whole block.
        narrow = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_CODEX="auto",
                                     USAGE_OPTIMIZER_GEMINI="auto", COLUMNS=str(len(lines[3]) - 1))
        self.assertEqual(len(narrow), 4)
        self.assertIn("(pace 20%) resets", narrow[3])
        self.assertTrue(narrow[3].endswith(" · use"), narrow[3])
        self.assertIn("(pace 71%)", narrow[2])
        narrower = self.run_statusline(self.claude_data(), USAGE_OPTIMIZER_CODEX="auto",
                                       USAGE_OPTIMIZER_GEMINI="auto", COLUMNS=str(len(narrow[3]) - 1))
        self.assertNotIn("(pace", narrower[3])
        self.assertTrue(narrower[3].endswith(" · use"), narrower[3])
        self.assertIn("(pace 71%)", narrower[2])

    def test_off_switch_hides_the_marker(self):
        week_at = resets_for_pace(self.now, WEEK_MINUTES, 31)
        codex_week = resets_for_pace(self.now, WEEK_MINUTES, 52)
        self.write_codex([{"label": "weekly", "window_minutes": WEEK_MINUTES, "used_percent": 80,
                           "resets_at": iso(codex_week)}])
        data = self.claude_data(week=41, week_at=week_at)
        shown = "\n".join(self.run_statusline(data, USAGE_OPTIMIZER_CODEX="auto")[1:])
        self.assertIn("(pace 132%) resets", shown)
        self.assertIn("(pace 154%) resets", shown)
        self.assertEqual(shown.count(" · saving"), 2)
        for value in ("off", "OFF", " off "):
            hidden = "\n".join(self.run_statusline(data, USAGE_OPTIMIZER_CODEX="auto",
                                                    USAGE_OPTIMIZER_PACE=value)[1:])
            self.assertNotIn("pace", hidden)
            self.assertNotIn("saving", hidden)
            self.assertIn("wk 41% resets {}".format(self.shown_reset(week_at, True)), hidden)
            self.assertIn("Codex wk 80% resets {}".format(self.shown_reset(codex_week, True)), hidden)

    def test_a_bad_window_keeps_the_old_line(self):
        data = self.claude_data()
        data["rate_limits"]["seven_day"]["resets_at"] = "not-a-time"
        lines = self.run_statusline(data)
        # The week has no pace, so the 5h window alone sets the status.
        self.assertEqual(lines[1], "Claude 5h 9% (pace 22%) resets {} · wk 23% · utilization".format(
            self.shown_reset(self.now + dt.timedelta(hours=3), False)))
        data["rate_limits"]["five_hour"]["resets_at"] = "not-a-time"
        neither = self.run_statusline(data)[1]
        self.assertNotIn("pace", neither)
        self.assertTrue(neither.endswith("wk 23%"), neither)

        self.write_codex([
            {"label": "weekly", "window_minutes": "nope", "used_percent": 36,
             "resets_at": iso(resets_for_pace(self.now, WEEK_MINUTES, 40))},
            {"label": "weekly", "window_minutes": WEEK_MINUTES, "used_percent": 12,
             "resets_at": "not-a-time"},
        ])
        codex = self.run_statusline({"model": {"display_name": "Opus 5.5"}},
                                    USAGE_OPTIMIZER_CODEX="auto")[1]
        self.assertEqual(codex, "Codex wk 36% resets {} · wk 12%".format(
            self.shown_reset(resets_for_pace(self.now, WEEK_MINUTES, 40), True)))
        self.assertNotIn("pace", codex)

        expired = statusline._claude_text(
            None, None, [{"name": "Fable", "expired": True}], False,
            now=self.now, include_pace=True)
        self.assertEqual(expired, "Claude Fable ? /usage")
        self.assertNotIn("pace", expired)

    def test_rate_log_does_not_gain_a_pace_field(self):
        week_at = resets_for_pace(self.now, WEEK_MINUTES, 31)
        five_at = self.now + dt.timedelta(hours=3)
        scoped = [{"kind": "weekly_scoped", "name": "Fable", "used_percentage": 7,
                   "resets_at": iso(week_at)}]
        data = self.claude_data(five_at=five_at, week_at=week_at, scoped=scoped)

        def fields(pace):
            directory = os.path.join(self.root, "log-" + pace)
            os.makedirs(directory)
            self.run_statusline(data, CLAUDE_USAGE_DIR=directory, USAGE_OPTIMIZER_PACE=pace)
            with open(os.path.join(directory, "claude-latest.json"), encoding="utf-8") as handle:
                latest = json.load(handle)
            with open(os.path.join(directory, "claude-rate.jsonl"), encoding="utf-8") as handle:
                history = handle.read()
            self.assertNotIn("pace", history)
            self.assertEqual(json.loads(history), latest)
            return {key: latest[key] for key in ("five_hour", "seven_day", "scoped", "model", "session_id")}

        on = fields("on")
        off = fields("off")
        self.assertEqual(on, off)
        self.assertEqual(on["five_hour"], {"used_percentage": 9, "resets_at": iso(five_at)})
        self.assertEqual(on["seven_day"], {"used_percentage": 23, "resets_at": iso(week_at)})
        self.assertEqual(on["scoped"], [{"kind": "weekly_scoped", "name": "Fable",
                                         "used_percentage": 7, "resets_at": iso(week_at)}])
        self.assertEqual(set(on["five_hour"]), {"used_percentage", "resets_at"})


if __name__ == "__main__":
    unittest.main()
