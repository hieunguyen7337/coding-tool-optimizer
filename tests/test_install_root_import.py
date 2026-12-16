import glob
import os
import shutil
import subprocess
import tempfile
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WINDOWS = os.name == "nt"


def find_bash():
    # On Windows `bash` on PATH may be WSL's, which cannot see this checkout's Windows paths.
    if WINDOWS:
        for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if os.path.exists(candidate):
                return candidate
        return None
    return shutil.which("bash")


BASH = find_bash()
HEADING = "# Coding Tool Optimizer policy (shared across machines; edit its source, not this line)"
OLD_HEADING = "# Usage policy (shared across machines; edit the kit, not this line)"
ROOT_LINE = "@~/.claude/usage-optimizer/ROOT.md"
POLICY_LINE = "@~/.claude/usage-optimizer/POLICY.md"
KIT_POLICY_LINE = "@~/.claude/kit/POLICY.md"


def read_bytes(path):
    with open(path, "rb") as stream:
        return stream.read()


@unittest.skipIf(BASH is None, "Git Bash (or bash) is not installed")
class RootImportTests(unittest.TestCase):
    def setUp(self):
        self.temps = []
        self.new_home()

    def tearDown(self):
        for temp in self.temps:
            temp.cleanup()

    def new_home(self):
        # A fresh temporary HOME, so the real ~/.claude is never touched.
        temp = tempfile.TemporaryDirectory()
        self.temps.append(temp)
        self.home = os.path.realpath(temp.name)
        self.claude = os.path.join(self.home, ".claude")
        self.claude_md = os.path.join(self.claude, "CLAUDE.md")

    def install(self, *args):
        # --no-view skips the mobile view, which these tests do not touch; the CLAUDE.md step still runs.
        env = dict(os.environ)
        env.update({"HOME": self.home, "USERPROFILE": self.home, "USAGE_OPTIMIZER_SKIP_CLI_CHECK": "1"})
        env.pop("CLAUDE_CONFIG_DIR", None)
        result = subprocess.run(
            [BASH, ROOT.replace("\\", "/") + "/install.sh", "--no-view", *args],
            cwd=self.home, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", timeout=300, check=False,
        )
        self.assertEqual(result.returncode, 0, "install.sh failed:\n%s\n%s" % (result.stdout, result.stderr))
        return result

    def write_claude_md(self, text):
        os.makedirs(self.claude, exist_ok=True)
        with open(self.claude_md, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)

    def read_claude_md(self):
        with open(self.claude_md, encoding="utf-8", newline="") as stream:
            return stream.read()

    def claude_md_backups(self):
        return sorted(glob.glob(os.path.join(self.claude, "backups", "usage-optimizer-*", "CLAUDE.md")))

    def test_fresh_install_imports_root_md_once_and_never_policy_md(self):
        self.install()
        lines = self.read_claude_md().splitlines()
        self.assertEqual(lines, ["", HEADING, ROOT_LINE])
        self.assertEqual(lines.count(ROOT_LINE), 1)
        self.assertNotIn(POLICY_LINE, lines)
        self.assertNotIn(KIT_POLICY_LINE, lines)
        # The kit ships ROOT.md beside POLICY.md, so the import resolves after a fresh install.
        with open(os.path.join(ROOT, "ROOT.md"), "rb") as source, \
                open(os.path.join(self.claude, "usage-optimizer", "ROOT.md"), "rb") as installed:
            self.assertEqual(source.read(), installed.read())

    def test_upgrade_re_points_the_policy_import_in_place_and_keeps_the_rest(self):
        cases = {
            "policy import": (
                "# my rules\n\n%s\n%s\n\n## more\n" % (HEADING, POLICY_LINE),
                "# my rules\n\n%s\n%s\n\n## more\n" % (HEADING, ROOT_LINE),
            ),
            "claude-kit import": (
                "%s\n%s\n" % (OLD_HEADING, KIT_POLICY_LINE),
                "%s\n%s\n" % (HEADING, ROOT_LINE),
            ),
            "ROOT.md and POLICY.md both present": (
                "%s\n%s\n%s\n" % (HEADING, POLICY_LINE, ROOT_LINE),
                "%s\n%s\n" % (HEADING, ROOT_LINE),
            ),
            # Second reader, 2026-12-16: a ROOT.md line beyond the first was kept.
            "POLICY.md and two ROOT.md lines": (
                "%s\n%s\n%s\n%s\n" % (HEADING, POLICY_LINE, ROOT_LINE, ROOT_LINE),
                "%s\n%s\n" % (HEADING, ROOT_LINE),
            ),
            # GNU grep -x keeps the \r, so a CRLF file's import was not found on Linux and macOS.
            "CRLF policy import": (
                "# my rules\r\n%s\r\n%s\r\n" % (HEADING, POLICY_LINE),
                "# my rules\r\n%s\r\n%s\r\n" % (HEADING, ROOT_LINE),
            ),
        }
        for name, (before, expected) in cases.items():
            with self.subTest(name):
                self.new_home()
                self.write_claude_md(before)

                self.install()
                self.assertEqual(self.read_claude_md(), expected)
                self.assertEqual(self.read_claude_md().splitlines().count(ROOT_LINE), 1)
                self.assertNotIn(POLICY_LINE, self.read_claude_md().splitlines())
                self.assertEqual(read_bytes(self.claude_md_backups()[0]), before.encode("utf-8"))

                # A second run changes nothing and makes no second backup of CLAUDE.md.
                first = read_bytes(self.claude_md)
                self.install()
                self.assertEqual(read_bytes(self.claude_md), first)
                self.assertEqual(len(self.claude_md_backups()), 1)

    def test_dry_run_reports_the_re_point_and_changes_nothing(self):
        before = "%s\n%s\n" % (HEADING, POLICY_LINE)
        self.write_claude_md(before)
        result = self.install("--dry-run")
        self.assertEqual(self.read_claude_md(), before)
        self.assertIn("DRY-RUN: re-point the policy import", result.stdout)
        self.assertEqual(self.claude_md_backups(), [])

    def test_root_md_is_under_4000_bytes_and_names_policy_md(self):
        path = os.path.join(ROOT, "ROOT.md")
        size = os.path.getsize(path)
        self.assertLess(size, 4000, "ROOT.md is %d bytes" % size)
        with open(path, encoding="utf-8") as stream:
            self.assertIn("POLICY.md", stream.read())


if __name__ == "__main__":
    unittest.main()
