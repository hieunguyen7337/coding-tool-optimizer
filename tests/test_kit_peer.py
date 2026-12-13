import base64
import importlib.machinery
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "bin", "kit-peer")
loader = importlib.machinery.SourceFileLoader("kit_peer_tested", SCRIPT)
kit_peer = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(kit_peer)

WINDOWS = os.name == "nt"


def find_powershell():
    return shutil.which("powershell") or shutil.which("pwsh")


def find_working_sh():
    sh = shutil.which("sh")
    if not sh:
        return None
    if WINDOWS:
        # On Windows, a PATH sh may be WSL or an MSYS stub blocked in restricted environments.
        try:
            res = subprocess.run([sh, "-c", "echo ok"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            if res.returncode != 0 or b"ok" not in res.stdout:
                return None
        except (OSError, subprocess.SubprocessError):
            return None
    return sh


POWERSHELL = find_powershell()
SH = find_working_sh()


FAKE_SSH_PY = r'''
import os
import shlex
import shutil
import subprocess
import sys

VALUE_OPTS = set("bcDeEFfiJlLmOopQRSWw")

def parse_ssh_args(argv):
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            i += 1
            break
        if tok.startswith("-") and len(tok) >= 2:
            if len(tok) == 2 and tok[1] in VALUE_OPTS:
                i += 2
                continue
            i += 1
            continue
        break
    if i >= len(argv):
        sys.stderr.write("fake-ssh: missing host\n")
        sys.exit(255)
    host = argv[i]
    rest = argv[i + 1:]
    return host, " ".join(rest)

def main():
    if os.environ.get("FAKE_SSH_FAIL"):
        sys.stderr.write(os.environ["FAKE_SSH_FAIL"] + "\n")
        sys.exit(255)
    host, remote_cmd = parse_ssh_args(sys.argv[1:])
    fake_os = os.environ.get("FAKE_SSH_OS", "windows" if os.name == "nt" else "linux")
    if remote_cmd == "uname -s":
        if fake_os == "linux":
            sys.stdout.write("Linux\n")
            sys.exit(0)
        if fake_os == "darwin":
            sys.stdout.write("Darwin\n")
            sys.exit(0)
        sys.stderr.write("'uname' is not recognized as an internal or external command.\n")
        sys.exit(1)
    if remote_cmd in ("ver", "cmd /c ver"):
        if fake_os == "windows":
            sys.stdout.write("\nMicrosoft Windows [Version 10.0.22631.1]\n")
            sys.exit(0)
        sys.stderr.write("ver: command not found\n")
        sys.exit(1)
    if remote_cmd.startswith("powershell "):
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if not ps:
            sys.stderr.write("powershell not found\n")
            sys.exit(127)
        parts = shlex.split(remote_cmd)
        proc = subprocess.run([ps] + parts[1:], stdin=subprocess.DEVNULL)
        sys.exit(proc.returncode)
    sh = os.environ.get("FAKE_SSH_SH") or shutil.which("sh")
    if not sh:
        sys.stderr.write("sh not found\n")
        sys.exit(127)
    proc = subprocess.run([sh, "-c", remote_cmd], stdin=subprocess.DEVNULL)
    sys.exit(proc.returncode)

if __name__ == "__main__":
    main()
'''


FAKE_CLAUDE_PY = r'''
import json
import os
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.340 (Claude Code)")
    sys.exit(0)

stdin_data = sys.stdin.read()
record = {
    "argv": args,
    "cwd": os.getcwd(),
    "stdin_empty": stdin_data == "",
}
log_path = os.environ.get("FAKE_CLAUDE_LOG")
if log_path:
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False))

prompt = ""
if "-p" in args:
    idx = args.index("-p")
    if idx + 1 < len(args):
        prompt = args[idx + 1]

print(json.dumps({"type": "system", "subtype": "init"}))
print(json.dumps({"type": "assistant", "timestamp": "2026-12-13T05:10:00Z", "message": {"content": [{"type": "text", "text": "Echoing prompt"}, {"type": "tool_use", "name": "Read", "input": {"file_path": "README.md"}}]}}))
print(json.dumps({"type": "result", "subtype": "success", "result": "GOT:" + prompt, "total_cost_usd": 0.0123}, ensure_ascii=False))
exit_code = int(os.environ.get("FAKE_CLAUDE_EXIT", "0"))
sys.exit(exit_code)
'''


class KitPeerUnitTest(unittest.TestCase):
    def test_source_is_ascii(self):
        with open(SCRIPT, "rb") as handle:
            raw = handle.read().decode("utf-8")
        non_ascii = [ch for ch in raw if ord(ch) >= 128]
        self.assertEqual(non_ascii, [])

    def test_build_far_command_windows_encodes_utf16le_and_json_args(self):
        special = 'caf\u00e9 "x" $HOME %PATH% & a\'b\nline2'
        cmd = kit_peer.build_far_command("windows", "Write-Output '__ARGS_B64__'", {"prompt": special})
        self.assertTrue(cmd.startswith("powershell -NoProfile -NonInteractive -EncodedCommand "))
        b64 = cmd.split(" -EncodedCommand ", 1)[1]
        script = base64.b64decode(b64).decode("utf-16-le")
        self.assertIn("[Text.UTF8Encoding]::new($false)", script)
        self.assertIn("[Console]::OutputEncoding=", script)
        self.assertNotIn("caf\u00e9", script)
        self.assertNotIn("%PATH%", script)

    def test_build_far_command_posix_uses_shlex_and_base64_with_macos_fallback(self):
        special = 'caf\u00e9 "x" $HOME %PATH% & a\'b\nline2'
        cmd = kit_peer.build_far_command("darwin", 'p=$(b64d "$1")', [special])
        self.assertTrue(cmd.startswith("sh -c "))
        self.assertIn("base64 -d", cmd)
        self.assertIn("base64 -D", cmd)
        self.assertNotIn("caf", cmd)
        self.assertNotIn("%PATH%", cmd)
        parts = shlex.split(cmd)
        self.assertEqual(parts[0:2], ["sh", "-c"])
        self.assertEqual(base64.b64decode(parts[-1]).decode("utf-8"), special)

    def test_condense_event_formats_user_assistant_tool_result(self):
        u = kit_peer.condense_event({"type": "user", "timestamp": "2026-12-13T05:10:00Z", "message": {"content": "hello world"}})
        self.assertEqual(len(u), 1)
        self.assertIn(" user: hello world", u[0])

        a = kit_peer.condense_event({
            "type": "assistant",
            "timestamp": "2026-12-13T05:10:00Z",
            "message": {"content": [
                {"type": "text", "text": "checking " + ("x" * 350)},
                {"type": "tool_use", "name": "Bash", "input": {"command": "echo " + ("y" * 200)}},
            ]},
        })
        self.assertEqual(len(a), 2)
        self.assertIn(" assistant: ", a[0])
        self.assertLessEqual(len(a[0].split(" assistant: ", 1)[1]), 300)
        self.assertIn(" tool Bash: ", a[1])
        self.assertLessEqual(len(a[1].split(" tool Bash: ", 1)[1]), 160)

        r = kit_peer.condense_event({"type": "result", "result": "done " + ("z" * 200)})
        self.assertEqual(len(r), 1)
        self.assertIn(" result: ", r[0])
        self.assertLessEqual(len(r[0].split(" result: ", 1)[1]), 160)


class KitPeerEndToEndMixin:
    FAR_OS = None

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.home = os.path.join(self.root, "home")
        self.projects = os.path.join(self.home, ".claude", "projects", "p1")
        os.makedirs(self.projects, exist_ok=True)
        self.peers_file = os.path.join(self.root, "peers.json")
        self.claude_log = os.path.join(self.root, "claude-invoked.json")

        self.session_id = "11111111-2222-3333-4444-555555555555"
        self.transcript_path = os.path.join(self.projects, self.session_id + ".jsonl")
        events = [
            {"type": "system", "subtype": "init", "timestamp": "2026-12-13T01:00:00Z"},
            {"type": "user", "timestamp": "2026-12-13T01:00:05Z", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ignored"}]}},
            {"type": "user", "timestamp": "2026-12-13T01:01:00Z", "message": {"role": "user", "content": "First real user prompt for p1"}},
            {"type": "assistant", "timestamp": "2026-12-13T01:01:10Z", "message": {"content": [{"type": "text", "text": "Let me inspect the repo."}]}},
            {"type": "assistant", "timestamp": "2026-12-13T01:01:20Z", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "git status"}}]}},
            {"type": "result", "timestamp": "2026-12-13T01:01:30Z", "result": "All clean."},
        ]
        with open(self.transcript_path, "w", encoding="utf-8", newline="\n") as fh:
            for item in events:
                fh.write(json.dumps(item) + "\n")

        # Subagent transcript should be ignored by sessions.
        sub_dir = os.path.join(self.projects, self.session_id, "subagents")
        os.makedirs(sub_dir, exist_ok=True)
        with open(os.path.join(sub_dir, "agent-99999999-aaaa.jsonl"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"type": "user", "message": {"content": "Subagent prompt"}}) + "\n")

        self.settings_path = os.path.join(self.home, ".claude", "settings.json")
        with open(self.settings_path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"theme": "dark", "env": {"FOO": "bar"}, "crossSessionInbound": "hold"}, fh, indent=2)
            fh.write("\n")

        self.fake_ssh = self._install_script("fake-ssh", FAKE_SSH_PY)
        self.fake_claude = self._install_script("claude", FAKE_CLAUDE_PY)

    def tearDown(self):
        self.temp.cleanup()

    def _install_script(self, name, py_body):
        py_path = os.path.join(self.root, name + ".py")
        with open(py_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(py_body)
        if WINDOWS:
            cmd_path = os.path.join(self.root, name + ".cmd")
            with open(cmd_path, "w", encoding="utf-8", newline="\r\n") as fh:
                fh.write('@"%s" "%s" %%*\r\n' % (sys.executable, py_path))
            return cmd_path
        sh_path = os.path.join(self.root, name)
        with open(sh_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write('#!/usr/bin/env sh\nexec %s %s "$@"\n' % (shlex.quote(sys.executable), shlex.quote(py_path)))
        os.chmod(sh_path, 0o755)
        return sh_path

    def run_cli(self, argv, extra_env=None, stdin_text=None):
        env = dict(os.environ)
        env["HOME"] = self.home
        env["USERPROFILE"] = self.home
        env["KIT_PEER_FILE"] = self.peers_file
        # A JSON list on Windows: a .cmd wrapper would cut the multi-line far command at its first newline.
        env["KIT_PEER_SSH"] = (json.dumps([sys.executable, os.path.join(self.root, "fake-ssh.py")]) if WINDOWS
                               else self.fake_ssh)
        env["FAKE_SSH_OS"] = self.FAR_OS
        env["FAKE_CLAUDE_LOG"] = self.claude_log
        if SH:
            env["FAKE_SSH_SH"] = SH
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, SCRIPT] + argv,
            env=env,
            input=stdin_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )

    def add_peer(self, name="box1"):
        res = self.run_cli(["add", name, "--ssh", "box1-alias", "--claude", self.fake_claude])
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def test_add_list_remove_round_trip(self):
        self.add_peer("box1")
        with open(self.peers_file, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertIn("peers", saved)
        entry = saved["peers"]["box1"]
        self.assertEqual(entry["ssh"], "box1-alias")
        self.assertEqual(entry["os"], self.FAR_OS)
        self.assertEqual(entry["claude"], self.fake_claude)
        self.assertEqual(entry["claude_version"], "2.1.340 (Claude Code)")
        self.assertTrue(entry["home"])
        self.assertRegex(entry["added"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        listed = self.run_cli(["list", "--json"])
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout)["peers"]["box1"]["ssh"], "box1-alias")

        removed = self.run_cli(["remove", "box1"])
        self.assertEqual(removed.returncode, 0, removed.stderr)
        listed2 = self.run_cli(["list", "--json"])
        self.assertEqual(json.loads(listed2.stdout)["peers"], {})

    def test_unknown_name_exits_3(self):
        for argv in (
            ["remove", "nope"],
            ["doctor", "nope"],
            ["sessions", "nope"],
            ["read", "nope", self.session_id],
            ["run", "nope", "-p", "hi"],
            ["send", "nope", self.session_id, "-m", "hi"],
            ["inbound", "nope"],
        ):
            res = self.run_cli(argv)
            self.assertEqual(res.returncode, 3, (argv, res.stderr))

    def test_ssh_failure_exits_4_with_last_stderr_line(self):
        self.add_peer("box1")
        res = self.run_cli(["doctor", "box1"], extra_env={"FAKE_SSH_FAIL": "first line\nssh: connect failed"})
        self.assertEqual(res.returncode, 4)
        self.assertEqual(res.stderr.strip(), "ssh: connect failed")

    def test_doctor_reports_status(self):
        self.add_peer("box1")
        res = self.run_cli(["doctor", "box1", "--json"])
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["ssh_ok"])
        self.assertEqual(data["os"], self.FAR_OS)
        self.assertEqual(data["claude_version"], "2.1.340 (Claude Code)")
        self.assertTrue(data["projects_dir_exists"])
        self.assertEqual(data["crossSessionInbound"], "hold")
        self.assertIsInstance(data["round_trip_ms"], (int, float))

    def test_sessions_lists_session_with_first_prompt_and_ignores_subagents(self):
        self.add_peer("box1")
        res = self.run_cli(["sessions", "box1", "--json"])
        self.assertEqual(res.returncode, 0, res.stderr)
        sessions = json.loads(res.stdout)["sessions"]
        self.assertEqual(len(sessions), 1)
        item = sessions[0]
        self.assertEqual(item["id"], self.session_id)
        self.assertEqual(item["project"], "p1")
        self.assertGreater(item["size"], 0)
        self.assertRegex(item["mtime"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(item["prompt"], "First real user prompt for p1")

    def test_read_condensed_tail_and_raw(self):
        self.add_peer("box1")
        res = self.run_cli(["read", "box1", self.session_id])
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = res.stdout.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertIn("user: First real user prompt for p1", lines[0])
        self.assertIn("assistant: Let me inspect the repo.", lines[1])
        self.assertIn("tool Bash:", lines[2])
        self.assertIn("result: All clean.", lines[3])

        tail = self.run_cli(["read", "box1", self.session_id, "--tail", "2"])
        self.assertEqual(tail.returncode, 0, tail.stderr)
        self.assertEqual(tail.stdout.splitlines(), lines[-2:])

        raw = self.run_cli(["read", "box1", self.session_id, "--raw", "--tail", "1"])
        self.assertEqual(raw.returncode, 0, raw.stderr)
        self.assertEqual(json.loads(raw.stdout)["result"], "All clean.")

    def test_run_preserves_special_prompt_and_closes_stdin(self):
        self.add_peer("box1")
        tricky = 'caf\u00e9 "x" $HOME %PATH% & a\'b\nline2'
        workdir = os.path.join(self.root, "work")
        os.makedirs(workdir, exist_ok=True)
        res = self.run_cli([
            "run", "box1", "-C", workdir, "--model", "sonnet", "--effort", "high",
            "--max-turns", "3", "--permission-mode", "acceptEdits", "-p", tricky,
        ])
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(self.claude_log, "r", encoding="utf-8") as fh:
            invoked = json.load(fh)
        argv = invoked["argv"]
        self.assertTrue(invoked["stdin_empty"])
        self.assertEqual(argv[argv.index("-p") + 1], tricky)
        self.assertIn("--output-format", argv)
        self.assertIn("stream-json", argv)
        self.assertIn("--verbose", argv)
        self.assertIn("--permission-mode", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertIn("total_cost_usd: $0.0123", res.stdout)

    def test_run_propagates_claude_exit_code_and_omits_permission_mode_by_default(self):
        self.add_peer("box1")
        res = self.run_cli(["run", "box1", "-p", "hello"], extra_env={"FAKE_CLAUDE_EXIT": "7"})
        self.assertEqual(res.returncode, 7)
        with open(self.claude_log, "r", encoding="utf-8") as fh:
            argv = json.load(fh)["argv"]
        self.assertNotIn("--permission-mode", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_send_advises_sendmessage_and_resumes(self):
        self.add_peer("box1")
        res = self.run_cli(["send", "box1", self.session_id, "-m", "ping"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("SendMessage", res.stdout)
        self.assertIn("crossSessionInbound", res.stdout)
        with open(self.claude_log, "r", encoding="utf-8") as fh:
            argv = json.load(fh)["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], self.session_id)
        self.assertEqual(argv[argv.index("-p") + 1], "ping")

    def test_inbound_accept_keeps_other_keys_and_writes_backup(self):
        self.add_peer("box1")
        res = self.run_cli(["inbound", "box1", "accept"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("accept", res.stdout)

        with open(self.settings_path, "r", encoding="utf-8") as fh:
            updated = json.load(fh)
        self.assertEqual(updated["crossSessionInbound"], "accept")
        self.assertEqual(updated["theme"], "dark")
        self.assertEqual(updated["env"], {"FOO": "bar"})

        backup_path = self.settings_path + ".bak-kit-peer"
        self.assertTrue(os.path.exists(backup_path))
        with open(backup_path, "r", encoding="utf-8") as fh:
            backup = json.load(fh)
        self.assertEqual(backup["crossSessionInbound"], "hold")
        self.assertEqual(backup["theme"], "dark")

    def test_inbound_local_accept_keeps_other_keys_and_writes_backup(self):
        res = self.run_cli(["inbound", "--local", "accept"])
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(self.settings_path, "r", encoding="utf-8") as fh:
            updated = json.load(fh)
        self.assertEqual(updated["crossSessionInbound"], "accept")
        self.assertEqual(updated["theme"], "dark")
        self.assertTrue(os.path.exists(self.settings_path + ".bak-kit-peer"))


@unittest.skipIf(POWERSHELL is None, "powershell/pwsh is not on PATH")
class KitPeerWindowsPathTest(KitPeerEndToEndMixin, unittest.TestCase):
    FAR_OS = "windows"


@unittest.skipIf(SH is None, "working sh is not on PATH")
@unittest.skipIf(WINDOWS, "the POSIX far side runs on Linux and macOS; under Git sh on Windows the fakes go through cmd")
class KitPeerPosixPathTest(KitPeerEndToEndMixin, unittest.TestCase):
    FAR_OS = "linux"


class KitPeerFollowMockTest(unittest.TestCase):
    def test_follow_tracks_byte_offset_until_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            peers_file = os.path.join(tmp, "peers.json")
            with open(peers_file, "w", encoding="utf-8") as fh:
                json.dump({"peers": {"box1": {"ssh": "h1", "os": "linux", "claude": "claude",
                                              "claude_version": "1.0", "home": "/h", "added": "2026-12-13T00:00:00Z"}}}, fh)
            line1 = (json.dumps({"type": "user", "message": {"content": "one"}}) + "\n").encode("utf-8")
            line2 = (json.dumps({"type": "result", "result": "two"}) + "\n").encode("utf-8")
            calls = []

            def fake_ssh(host, cmd, timeout=None):
                calls.append(cmd)
                if len(calls) == 1:
                    return 0, line1, b""
                return 0, line2, b""

            sleeps = []

            def fake_sleep(secs):
                sleeps.append(secs)
                if len(sleeps) >= 2:
                    raise KeyboardInterrupt()

            args = kit_peer.build_parser().parse_args(["read", "box1", "11111111-2222-3333-4444-555555555555", "--follow"])
            with mock.patch.dict(os.environ, {"KIT_PEER_FILE": peers_file}), \
                 mock.patch.object(kit_peer, "run_ssh_checked", side_effect=fake_ssh), \
                 mock.patch.object(kit_peer.time, "sleep", side_effect=fake_sleep):
                kit_peer.cmd_read(args)

            self.assertEqual(len(calls), 2)
            self.assertEqual(sleeps, [5.0, 5.0])
            # Second call encodes the byte offset len(line1).
            self.assertIn(base64.b64encode(str(len(line1)).encode("ascii")).decode("ascii"), calls[1])


if __name__ == "__main__":
    unittest.main()
