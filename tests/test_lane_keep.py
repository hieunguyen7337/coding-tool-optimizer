"""The keep check: a brief is compared with the project's keep-list and promise ledger before dispatch."""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import unittest
import uuid


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LANE_PATH = os.path.join(ROOT, "bin", "lane")


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


lane = load("lane_keep_lane", LANE_PATH)

KEEP = textwrap.dedent("""\
    # Keep-list
    <!-- KEEP-99 in a comment is not an item -->
    | id | what it does | where | owner |
    |---|---|---|---|
    | KEEP-1 | The card folds into a bar as you scroll | card.tsx:206 | owner 2026-11-03: "the best" |
    | KEEP-2 | Four bottom tabs | tabs.tsx:10 | |
    """)
LEDGER = textwrap.dedent("""\
    # Promise ledger
    | id | date | promised to the owner | owner's words | status |
    |---|---|---|---|---|
    | L-1 | 2026-11-03 | The moon keeps travelling | "full motion" | open |
    """)
HOLD_REPLY = ("KEEP-1 | BLOCK | the fold is dropped | Require the card to fold into the bar.\n"
              "KEEP-2 | NOTE | tabs not named | Keep the four tabs.\nVERDICT: HOLD")
PASS_REPLY = "KEEP-2 | NOTE | tabs not named | Keep the four tabs.\nVERDICT: PASS"

FAKE = textwrap.dedent("""\
    import json, os, sys
    prompt = sys.stdin.read()
    if "--tools" in sys.argv:
        with open(os.environ["KEEP_CALLS"], "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "prompt": prompt}) + "\\n")
        mode = os.environ.get("KEEP_MODE", "reply")
        if mode == "crash":
            sys.stderr.write("boom\\n")
            sys.exit(1)
        reply = open(os.environ["KEEP_REPLY"], encoding="utf-8").read()
        print(json.dumps({"type": "result", "is_error": False, "result": reply, "total_cost_usd": 0.0021}))
        sys.exit(0)
    open("touched.txt", "w", encoding="utf-8").write("x\\n")
    print(json.dumps({"session_id": "sess-test", "is_error": False, "result": "done",
                      "total_cost_usd": 0, "usage": {"input_tokens": 1, "output_tokens": 1}}))
    """)


def force_rmtree(path):
    def retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)


class ParseAndPromptTests(unittest.TestCase):
    def test_a_block_line_or_a_hold_verdict_holds(self):
        verdict, items, blocks = lane.keep_check_parse(HOLD_REPLY)
        self.assertEqual(verdict, "HOLD")
        self.assertEqual(len(items), 2)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(lane.keep_check_parse(PASS_REPLY)[0], "PASS")
        # A BLOCK item under a PASS verdict still holds: the two disagreed once in 66 checks.
        self.assertEqual(lane.keep_check_parse("KEEP-1 | BLOCK | lost | add\nVERDICT: PASS")[0], "HOLD")
        self.assertEqual(lane.keep_check_parse("**VERDICT: PASS**")[0], "PASS")
        # A KEEP BLOCK holds even when the reply was cut off before its verdict line.
        self.assertEqual(lane.keep_check_parse("KEEP-1 | BLOCK | lost | add")[0], "HOLD")
        self.assertIsNone(lane.keep_check_parse("KEEP-1 | NOTE | lost | add")[0])
        # A BLOCK on a ledger row is a NOTE, and a HOLD that rests on it passes.
        verdict, items, blocks = lane.keep_check_parse("L-3 | BLOCK | promise | add\nVERDICT: HOLD")
        self.assertEqual((verdict, len(items), blocks), ("PASS", 1, []))
        # The KEEP id may sit in any column before the BLOCK cell.
        self.assertEqual(lane.keep_check_parse("brief.md | KEEP-1 | BLOCK | lost | add\nVERDICT: HOLD")[0], "HOLD")

    def test_header_and_rule_rows_are_not_items(self):
        reply = "id | BLOCK or NOTE | what is lost | line\n|:---|:---:|---|---:|\n| --- | --- | --- |\n" + PASS_REPLY
        self.assertEqual(lane.keep_check_parse(reply)[1], ["KEEP-2 | NOTE | tabs not named | Keep the four tabs."])

    def test_the_prompt_inlines_the_files_and_names_the_ledger_only_when_there_is_one(self):
        prompt = lane.keep_check_prompt("Rebuild the Decks page.", KEEP, LEDGER)
        self.assertIn("<brief>\nRebuild the Decks page.\n</brief>", prompt)
        self.assertIn("KEEP-1 | The card folds", prompt)
        self.assertNotIn("KEEP-99", prompt)
        self.assertIn("<ledger>", prompt)
        self.assertIn("BLOCK only for", prompt)
        # Ledger items are NOTE only: as BLOCKs they held 4 of 6 untouched briefs (FINDINGS §22).
        self.assertNotIn("a ledger promise", prompt)
        self.assertIn("ledger items that the brief's work covers", prompt)
        alone = lane.keep_check_prompt("Rebuild the Decks page.", KEEP, None)
        self.assertNotIn("<ledger>", alone)
        self.assertNotIn("ledger promise", alone)
        self.assertIn("use no tools", alone)


class KeepTests(unittest.TestCase):
    def setUp(self):
        self.old_env = os.environ.copy()
        self.root = os.path.join(os.path.dirname(__file__), ".lane-keep-{}-{}".format(os.getpid(), uuid.uuid4().hex))
        os.makedirs(self.root)
        self.state = os.path.join(self.root, "state")
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(self.workspace)
        self.calls = os.path.join(self.root, "calls.jsonl")
        self.reply = os.path.join(self.root, "reply.txt")
        write(self.reply, HOLD_REPLY)
        bin_dir = os.path.join(self.root, "bin")
        script = os.path.join(bin_dir, "fake_claude.py")
        write(script, FAKE)
        if os.name == "nt":
            self.launcher = os.path.join(bin_dir, "claude.cmd")
            write(self.launcher, '@echo off\n"{}" "{}" %*\n'.format(sys.executable, script))
        else:
            self.launcher = os.path.join(bin_dir, "claude")
            write(self.launcher, "#!/bin/sh\nexec {} {} \"$@\"\n".format(sys.executable, script))
            os.chmod(self.launcher, 0o755)
        self.brief = os.path.join(self.root, "brief.md")
        write(self.brief, "Rebuild the Decks page in the Fluid design.\n")
        self.keep_dir = os.path.join(self.root, "keep")
        self.runs = 0

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        force_rmtree(self.root)

    def env(self, **extra):
        env = dict(os.environ, LANES_STATE=self.state, LANE_NO_USAGE="1", LANE_NO_ETA="1", LANES_MEM_CHECK="off",
                   PYTHONUTF8="1", LANES_CONFIG=os.path.join(self.root, "config"),
                   LANES_ARMS=os.path.join(ROOT, "arms.json"),
                   LANES_ARMS_LOCAL=os.path.join(self.root, "no-local-arms.json"),
                   LANES_CLAUDE_BIN=self.launcher, GIT_CEILING_DIRECTORIES=self.root, LANES_FACTS="off",
                   KEEP_CALLS=self.calls, KEEP_REPLY=self.reply, LANES_KEEP_DIR=self.keep_dir)
        env.pop("USAGE_OPTIMIZER_MODE", None)
        env.pop("LANES_KEEP_CHECK", None)
        env.update(extra)
        return env

    def run_lane(self, extra=(), unit_class="substantive", **env):
        self.runs += 1
        self.outdir = os.path.join(self.root, "run-{}".format(self.runs))
        argv = [sys.executable, LANE_PATH, "haiku", "-C", self.workspace, "-b", self.brief, "-e", "xhigh",
                "--class", unit_class, "--outdir", self.outdir] + list(extra)
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env(**env),
                              encoding="utf-8", errors="replace", timeout=60, check=False)

    def run_keep(self, *args, **env):
        return subprocess.run([sys.executable, LANE_PATH, "keep"] + list(args), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=self.env(**env), encoding="utf-8", errors="replace",
                              timeout=60, check=False)

    def check_calls(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls, encoding="utf-8") as stream:
            return [json.loads(line) for line in stream]

    def meta(self):
        with open(os.path.join(self.outdir, "meta.json"), encoding="utf-8") as stream:
            return json.load(stream)

    def seed(self, keep=KEEP, ledger=LEDGER):
        write(os.path.join(self.keep_dir, "keep.md"), keep)
        if ledger is not None:
            write(os.path.join(self.keep_dir, "promises.md"), ledger)

    def test_without_a_keep_list_nothing_is_checked(self):
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.check_calls(), [])
        self.assertNotIn("keep_check", self.meta())
        # A fresh template has no KEEP items yet, so it does not check either.
        init = self.run_keep("init", "-C", self.workspace)
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.keep_dir, "keep.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.keep_dir, "promises.md")))
        self.assertEqual(self.run_lane().returncode, 0)
        self.assertEqual(self.check_calls(), [])
        again = self.run_keep("init", "-C", self.workspace)
        self.assertIn("kept", again.stdout)

    def test_a_hold_stops_the_unit_and_keep_ok_lets_it_go_with_the_reason(self):
        self.seed()
        result = self.run_lane()
        self.assertEqual(result.returncode, lane.KEEP_CHECK_EXIT, result.stderr)
        self.assertIn("keep check HOLD", result.stderr)
        self.assertIn("KEEP-1 | BLOCK", result.stderr)
        self.assertIn("--keep-ok", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "touched.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.outdir, "meta.json")))
        calls = self.check_calls()
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-haiku-5-5")
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("Rebuild the Decks page", calls[0]["prompt"])
        self.assertIn("<ledger>", calls[0]["prompt"])
        self.assertNotEqual(os.path.normcase(os.path.realpath(calls[0]["cwd"])),
                            os.path.normcase(os.path.realpath(self.workspace)))
        ok = self.run_lane(["--keep-ok", "owner 2026-12-05: drop the fold"])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.workspace, "touched.txt")))
        record = self.meta()["keep_check"]
        self.assertEqual(record["verdict"], "HOLD")
        self.assertEqual(record["override"], "owner 2026-12-05: drop the fold")
        # The unchanged brief reused the logged verdict: still one model call.
        self.assertTrue(record["cached"])
        self.assertEqual(len(self.check_calls()), 1)

    def test_a_pass_dispatches_and_is_recorded(self):
        self.seed()
        write(self.reply, PASS_REPLY)
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("keep check PASS", result.stderr)
        self.assertIn("KEEP-2 | NOTE", result.stderr)
        record = self.meta()["keep_check"]
        self.assertEqual(record["verdict"], "PASS")
        self.assertEqual(record["list_usd"], 0.0021)
        self.assertTrue(record["ledger"])
        with open(os.path.join(self.state, "keep-checks.jsonl"), encoding="utf-8") as stream:
            logged = [json.loads(line) for line in stream]
        self.assertEqual(logged[-1]["verdict"], "PASS")

    def test_a_changed_brief_is_checked_again(self):
        self.seed()
        self.assertEqual(self.run_lane().returncode, lane.KEEP_CHECK_EXIT)
        write(self.brief, "Rebuild the Decks page in the Fluid design. Keep the card fold (KEEP-1).\n")
        write(self.reply, PASS_REPLY)
        self.assertEqual(self.run_lane().returncode, 0)
        self.assertEqual(len(self.check_calls()), 2)

    def test_skips_off_switches_and_read_only_units(self):
        self.seed()
        self.assertEqual(self.run_lane(unit_class="review").returncode, 0)
        self.assertEqual(self.meta()["keep_check"]["verdict"], "SKIP")
        self.assertEqual(self.run_lane(["--no-keep-check"]).returncode, 0)
        self.assertEqual(self.run_lane(LANES_KEEP_CHECK="off").returncode, 0)
        self.assertEqual(self.run_lane(["--ro"]).returncode, 0)
        self.assertEqual(self.check_calls(), [])
        dry = self.run_lane(["--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("keep check skipped: dry run", dry.stderr)
        self.assertEqual(self.check_calls(), [])

    def test_a_check_that_cannot_run_lets_the_unit_go(self):
        self.seed(ledger=None)
        result = self.run_lane(KEEP_MODE="crash")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("keep check could not run", result.stderr)
        record = self.meta()["keep_check"]
        self.assertEqual(record["verdict"], "ERROR")
        self.assertFalse(record["ledger"])
        write(self.reply, "I could not decide.")
        self.assertEqual(self.run_lane().returncode, 0)
        self.assertEqual(self.meta()["keep_check"]["reason"], "no VERDICT line")

    def test_a_launcher_error_is_an_error_record_not_a_refusal(self):
        self.seed()
        old = lane.with_launcher

        def broken(command, executable):
            raise lane.LaneError("cannot unwrap the shim", 8)
        lane.with_launcher = broken
        try:
            os.environ.update(LANES_STATE=self.state, LANES_KEEP_DIR=self.keep_dir)
            record = lane.keep_check(self.workspace, "Rebuild the Decks page.\n", "substantive")
        finally:
            lane.with_launcher = old
        self.assertEqual(record["verdict"], "ERROR")
        self.assertIn("cannot unwrap the shim", record["reason"])

    def test_rows_without_ids_warn_and_a_relative_keep_dir_follows_the_unit(self):
        write(os.path.join(self.keep_dir, "keep.md"),
              "| id | what | where | owner |\n|---|---|---|---|\n| K1 | The card folds | card.tsx:1 | |\n")
        result = self.run_lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("has rows but no KEEP-<n> ids", result.stderr)
        self.assertEqual(self.check_calls(), [])
        os.environ["LANES_KEEP_DIR"] = os.path.join("..", "keep")
        folder, source = lane.keep_folder(self.workspace)
        self.assertEqual(source, "LANES_KEEP_DIR")
        self.assertEqual(os.path.normcase(folder), os.path.normcase(os.path.normpath(self.keep_dir)))

    def test_keep_check_command_exits_9_on_hold(self):
        self.seed()
        result = self.run_keep("check", "-C", self.workspace, "-b", self.brief, "--json")
        self.assertEqual(result.returncode, lane.KEEP_CHECK_EXIT, result.stderr)
        self.assertEqual(json.loads(result.stdout)["verdict"], "HOLD")
        write(self.reply, PASS_REPLY)
        write(self.brief, "Fix a typo in the README.\n")
        self.assertEqual(self.run_keep("check", "-C", self.workspace, "-b", self.brief).returncode, 0)

    def test_worktrees_share_the_state_folder_and_a_committed_kit_folder_wins(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=self.root)
        git = lambda *args: subprocess.run(["git"] + list(args), cwd=self.workspace, env=env, check=True,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        git("init", "-q")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "x")
        tree = os.path.join(self.root, "tree")
        git("worktree", "add", "-q", tree)
        os.environ.pop("LANES_KEEP_DIR", None)
        os.environ["LANES_STATE"] = self.state
        main_folder, main_source = lane.keep_folder(self.workspace)
        tree_folder, _ = lane.keep_folder(tree)
        self.assertEqual(main_source, "state")
        self.assertEqual(main_folder, tree_folder)
        self.assertTrue(main_folder.startswith(os.path.join(self.state, "keep")))
        write(os.path.join(tree, ".kit", "keep.md"), KEEP)
        folder, source = lane.keep_folder(tree)
        self.assertEqual(source, "repository")
        self.assertEqual(os.path.normcase(folder), os.path.normcase(os.path.join(os.path.realpath(tree), ".kit")))


if __name__ == "__main__":
    unittest.main()
