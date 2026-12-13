"""The local worker cap (arms.json explore.local): this PC's caps, the counts of running lane processes and subagents,
the subagent-track and agent-gate hooks, lane's BUSY at the cap and the usage-status Local line."""

import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import uuid
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LANE = os.path.join(ROOT, "bin", "lane")
USAGE = os.path.join(ROOT, "bin", "usage-status")
TURN_METER = os.path.join(ROOT, "bin", "turn-meter")
CAP_ENV = ("LANES_LOCAL_CAP", "LANES_LOCAL_MAX_PROCESSES", "LANES_LOCAL_MAX_SUBAGENTS", "CLAUDE_CODE_REMOTE",
           "LANES_MEM_FAKE", "LANES_MEM_WAIT")
CPUS = os.cpu_count() or 1
REUSE_CHECKED = os.name == "nt" or sys.platform.startswith("linux")


def load_script(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


lane = load_script("lane_local_cap", LANE)
usage = load_script("usage_status_local_cap", USAGE)
turn_meter = load_script("turn_meter_local_cap", TURN_METER)


def iso(moment):
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def force_rmtree(path):
    def retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


class CapCase(unittest.TestCase):
    """A temporary LANES_STATE and catalog override; the cap's variables cleared."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="local-cap-test-")
        self.addCleanup(force_rmtree, self.root)
        self.state = os.path.join(self.root, "state")
        self.arms_local = os.path.join(self.root, "arms.local.json")
        patcher = mock.patch.dict(os.environ, {"LANES_STATE": self.state, "LANES_ARMS": os.path.join(ROOT, "arms.json"),
                                               "LANES_ARMS_LOCAL": self.arms_local})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in CAP_ENV:
            os.environ.pop(name, None)

    def write_json(self, path, value):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as stream:
            json.dump(value, stream)

    def add_run(self, suffix, age_s=60, **fields):
        """A run dir stamped age_s ago, launched then and not ended; fields override the meta."""
        now = dt.datetime.now(dt.timezone.utc)
        moment = now - dt.timedelta(seconds=age_s)
        run_dir = os.path.join(self.state, "runs", "{}-luna-{}".format(moment.strftime("%Y%m%d-%H%M%S"), suffix))
        meta = {"lane": "luna", "place": "local", "started_at": iso(moment), "launched_at": iso(moment),
                "ended_at": None}
        meta.update(fields)
        self.write_json(os.path.join(run_dir, "meta.json"), meta)
        return run_dir

    def add_subagent(self, agent_id, age_s=0):
        path = lane.subagent_path(agent_id)
        self.write_json(path, {"agent_id": agent_id, "agent_type": "Explore", "session_id": "s-1",
                               "started_at": iso(dt.datetime.now(dt.timezone.utc))})
        if age_s:
            moment = time.time() - age_s
            os.utime(path, (moment, moment))
        return path

    def hook(self, *args, payload=None, env=None):
        data = payload if isinstance(payload, str) else json.dumps(payload if payload is not None else {})
        return subprocess.run([sys.executable, LANE, "hook"] + list(args), input=data, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8", env=env or os.environ.copy(), timeout=30,
                              check=False)


class CapsTests(CapCase):
    def test_auto_caps_follow_the_logical_cpu_count(self):
        for module in (lane, usage):
            for cpus, expected in ((8, (4, 8)), (16, (8, 16)), (3, (1, 3)), (1, (1, 2)), (None, (1, 2))):
                with self.subTest(script=module.__name__, cpus=cpus), mock.patch("os.cpu_count", return_value=cpus):
                    caps = module.local_caps({})
                    self.assertEqual((caps["max_processes"], caps["max_subagents"]), expected)
                    self.assertEqual((caps["threads"], caps["basis"], caps["stale_hours"]), (cpus or 1, "auto", 3))
            with mock.patch("os.cpu_count", return_value=8):
                self.assertEqual(module.local_caps({"local": {"threads_per_process": 4}})["max_processes"], 2)

    def test_config_then_environment_then_off_and_cloud(self):
        with mock.patch("os.cpu_count", return_value=8):
            for module in (lane, usage):
                with self.subTest(script=module.__name__):
                    explore = {"local": {"max_processes": 2, "max_subagents": "auto", "stale_hours": 1.5}}
                    caps = module.local_caps(explore)
                    self.assertEqual((caps["max_processes"], caps["max_subagents"], caps["basis"], caps["stale_hours"]),
                                     (2, 8, "config/auto", 1.5))
                    os.environ["LANES_LOCAL_MAX_SUBAGENTS"] = "0"
                    self.assertEqual(module.local_caps(explore)["basis"], "config/env")
                    os.environ["LANES_LOCAL_MAX_PROCESSES"] = "5"
                    caps = module.local_caps(explore)
                    self.assertEqual((caps["max_processes"], caps["max_subagents"], caps["basis"]), (5, 0, "env"))
                    os.environ["LANES_LOCAL_CAP"] = "off"
                    caps = module.local_caps(explore)
                    self.assertEqual((caps["max_processes"], caps["max_subagents"], caps["basis"]), (None, None, "off"))
                    del os.environ["LANES_LOCAL_CAP"]
                    os.environ["CLAUDE_CODE_REMOTE"] = "true"
                    caps = module.local_caps(explore)
                    self.assertEqual((caps["max_processes"], caps["max_subagents"], caps["basis"]),
                                     (None, None, "cloud"))
                    for name in CAP_ENV:
                        os.environ.pop(name, None)
            # Bad catalog values fall back to the defaults one key at a time.
            bad = {"local": {"max_processes": -1, "max_subagents": "lots", "threads_per_process": 0,
                             "stale_hours": True}}
            self.assertEqual(lane.local_settings(bad), lane.LOCAL_DEFAULTS)
            self.assertEqual(usage.local_settings(bad), usage.LOCAL_DEFAULTS)
            self.assertEqual(lane.local_settings({"local": "not a block"}), lane.LOCAL_DEFAULTS)

    def test_a_bad_override_is_refused_by_lane_and_ignored_by_usage_status(self):
        with mock.patch("os.cpu_count", return_value=8):
            for value in ("-1", "two", "1.5"):
                with self.subTest(value=value):
                    os.environ["LANES_LOCAL_MAX_PROCESSES"] = value
                    with self.assertRaises(ValueError):
                        lane.local_caps({})
                    with self.assertRaises(lane.LaneError) as caught:
                        lane.wait_for_local_cap("processes", None)
                    self.assertEqual(caught.exception.code, 8)
                    self.assertIn("LANES_LOCAL_MAX_PROCESSES must be a non-negative integer", str(caught.exception))
                    self.assertEqual(usage.local_caps({})["max_processes"], 4)

    def test_shipped_block_is_auto_and_arms_local_json_merges_over_it(self):
        with open(os.path.join(ROOT, "arms.json"), encoding="utf-8") as stream:
            shipped = json.load(stream)["explore"]["local"]
        self.assertEqual({key: value for key, value in shipped.items() if key != "about"}, lane.LOCAL_DEFAULTS)
        self.assertEqual(lane.LOCAL_DEFAULTS, usage.LOCAL_DEFAULTS)
        self.write_json(self.arms_local, {"explore": {"local": {"max_processes": 3}}})
        with mock.patch("os.cpu_count", return_value=8):
            self.assertEqual(lane.local_caps(lane.local_explore())["max_processes"], 3)
            self.assertEqual(lane.local_caps(lane.load_catalog()["explore"])["max_processes"], 3)
            self.assertEqual(usage.local_caps(usage.local_explore())["max_processes"], 3)
            os.remove(self.arms_local)
            self.assertEqual(lane.local_caps(lane.local_explore())["max_processes"], 4)


class CountTests(CapCase):
    def test_pid_alive(self):
        for module in (lane, usage, turn_meter):
            with self.subTest(script=module.__name__):
                self.assertTrue(module.pid_alive(os.getpid()))
                self.assertTrue(module.pid_alive(os.getpid(), time.time()))
                self.assertFalse(module.pid_alive(dead_pid()))
                for value in (0, -5, True, "123", None, 2 ** 40):
                    self.assertFalse(module.pid_alive(value), value)
                if REUSE_CHECKED:
                    # This process began long after a run that started ten hours ago: the pid was reused.
                    self.assertFalse(module.pid_alive(os.getpid(), time.time() - 36000))

    def test_running_processes_are_live_pids_and_recent_runs_without_one(self):
        now = dt.datetime.now(dt.timezone.utc)
        own = self.add_run("own", lane_pid=os.getpid())
        self.add_run("live", lane_pid=os.getpid())
        self.add_run("legacy-recent", age_s=3600)  # lane before lane_pid, launched an hour ago
        # Ten minutes old, so a pid the OS hands out again meanwhile falls outside the reuse slack.
        self.add_run("dead", age_s=600, lane_pid=dead_pid())
        self.add_run("legacy-stale", age_s=4 * 3600)  # older than stale_hours (3)
        self.add_run("legacy-1211", age_s=12 * 3600)  # like this PC's three 2026-12-11 runs: no pid, no ended_at
        self.add_run("ended", lane_pid=os.getpid(), ended_at=iso(now))
        self.add_run("cloud", lane_pid=os.getpid(), place="cloud")
        self.add_run("subagent", place="subagent")
        self.add_run("waiting", lane_pid=os.getpid(), launched_at=None)
        self.add_run("past-horizon", age_s=25 * 3600, lane_pid=os.getpid())
        if REUSE_CHECKED:
            self.add_run("reused", lane_pid=os.getpid(), started_at=iso(now - dt.timedelta(hours=10)))
        os.makedirs(os.path.join(self.state, "runs", "not-a-run"))
        self.assertEqual(lane.local_process_count(3), 3)
        self.assertEqual(lane.local_process_count(3, own), 2)
        self.assertEqual(lane.local_process_count(5), 4)  # a longer stale_hours keeps the 4 h legacy run
        self.assertEqual(usage.local_process_count(self.state, 3, time.time()), 3)

    def test_no_state_counts_zero_and_creates_nothing(self):
        self.assertEqual(lane.local_process_count(3), 0)
        self.assertEqual(lane.subagent_count(3), 0)
        self.assertEqual(usage.local_process_count(self.state, 3, time.time()), 0)
        self.assertEqual(usage.subagent_count(self.state, 3, time.time()), 0)
        self.assertFalse(os.path.exists(self.state))

    def test_stale_subagent_files_are_ignored_and_deleted(self):
        fresh = self.add_subagent("fresh")
        old = self.add_subagent("old", age_s=4 * 3600)
        folder = os.path.dirname(fresh)
        for name, age in (("left.json.1.tmp", 4 * 3600), ("writing.json.2.tmp", 0)):
            path = os.path.join(folder, name)
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("{")
            os.utime(path, (time.time() - age, time.time() - age))
        self.assertEqual(lane.subagent_count(3), 1)
        self.assertEqual(sorted(os.listdir(folder)), ["fresh.json", "writing.json.2.tmp"])
        self.assertFalse(os.path.exists(old))
        self.add_subagent("old-again", age_s=4 * 3600)
        self.assertEqual(usage.subagent_count(self.state, 3, time.time()), 1)
        self.assertEqual(sorted(os.listdir(folder)), ["fresh.json", "writing.json.2.tmp"])


class SubagentTrackTests(CapCase):
    def test_start_writes_the_file_and_stop_deletes_it(self):
        payload = {"session_id": "s-1", "agent_id": "a1b2c3", "agent_type": "Explore",
                   "hook_event_name": "SubagentStart", "cwd": self.root}
        start = self.hook("subagent-track", "start", payload=payload)
        self.assertEqual((start.returncode, start.stdout, start.stderr), (0, "", ""))
        path = os.path.join(self.state, "subagents", "a1b2c3.json")
        with open(path, encoding="utf-8") as stream:
            record = json.load(stream)
        self.assertEqual(set(record), {"agent_id", "agent_type", "session_id", "started_at"})
        self.assertEqual((record["agent_id"], record["agent_type"], record["session_id"]), ("a1b2c3", "Explore", "s-1"))
        self.assertIsNotNone(lane.parse_utc(record["started_at"]))
        self.assertEqual(os.listdir(os.path.dirname(path)), ["a1b2c3.json"])
        self.assertEqual(lane.subagent_count(3), 1)
        stop = self.hook("subagent-track", "stop", payload=dict(payload, hook_event_name="SubagentStop",
                                                                last_assistant_message="done"))
        self.assertEqual((stop.returncode, stop.stdout, stop.stderr), (0, "", ""))
        self.assertFalse(os.path.exists(path))
        again = self.hook("subagent-track", "stop", payload=payload)
        self.assertEqual((again.returncode, again.stdout), (0, ""))
        self.assertFalse(os.path.exists(os.path.join(self.state, "hook-errors.log")))

    def test_missing_agent_id_does_nothing_and_bad_input_exits_zero(self):
        for payload in ({"session_id": "s-1"}, {"agent_id": ""}, {"agent_id": 7}, [1, 2]):
            with self.subTest(payload=payload):
                result = self.hook("subagent-track", "start", payload=payload)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse(os.path.exists(os.path.join(self.state, "subagents")))
        self.assertFalse(os.path.exists(os.path.join(self.state, "hook-errors.log")))
        for args, payload in ((("subagent-track", "start"), "not json {"), (("subagent-track", "bogus"), {}),
                              (("agent-gate",), "not json {")):
            with self.subTest(args=args):
                result = self.hook(*args, payload=payload)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        with open(os.path.join(self.state, "hook-errors.log"), encoding="utf-8") as stream:
            self.assertEqual(stream.read().count("Traceback"), 3)

    def test_ids_that_are_not_plain_file_names_are_hashed(self):
        folder = os.path.join(self.state, "subagents")
        self.assertEqual(lane.subagent_path("a1b2c3"), os.path.join(folder, "a1b2c3.json"))
        names = set()
        for agent_id in ("../escape", "CON", "a/b", "x" * 300, "dot.ted"):
            path = lane.subagent_path(agent_id)
            self.assertEqual(os.path.dirname(path), folder)
            self.assertTrue(os.path.basename(path).startswith("id-"), path)
            names.add(path)
        self.assertEqual(len(names), 5)
        payload = {"agent_id": "../escape", "session_id": "s-1"}
        self.assertEqual(self.hook("subagent-track", "start", payload=payload).returncode, 0)
        self.assertEqual(os.listdir(folder), [os.path.basename(lane.subagent_path("../escape"))])
        self.assertEqual(self.hook("subagent-track", "stop", payload=payload).returncode, 0)
        self.assertEqual(os.listdir(folder), [])


class AgentGateTests(CapCase):
    PAYLOAD = {"session_id": "s-1", "hook_event_name": "PreToolUse", "tool_name": "Agent",
               "tool_input": {"description": "read", "prompt": "read the logs", "subagent_type": "Explore"}}

    def gate(self, payload=None, **extra):
        return self.hook("agent-gate", payload=payload or self.PAYLOAD, env=dict(os.environ, **extra))

    def test_denies_at_the_cap_with_the_hook_json_and_is_silent_below_it(self):
        os.environ.update({"LANES_LOCAL_MAX_SUBAGENTS": "2", "LANES_MEM_FAKE": "6000:16300"})
        self.add_subagent("one")
        below = self.gate()
        self.assertEqual((below.returncode, below.stdout, below.stderr), (0, "", ""))
        self.add_subagent("two")
        at = self.gate()
        self.assertEqual((at.returncode, at.stderr), (0, ""))
        decision = json.loads(at.stdout)
        self.assertEqual(set(decision), {"hookSpecificOutput"})
        output = decision["hookSpecificOutput"]
        self.assertEqual(set(output), {"hookEventName", "permissionDecision", "permissionDecisionReason"})
        self.assertEqual((output["hookEventName"], output["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertEqual(output["permissionDecisionReason"],
                         "2 subagents already running on this PC, cap 2 ({} threads, 16 GB RAM); wait for one to "
                         "finish, or put this unit in a cloud session (`lane <haiku|sonnet|opus> --cloud -C <dir> -b "
                         "<brief> ...`); `LANES_LOCAL_CAP=off` lifts the cap".format(CPUS))
        # Stale files do not count, and another tool is not the gate's business.
        self.add_subagent("old", age_s=4 * 3600)
        self.assertEqual(json.loads(self.gate().stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        other = self.gate(payload=dict(self.PAYLOAD, tool_name="Bash"))
        self.assertEqual((other.returncode, other.stdout), (0, ""))

    def test_silent_at_the_cap_in_a_cloud_session_or_with_the_cap_off(self):
        os.environ["LANES_LOCAL_MAX_SUBAGENTS"] = "1"
        self.add_subagent("one")
        self.assertIn("deny", self.gate().stdout)
        for extra in ({"CLAUDE_CODE_REMOTE": "true"}, {"LANES_LOCAL_CAP": "off"}):
            with self.subTest(extra=extra):
                result = self.gate(**extra)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_auto_cap_is_the_logical_cpu_count(self):
        limit = max(2, CPUS)
        for index in range(limit - 1):
            self.add_subagent("agent-{}".format(index))
        self.assertEqual(self.gate().stdout, "")
        self.add_subagent("last")
        reason = json.loads(self.gate().stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertTrue(reason.startswith("{} subagents already running on this PC, cap {} ({} threads".format(
            limit, limit, CPUS)), reason)


class LaneCapTests(CapCase):
    """lane itself: BUSY at the process cap and at the subagent cap, lane_pid in the meta, the dry-run line."""

    def setUp(self):
        super().setUp()
        self.workspace = os.path.join(self.root, "workspace")
        self.bin = os.path.join(self.root, "bin")
        self.brief = os.path.join(self.root, "brief.md")
        self.capture = os.path.join(self.root, "capture.json")
        self.outdir = os.path.join(self.root, "explicit run")
        for folder in (self.workspace, self.bin):
            os.makedirs(folder)
        with open(self.brief, "w", encoding="utf-8") as stream:
            stream.write("Write worker.txt.\n")
        script = os.path.join(self.bin, "fake_claude.py")
        with open(script, "w", encoding="utf-8") as stream:
            stream.write(textwrap.dedent('''
                import json, os, sys
                sys.stdin.read()
                with open(os.environ["FAKE_CAPTURE"], "w", encoding="utf-8") as handle:
                    json.dump({"argv": sys.argv[1:]}, handle)
                with open("worker.txt", "w", encoding="utf-8") as handle:
                    handle.write("edited\\n")
                print(json.dumps({"session_id": "fake-session", "is_error": False, "result": "done",
                                  "total_cost_usd": 0.01, "usage": {"input_tokens": 1, "output_tokens": 1}}))
            '''))
        if os.name == "nt":
            with open(os.path.join(self.bin, "claude.cmd"), "w", encoding="utf-8") as stream:
                stream.write('@echo off\n"{}" "{}" %*\n'.format(sys.executable, script))
        else:
            launcher = os.path.join(self.bin, "claude")
            with open(launcher, "w", encoding="utf-8") as stream:
                stream.write('#!/bin/sh\nexec {} {} "$@"\n'.format(shlex.quote(sys.executable), shlex.quote(script)))
            os.chmod(launcher, 0o755)
        self.env = dict(os.environ, LANES_CONFIG=os.path.join(self.root, "config"), LANE_NO_USAGE="1", LANE_NO_ETA="1",
                        LANES_MEM_CHECK="off", LANES_FACTS="off", LANES_KEEP_CHECK="off", PYTHONUTF8="1",
                        FAKE_CAPTURE=self.capture, CODEX_HOME=os.path.join(self.root, "codex-home"),
                        LANES_PROC_CGROUP=os.path.join(self.root, "no-proc-cgroup"),
                        LANES_CGROUP_ROOT=os.path.join(self.root, "cgroup"),
                        LANES_CLAUDE_PROJECTS=os.path.join(self.root, "projects"),
                        PATH=self.bin + os.pathsep + os.environ.get("PATH", ""))
        for name in list(self.env):
            if name in ("CLAUDECODE", "KIT_PLATFORM", "AMP_CURRENT_THREAD_ID") or name.startswith("CLAUDE_CODE_"):
                del self.env[name]

    def run_lane(self, extra=(), **env):
        argv = [sys.executable, LANE, "haiku", "-C", self.workspace, "-b", self.brief, "-e", "high",
                "--class", "mechanical"] + list(extra)
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                              errors="replace", env=dict(self.env, **env), timeout=60, check=False)

    def cap_lines(self, text):
        return [line for line in text.splitlines() if line.startswith("lane: local cap")]

    def test_busy_70_at_the_process_cap(self):
        self.add_run("other", lane_pid=os.getpid())
        result = self.run_lane(("-o", self.outdir), LANES_LOCAL_MAX_PROCESSES="1", LANES_MEM_WAIT="0",
                               LANES_MEM_FAKE="6000:16300")
        self.assertEqual(result.returncode, 70, result.stderr + result.stdout)
        self.assertIn("lane=haiku verdict=BUSY exit=70", result.stdout)
        self.assertEqual(self.cap_lines(result.stderr), [
            "lane: local cap: 1 of 1 worker processes running on this PC ({} threads, 16 GB); a Claude arm can run "
            "in a cloud session with --cloud".format(CPUS)])
        with open(os.path.join(self.outdir, "meta.json"), encoding="utf-8") as stream:
            meta = json.load(stream)
        self.assertEqual((meta["verdict"], meta["exit_code"], meta["launched_at"]), ("BUSY", 70, None))
        self.assertNotIn("lane_pid", meta)
        self.assertFalse(os.path.exists(self.capture))

    def test_busy_at_the_auto_cap(self):
        for index in range(max(1, CPUS // 2)):
            self.add_run("other-{}".format(index), lane_pid=os.getpid())
        result = self.run_lane(LANES_MEM_WAIT="0")
        self.assertEqual(result.returncode, 70, result.stderr + result.stdout)
        first = self.cap_lines(result.stderr)[0]
        self.assertTrue(first.startswith("lane: local cap: {0} of {0} worker processes".format(max(1, CPUS // 2))), first)
        self.assertFalse(os.path.exists(self.capture))

    def test_below_the_cap_the_worker_runs_and_the_meta_records_lane_pid(self):
        self.add_run("stale-legacy", age_s=5 * 3600)
        result = self.run_lane(("-o", self.outdir), LANES_LOCAL_MAX_PROCESSES="1", LANES_MEM_WAIT="0")
        self.assertNotEqual(result.returncode, 70, result.stderr + result.stdout)
        self.assertEqual(self.cap_lines(result.stderr), [])
        self.assertTrue(os.path.isfile(self.capture))
        with open(os.path.join(self.outdir, "meta.json"), encoding="utf-8") as stream:
            meta = json.load(stream)
        self.assertIsInstance(meta["lane_pid"], int)
        self.assertNotEqual(meta["lane_pid"], os.getpid())
        self.assertTrue(meta["launched_at"] and meta["ended_at"])

    def test_cap_off_or_a_cloud_session_does_not_wait(self):
        self.add_run("other", lane_pid=os.getpid())
        for extra in ({"LANES_LOCAL_CAP": "off"}, {"CLAUDE_CODE_REMOTE": "true"}):
            with self.subTest(extra=extra):
                if os.path.exists(self.capture):
                    os.remove(self.capture)
                result = self.run_lane(LANES_LOCAL_MAX_PROCESSES="0", LANES_MEM_WAIT="0", **extra)
                self.assertNotEqual(result.returncode, 70, result.stderr + result.stdout)
                self.assertTrue(os.path.isfile(self.capture))

    def test_dry_run_prints_the_cap_line_on_stdout(self):
        self.add_run("other", lane_pid=os.getpid())
        result = self.run_lane(("--dry-run",), LANES_LOCAL_MAX_PROCESSES="3", LANES_MEM_FAKE="6000:16300")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cap_lines(result.stdout), [
            "lane: local cap: 1 of 3 worker processes running on this PC ({} threads, 16 GB)".format(CPUS)])
        self.assertEqual(self.cap_lines(result.stderr), [])
        off = self.run_lane(("--dry-run",), LANES_LOCAL_CAP="off")
        self.assertEqual(self.cap_lines(off.stdout), ["lane: local cap off (LANES_LOCAL_CAP=off)"])

    def test_subagent_prep_answers_busy_at_the_subagent_cap_and_writes_no_run(self):
        self.add_subagent("busy-one")
        result = self.run_lane(("--subagent",), LANES_LOCAL_MAX_SUBAGENTS="1", LANES_MEM_WAIT="0",
                               LANES_MEM_FAKE="6000:16300")
        self.assertEqual(result.returncode, 70, result.stderr + result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.cap_lines(result.stderr), [
            "lane: local cap: 1 of 1 subagents running on this PC ({} threads, 16 GB); a Claude arm can run in a "
            "cloud session with --cloud".format(CPUS)])
        self.assertIn("local cap: 1 of 1 subagents still running on this PC after 0s", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state, "runs")))
        dry = self.run_lane(("--subagent", "--dry-run"), LANES_LOCAL_MAX_SUBAGENTS="1", LANES_MEM_FAKE="6000:16300")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(self.cap_lines(dry.stdout),
                         ["lane: local cap: 1 of 1 subagents running on this PC ({} threads, 16 GB)".format(CPUS)])
        cloud = self.run_lane(("--subagent",), LANES_LOCAL_MAX_SUBAGENTS="1", LANES_MEM_WAIT="0",
                              CLAUDE_CODE_REMOTE="true")
        self.assertEqual(cloud.returncode, 0, cloud.stderr)
        self.assertIn("prepared; launch it with the Agent tool", cloud.stdout)
        os.remove(lane.subagent_path("busy-one"))
        below = self.run_lane(("--subagent",), LANES_LOCAL_MAX_SUBAGENTS="1", LANES_MEM_WAIT="0")
        self.assertEqual(below.returncode, 0, below.stderr)


class UsageStatusCapTests(CapCase):
    def run_usage(self, *flags, **env):
        base = dict(os.environ, HOME=self.root, USERPROFILE=self.root,
                    CLAUDE_USAGE_DIR=os.path.join(self.root, "usage"), CODEX_HOME=os.path.join(self.root, "codex"),
                    CLAUDE_CONFIG_DIR=os.path.join(self.root, "claude"),
                    USAGE_OPTIMIZER_CLOUD_PROBE_MIN="off", USAGE_OPTIMIZER_AMP="off", NO_COLOR="1",
                    LANES_MEM_FAKE="6451:16300")
        return subprocess.run([sys.executable, USAGE, "--no-agy", "--no-codex-live"] + list(flags),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                              env=dict(base, **env), timeout=60, check=False)

    def local_line(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return next(line for line in result.stdout.splitlines() if line.startswith("Local: "))

    def test_local_line_and_json_carry_the_cap_and_the_running_counts(self):
        self.add_run("other", lane_pid=os.getpid())
        self.add_subagent("one")
        self.add_subagent("two")
        line = self.local_line(self.run_usage(LANES_LOCAL_MAX_PROCESSES="3", LANES_LOCAL_MAX_SUBAGENTS="5"))
        self.assertTrue(line.endswith(" | cap 3 processes, 5 subagents; running 1, 2"), line)
        result = self.run_usage("--json", LANES_LOCAL_MAX_PROCESSES="1", LANES_LOCAL_MAX_SUBAGENTS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["local"]["cap"],
                         {"max_processes": 1, "max_subagents": 1, "processes": 1, "subagents": 2, "threads": CPUS,
                          "basis": "env"})
        auto = json.loads(self.run_usage("--json").stdout)["local"]["cap"]
        self.assertEqual((auto["max_processes"], auto["max_subagents"], auto["basis"]),
                         (max(1, CPUS // 2), max(2, CPUS), "auto"))
        line = self.local_line(self.run_usage(LANES_LOCAL_CAP="off"))
        self.assertTrue(line.endswith(" | cap off (LANES_LOCAL_CAP=off); running 1, 2"), line)
        line = self.local_line(self.run_usage(CLAUDE_CODE_REMOTE="true"))
        self.assertTrue(line.endswith(" | cap off in a cloud session; running 1, 2"), line)
        off = json.loads(self.run_usage("--json", LANES_LOCAL_CAP="off").stdout)["local"]["cap"]
        self.assertEqual((off["max_processes"], off["max_subagents"], off["basis"]), (None, None, "off"))

    def test_singular_counts_read_as_one_process_and_one_subagent(self):
        cap = {"max_processes": 1, "max_subagents": 1, "processes": 0, "subagents": 0, "threads": 2, "basis": "env"}
        self.assertEqual(usage.cap_text(cap), "cap 1 process, 1 subagent; running 0, 0")


if __name__ == "__main__":
    unittest.main()
