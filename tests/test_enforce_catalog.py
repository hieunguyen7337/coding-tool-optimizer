"""Static invariants behind claims in the kit's agent-facing text (text-audit step 2).

Reads only files in this checkout; no model calls, nothing from ~/.claude, ~/.local or ~/.config.
Run: python tests/test_enforce_catalog.py -v
"""
import glob
import importlib.machinery
import importlib.util
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as stream:
        return stream.read()


def arms():
    return json.loads(read("arms.json"))["arms"]


def load_tool(name):
    path = os.path.join(ROOT, "tools", name)
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_").replace(".py", ""), path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class ArmCatalogClaims(unittest.TestCase):
    def test_luna_low_and_medium_serve_mechanical_only(self):  # POLICY.md 118-119
        rows = [a for a in arms() if a["lane"] == "luna" and a["effort"] in ("low", "medium")
                and a.get("status") == "active"]
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["classes"], ["mechanical"], row["effort"])

    def test_manual_only_arms_are_never_drawable(self):  # POLICY.md 422-423 codex-cloud, 448 glm
        for lane in ("codex-cloud", "glm"):
            rows = [a for a in arms() if a["lane"] == lane]
            self.assertTrue(rows, lane)
            for row in rows:
                self.assertEqual(row["status"], "manual", lane)
                self.assertEqual(row["classes"], [], lane)
                self.assertEqual(row["weight"], 0, lane)

    def test_active_cursor_arms_are_grok_never_no_zdr_or_claude(self):  # POLICY.md 181
        active = [a for a in arms() if a["lane"] == "cursor" and a.get("status") == "active"]
        self.assertTrue(active)
        for row in active:
            model = row["model"].lower()
            self.assertNotIn("no zdr", model)
            self.assertFalse(model.startswith("claude-"), model)
            self.assertTrue(model.startswith("grok-"), model)

    def test_no_sub_agent_role_uses_astra(self):  # AGENTS.kit.md 16, PLATFORM.md 15
        data = json.loads(read("arms.json"))
        roles = data["explore"]["codex_subagents"]
        self.assertTrue(roles)
        for role in roles:
            self.assertNotEqual(role["lane"], "astra", role["name"])
            self.assertNotIn("astra", role["may_spawn"], role["name"])
        for path in glob.glob(os.path.join(ROOT, "platforms", "codex", "agents", "*.toml")):
            for line in read(os.path.relpath(path, ROOT)).splitlines():
                if line.startswith("model"):
                    self.assertNotIn("astra", line, path)

    def test_retired_arms_carry_a_dated_reason(self):  # text-audit ablation: 2 runs retired an arm without a date
        for row in arms():
            if row.get("status") == "retired":
                self.assertRegex(row.get("reason") or "", r"20\d\d-\d\d-\d\d", (row["lane"], row["effort"]))


class CodexAgentGeneratorClaims(unittest.TestCase):
    def roles(self, **change):
        data = json.loads(read("arms.json"))
        data["explore"]["codex_subagents"][0].update(change)
        return data

    def test_astra_role_is_refused(self):  # tools/make-codex-agents.py 56-60
        mod = load_tool("make-codex-agents.py")
        with self.assertRaises(mod.CatalogError):
            mod.roles_from(self.roles(lane="astra"))

    def test_may_spawn_naming_astra_is_refused(self):  # tools/make-codex-agents.py 56-60
        mod = load_tool("make-codex-agents.py")
        with self.assertRaises(mod.CatalogError) as caught:
            mod.roles_from(self.roles(may_spawn=["astra"]))
        self.assertIn("astra", str(caught.exception))

    def test_every_rendered_role_says_never_spawn_astra(self):  # tools/make-codex-agents.py 56-60
        mod = load_tool("make-codex-agents.py")
        for role in mod.roles_from(json.loads(read("arms.json"))):
            self.assertIn("Never spawn astra.", mod.instructions_for(role), role["name"])


class SourceClaims(unittest.TestCase):
    def test_no_code_redeems_a_codex_reset_credit(self):  # POLICY.md 940-941
        pattern = re.compile(r"(redeem|consume|use)[_A-Za-z/]*reset[_A-Za-z]*credit|"
                             r"reset[_A-Za-z]*credit[_A-Za-z/]*(redeem|consume)|account/[A-Za-z]*(redeem|consume)",
                             re.I)
        files = [p for p in glob.glob(os.path.join(ROOT, "bin", "*")) + glob.glob(os.path.join(ROOT, "tools", "*"))
                 if os.path.isfile(p)]
        for path in files:
            try:
                text = read(os.path.relpath(path, ROOT))
            except UnicodeDecodeError:
                continue
            self.assertIsNone(pattern.search(text), path)

    def test_plugin_hook_names_a_kit_setup_skill_that_exists(self):  # core-check.sh 36, 72
        hook = read("plugins", "claude-code", "hooks", "core-check.sh")
        self.assertIn("kit-setup skill", hook)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "plugins", "claude-code", "skills", "kit-setup", "SKILL.md")))
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "plugins", "src", "kit-setup", "SKILL.md")))

    def test_main_prompt_template_keeps_cost_and_time_report_lines(self):  # bin/lane 650-651
        text = read("bin", "lane")
        self.assertIn('REPORTS: end every report with "Cost: ', text)
        self.assertIn('"Time: ', text)

    def test_cloud_run_prompt_requires_done_first_line_and_no_pull_request(self):  # bin/lane 1917-1927
        text = read("bin", "lane")
        self.assertIn("lane: done ", text)
        self.assertIn("Do not open a pull request.", text)
        self.assertIn("Do not push to any other branch.", text)


if __name__ == "__main__":
    unittest.main()
