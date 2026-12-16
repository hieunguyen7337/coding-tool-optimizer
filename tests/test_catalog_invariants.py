#!/usr/bin/env python3
"""Catalog and safety rules of the kit policy, as tests (plain unittest, stdlib only, no network, no CLIs)."""
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATUSES = {"active", "manual", "retired", "disabled"}


def load_catalog():
    with open(os.path.join(ROOT, "arms.json"), encoding="utf-8") as handle:
        return json.load(handle)


def source_files():
    """(relative path, lines) of every text file under bin/ and tools/ (no caches, no binaries)."""
    found = []
    for folder in ("bin", "tools"):
        for base, dirs, names in os.walk(os.path.join(ROOT, folder)):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in sorted(names):
                path = os.path.join(base, name)
                try:
                    with open(path, encoding="utf-8") as handle:
                        text = handle.read()
                except (UnicodeDecodeError, OSError):
                    continue
                found.append((os.path.relpath(path, ROOT).replace(os.sep, "/"), text.splitlines()))
    return found


def label(arm):
    return "{}/{}/{}".format(arm.get("lane"), arm.get("model"), arm.get("effort"))


class CatalogInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = load_catalog()
        cls.arms = cls.catalog["arms"]

    def test_1_status_values_and_reasons(self):
        for arm in self.arms:
            self.assertIn(arm.get("status"), STATUSES, label(arm))
            if arm["status"] in ("retired", "disabled"):
                reason = arm.get("reason") or arm.get("classes_reason")
                self.assertTrue(isinstance(reason, str) and reason.strip(), label(arm) + " has no reason")

    def test_2_luna_low_and_medium_are_mechanical_only(self):
        seen = [arm for arm in self.arms if arm["lane"] == "luna" and arm.get("effort") in ("low", "medium")]
        self.assertTrue(seen, "no luna low/medium arm found")
        for arm in seen:
            self.assertEqual(arm.get("classes"), ["mechanical"], label(arm))

    def test_3_glm_and_codex_cloud_are_never_active(self):
        seen = [arm for arm in self.arms if arm["lane"] in ("glm", "codex-cloud")]
        self.assertTrue(seen, "no glm or codex-cloud arm found")
        for arm in seen:
            self.assertNotEqual(arm["status"], "active", label(arm))

    def test_4_cursor_lane_has_no_claude_or_no_zdr_model(self):
        seen = [arm for arm in self.arms if arm["lane"] == "cursor"]
        self.assertTrue(seen, "no cursor arm found")
        for arm in seen:
            model = str(arm.get("model", ""))
            self.assertFalse(model.startswith("claude-"), label(arm))
            self.assertNotIn("NO ZDR", model, label(arm))

    def test_5_no_ultra_effort_or_model_anywhere(self):
        # A plan's marketing name ("Ultra" under providers/*/plan_prices) is not an effort or model, so only
        # keys and effort/model values are checked, at any depth.
        def walk(node, path):
            if isinstance(node, dict):
                for key, value in node.items():
                    self.assertNotEqual(str(key).lower(), "ultra", path + "/" + str(key))
                    if key in ("lane", "effort", "model", "efforts", "models"):
                        values = value if isinstance(value, list) else [value]
                        for item in values:
                            self.assertNotEqual(str(item).lower(), "ultra", path + "/" + str(key))
                    walk(value, path + "/" + str(key))
            elif isinstance(node, list):
                for index, item in enumerate(node):
                    walk(item, "{}[{}]".format(path, index))
        walk(self.catalog, "arms.json")


class SourceInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = source_files()
        assert cls.files, "no files under bin/ or tools/"

    def test_6_codex_reset_credits_are_only_read(self):
        # The kit reads reset credits from the Codex app-server (bin/usage-status: JSON-RPC method
        # "account/rateLimits/read", params excludeResetCreditDetails). Reading is the only allowed call, so
        # (a) every JSON-RPC "method" literal for the account/ namespace must be exactly that read, and
        # (b) no quoted string that names an RPC method or a CLI flag may redeem, consume or spend a credit.
        # Prose and comments (e.g. "never request ... reset-credit consumption") are not quoted tokens, so
        # they do not trip this.
        method = re.compile(r"""["']method["']\s*:\s*["']([^"']+)["']""")
        rpc_name = re.compile(r"""["'][A-Za-z]+(?:/[A-Za-z]+)+["']""")
        spend = re.compile(r"(redeem|consume|spend|use)[-_/]?(reset)?[-_/]?credit|resetcredit.*(redeem|consume|use)|"
                           r"(redeem|consume)", re.I)
        flag = re.compile(r"""["']--[a-z-]*(redeem|consume|spend)[a-z-]*["']""", re.I)
        reads = 0
        for path, lines in self.files:
            for number, line in enumerate(lines, 1):
                where = "{}:{}".format(path, number)
                for found in method.findall(line):
                    if found.startswith("account/") or "credit" in found.lower():
                        self.assertEqual(found, "account/rateLimits/read", where)
                        reads += 1
                for token in rpc_name.findall(line):
                    if "/" in token and not re.search(r"\.\w+['\"]$", token):
                        if token.lower().startswith(("\"account/", "'account/")) or "credit" in token.lower():
                            self.assertIsNone(spend.search(token), where + " " + token)
                self.assertIsNone(flag.search(line), where)
                if re.search(r"""["'](redeem|consume)[A-Za-z]*(Reset)?Credit[A-Za-z]*["']""", line, re.I):
                    self.fail(where + ": " + line.strip())
        self.assertGreaterEqual(reads, 1, "the account/rateLimits/read call was not found")

    def test_7_cloud_launches_pass_permission_mode_auto(self):
        # A new cloud session is argv containing the quoted token "--cloud". Skip argparse declarations,
        # comparisons/dict entries, and follow-ups (`-p TEXT --cloud SESSION_ID`, the same line carries "-p").
        # Each remaining launch must pass "--permission-mode" with a default of "auto" within the next lines.
        token = re.compile(r"""["']--cloud["']""")
        launches = 0
        for path, lines in self.files:
            for index, line in enumerate(lines):
                if not token.search(line):
                    continue
                if re.search(r"add_argument|==|startswith|PLACE_FLAGS|\"cloud\":", line):
                    continue
                if re.search(r"""["']-p["']""", line):
                    continue
                launches += 1
                window = "\n".join(lines[index:index + 8])
                where = "{}:{}".format(path, index + 1)
                self.assertRegex(window, r"""["']--permission-mode["']""", where)
                self.assertRegex(window, r"""["']--permission-mode["']\s*,\s*[^\n]*["']auto["']""", where)
        self.assertGreaterEqual(launches, 1, "no claude --cloud launch found")


if __name__ == "__main__":
    unittest.main()
