"""turn-meter disk: growth notices for the folders the kit watches, the Stop hook's hourly detached check, and
usage-status's Disk line. Every folder here is a temp dir; no real user folder is walked."""
import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from collections import namedtuple
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UTC = dt.timezone.utc
GIB = 1024 ** 3


def load_script(name, script):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(ROOT, "bin", script))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


meter = load_script("turn_meter_disk_test", "turn-meter")
status = load_script("usage_status_disk_test", "usage-status")
Usage = namedtuple("Usage", "total used free")


class DiskTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="disk-check-test-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.state = os.path.join(self.root, "state")
        self.jobs = os.path.join(self.root, "jobs")
        os.makedirs(self.state)
        os.makedirs(self.jobs)
        env = {"LANES_STATE": self.state, "USAGE_OPTIMIZER_JOBS_DIR": self.jobs,
               "USAGE_OPTIMIZER_DISK_GROWTH_GB": "0.000001", "USAGE_OPTIMIZER_DISK_DIRS": ""}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("USAGE_OPTIMIZER_DISK", "USAGE_OPTIMIZER_DISK_CHECK_MIN"):
            os.environ.pop(name, None)
        # Plenty of free space unless a test says otherwise.
        usage = mock.patch.object(meter.shutil, "disk_usage", return_value=Usage(500 * GIB, 100 * GIB, 400 * GIB))
        usage.start()
        self.addCleanup(usage.stop)
        self.now = dt.datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def job(self, name, size=0):
        folder = os.path.join(self.jobs, name)
        os.makedirs(folder, exist_ok=True)
        if size:
            self.add(folder, "data.bin", size)
        return folder

    def add(self, folder, name, size):
        with open(os.path.join(folder, name), "wb") as handle:
            handle.write(b"x" * size)

    def notices(self, kind=None):
        folder = os.path.join(self.state, "notices")
        found = []
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
            with open(os.path.join(folder, name), encoding="utf-8") as handle:
                notice = json.load(handle)
            if kind is None or notice["kind"] == kind:
                found.append(notice)
        return found

    def disk(self):
        with open(os.path.join(self.state, "disk.json"), encoding="utf-8") as handle:
            return json.load(handle)

    def test_first_sight_sets_baseline_without_notice(self):
        folder = self.job("a", 5000)
        meter._disk_check(self.state, self.now)
        entry = self.disk()["folders"][folder]
        self.assertEqual((entry["bytes"], entry["baseline_bytes"]), (5000, 5000))
        self.assertEqual(entry["baseline_at"], "2026-12-12T12:00:00Z")
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.disk()["total_bytes"], 500 * GIB)

    def test_growth_below_threshold_is_quiet(self):
        folder = self.job("a", 5000)
        os.environ["USAGE_OPTIMIZER_DISK_GROWTH_GB"] = "0.001"  # about 1 MB
        meter._disk_check(self.state, self.now)
        self.add(folder, "more.bin", 5000)
        meter._disk_check(self.state, self.now + dt.timedelta(hours=1))
        entry = self.disk()["folders"][folder]
        self.assertEqual((entry["bytes"], entry["baseline_bytes"]), (10000, 5000))
        self.assertEqual(self.notices(), [])

    def test_growth_at_threshold_writes_one_notice_and_resets_baseline(self):
        folder = self.job("a", 5000)
        meter._disk_check(self.state, self.now)
        self.add(folder, "more.bin", 5000)
        later = self.now + dt.timedelta(hours=2)
        meter._disk_check(self.state, later)
        found = self.notices("disk_growth")
        self.assertEqual(len(found), 1)
        notice = found[0]
        self.assertRegex(notice["id"], r"^disk-growth-[0-9a-f]{12}-202612121400$")
        self.assertTrue(meter.NOTICE_ID.fullmatch(notice["id"]))
        self.assertEqual(notice["created_at"], "2026-12-12T14:00:00Z")
        self.assertEqual(notice["expires_at"], "2026-12-19T14:00:00Z")
        self.assertIn("grew from 0.0 GB to 0.0 GB since 2026-12-12 (+0.0 GB)", notice["text"])
        self.assertIn("Keep results, grades, pre-registrations", notice["text"])
        self.assertIn("turn-meter disk", notice["text"])
        entry = self.disk()["folders"][folder]
        self.assertEqual((entry["baseline_bytes"], entry["baseline_at"]), (10000, "2026-12-12T14:00:00Z"))
        # The prompt hook's own reader accepts the file.
        path = os.path.join(self.state, "notices", notice["id"] + ".json")
        self.assertIsNotNone(meter._read_notice(path, notice["id"] + ".json", later))
        # Nothing new grew, so the next check is quiet.
        meter._disk_check(self.state, later + dt.timedelta(hours=1))
        self.assertEqual(len(self.notices("disk_growth")), 1)

    def test_notice_text_uses_gb_and_home_relative_path(self):
        home = os.path.abspath(os.path.expanduser("~"))
        with mock.patch.object(meter, "_folder_bytes", side_effect=[int(5.8 * GIB), int(15.8 * GIB)]), \
                mock.patch.object(meter, "_disk_folders", return_value=[os.path.join(home, "x", "job")]):
            os.environ["USAGE_OPTIMIZER_DISK_GROWTH_GB"] = "1"
            meter._disk_check(self.state, dt.datetime(2026, 11, 20, 9, 0, tzinfo=UTC))
            meter._disk_check(self.state, self.now)
        text = self.notices("disk_growth")[0]["text"]
        self.assertTrue(text.startswith("Disk: ~/x/job grew from 5.8 GB to 15.8 GB since 2026-11-20 (+10.0 GB). "), text)

    def test_removed_folder_drops_out(self):
        gone = self.job("gone", 100)
        kept = self.job("kept", 100)
        meter._disk_check(self.state, self.now)
        shutil.rmtree(gone)
        meter._disk_check(self.state, self.now + dt.timedelta(hours=1))
        self.assertEqual(sorted(self.disk()["folders"]), [kept])

    def test_lane_runs_and_extra_folders_are_tracked(self):
        runs = os.path.join(self.state, "runs")
        extra = os.path.join(self.root, "extra")
        os.makedirs(runs)
        os.makedirs(extra)
        os.environ["USAGE_OPTIMIZER_DISK_DIRS"] = extra
        meter._disk_check(self.state, self.now)
        self.assertEqual(sorted(self.disk()["folders"]), sorted([runs, extra]))

    def test_walk_survives_vanishing_files_and_skips_links(self):
        folder = self.job("a", 100)
        self.add(folder, "vanishes.bin", 50)
        real = os.scandir

        def racing(path):
            listing = real(path)
            os.remove(os.path.join(folder, "vanishes.bin")) if os.path.exists(os.path.join(folder, "vanishes.bin")) else None
            return listing

        with mock.patch.object(meter.os, "scandir", side_effect=racing):
            self.assertEqual(meter._folder_bytes(folder), 100)

    def test_walk_does_not_follow_links(self):
        folder = self.job("a", 100)
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        self.add(outside, "big.bin", 9999)
        try:
            os.symlink(outside, os.path.join(folder, "link"), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.assertEqual(meter._folder_bytes(folder), 100)

    def test_off_switch_starts_nothing(self):
        os.environ["USAGE_OPTIMIZER_DISK"] = "off"
        with mock.patch.object(meter.subprocess, "Popen") as popen:
            self.assertFalse(meter._start_disk_check(self.state, self.now))
        popen.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.state, "disk.json")))

    def test_throttle_and_claim(self):
        with mock.patch.object(meter.subprocess, "Popen") as popen:
            self.assertTrue(meter._start_disk_check(self.state, self.now))
            self.assertEqual(popen.call_count, 1)
            command = popen.call_args[0][0]
            self.assertEqual(command[-3:], ["disk", "--check", "--quiet"])
            self.assertTrue(popen.call_args[1]["start_new_session"])
            self.assertEqual(self.disk()["checked_at"], "2026-12-12T12:00:00Z")  # the claim, before the check ran
            self.assertFalse(meter._start_disk_check(self.state, self.now + dt.timedelta(minutes=59)))
            self.assertEqual(popen.call_count, 1)
            self.assertTrue(meter._start_disk_check(self.state, self.now + dt.timedelta(minutes=61)))
            self.assertEqual(popen.call_count, 2)
            os.environ["USAGE_OPTIMIZER_DISK_CHECK_MIN"] = "5"
            self.assertTrue(meter._start_disk_check(self.state, self.now + dt.timedelta(minutes=70)))

    def test_stop_hook_starts_check_and_prints_nothing(self):
        raw = json.dumps({"hook_event_name": "Stop", "session_id": "disk-test-1", "cwd": self.root})
        usage_dir = os.path.join(self.root, "usage")
        os.makedirs(usage_dir)
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_DIR": usage_dir, "USAGE_OPTIMIZER_CLOUD_PROBE_MIN": "off",
                                          "USAGE_OPTIMIZER_CODEX": "off"}), \
                mock.patch.object(meter.subprocess, "Popen") as popen, \
                mock.patch.object(sys, "stdout", new=__import__("io").StringIO()) as out:
            meter._hook("claude-code", raw)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(popen.call_count, 1)

    def test_low_disk_notice_at_most_once_a_day(self):
        with mock.patch.object(meter.shutil, "disk_usage", return_value=Usage(188 * GIB, 170 * GIB, 10 * GIB)):
            meter._disk_check(self.state, self.now)
            meter._disk_check(self.state, self.now + dt.timedelta(hours=3))
            self.assertEqual(len(self.notices("disk_low")), 1)
            meter._disk_check(self.state, self.now + dt.timedelta(hours=25))
        found = self.notices("disk_low")
        self.assertEqual(len(found), 2)
        self.assertIn("has 10.0 GB free (5%).", found[0]["text"])
        self.assertIn("Keep results", found[0]["text"])

    def test_low_by_percentage_when_large_free(self):
        with mock.patch.object(meter.shutil, "disk_usage", return_value=Usage(1000 * GIB, 920 * GIB, 80 * GIB)):
            meter._disk_check(self.state, self.now)
        self.assertEqual(len(self.notices("disk_low")), 1)
        meter._atomic_json(os.path.join(self.state, "disk.json"), {})
        with mock.patch.object(meter.shutil, "disk_usage", return_value=Usage(1000 * GIB, 800 * GIB, 200 * GIB)):
            meter._disk_check(self.state, self.now + dt.timedelta(days=2))
        self.assertEqual(len(self.notices("disk_low")), 1)

    def test_disk_command_output(self):
        folder = self.job("a", 2048)
        meter._disk_check(self.state, self.now)
        text = meter._disk_text(self.disk())
        self.assertIn("baseline GB", text)
        self.assertIn("free: 400.0 GB of 500 GB (80%)", text)
        self.assertIn(os.path.basename(folder), text.replace("\\", "/"))
        self.assertIn("not checked yet", meter._disk_text(None))


class StatusLineTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="disk-status-test-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.state = os.path.join(self.root, "state")
        self.jobs = os.path.join(self.root, "jobs")
        os.makedirs(self.state)
        patcher = mock.patch.dict(os.environ, {"LANES_STATE": self.state, "USAGE_OPTIMIZER_JOBS_DIR": self.jobs})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("USAGE_OPTIMIZER_DISK", None)

    def write(self, free_gb, total_gb=188):
        checked = dt.datetime(2026, 12, 12, 22, 40, tzinfo=UTC)
        record = {"checked_at": "2026-12-12T22:40:00Z", "free_bytes": int(free_gb * GIB),
                  "total_bytes": total_gb * GIB,
                  "folders": {os.path.join(self.jobs, "j1"): {"bytes": int(10.8 * GIB)},
                              os.path.join(self.jobs, "j2"): {"bytes": 5 * GIB},
                              os.path.join(self.state, "runs"): {"bytes": int(0.4 * GIB)}}}
        with open(os.path.join(self.state, "disk.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        return checked.astimezone().strftime("%H:%M")

    def test_line_from_state(self):
        clock = self.write(26.1)
        home = os.path.abspath(os.path.expanduser("~"))
        drive = os.path.splitdrive(home)[0] or "/"
        self.assertEqual(status.disk_line(),
                         "Disk: {} 26.1 GB free of 188 GB (14%); jobs 15.8 GB, lane runs 0.4 GB (checked {})".format(
                             drive, clock))

    def test_low_free_is_marked(self):
        self.write(12.0)
        self.assertIn(" LOW", status.disk_line())
        self.write(20.0, total_gb=1000)  # 2%: low by share although over 15 GB
        self.assertIn(" LOW", status.disk_line())
        self.write(100.0, total_gb=500)
        self.assertNotIn("LOW", status.disk_line())

    def test_not_checked_and_off(self):
        self.assertEqual(status.disk_line(), "Disk: not checked yet (turn-meter disk --check)")
        os.environ["USAGE_OPTIMIZER_DISK"] = "off"
        self.assertIsNone(status.disk_line())


if __name__ == "__main__":
    unittest.main()
