"""findings/aa-cli-rate: the checker, the generator and the page contract."""

import copy
import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "findings" / "aa-cli-rate" / "index.html"
PUBLIC = ROOT / "findings" / "public.json"
FINDINGS = ROOT / "findings" / "findings.json"
CHECKER = ROOT / "tools" / "check-aa-cli-rate.py"
GENERATOR = ROOT / "tools" / "make-aa-cli-rate.py"
DATA_RE = re.compile(r'(<script type="application/json" id="data">)(.*?)(</script>)', re.S)
HALF_UNIT = 0.0005 + 1e-9  # factors are stored to 3 decimals
ALLOWED_SCRIPT_HOSTS = ("https://cdnjs.cloudflare.com/", "https://cdn.jsdelivr.net/npm/", "https://unpkg.com/",
                        "https://cdn.tailwindcss.com/", "https://code.jquery.com/")
PAGE_IDS = ("chart-cai21", "chart-ii", "ii-effort", "sc-index", "sc-basis", "sc-plan", "chart-scatter", "sc-note",
            "cb-index", "cb-effort", "cb-plan", "chart-cost", "cb-note", "cb-table", "subsidy-table", "source-list",
            "meta-line", "summary", "ii-note")


def read(path):
    return pathlib.Path(path).read_text(encoding="utf-8")


def load_json(path):
    return json.loads(read(path))


def write_json(path, obj):
    pathlib.Path(path).write_text(json.dumps(obj), encoding="utf-8")


def load_generator():
    spec = importlib.util.spec_from_file_location("make_aa_cli_rate", str(GENERATOR))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_checker(*args):
    return subprocess.run([sys.executable, str(CHECKER)] + list(args), capture_output=True, text=True,
                          encoding="utf-8", cwd=str(ROOT))


def page_data(text):
    return json.loads(DATA_RE.search(text).group(2))


def with_data(text, data):
    blob = "\n" + json.dumps(data, sort_keys=True, indent=1).replace("</", "<\\/") + "\n"
    return DATA_RE.sub(lambda m: m.group(1) + blob + m.group(3), text, count=1)


def plan_per_task(data, index, model, effort, plan_id):
    row = next(r for r in data["series"][index] if r["model"] == model and r["effort"] == effort)
    return row["plan_usd"][plan_id]


def plan_entry(findings, plan_id):
    return next(p for p in findings["subsidy_inputs"]["plans"] if p["id"] == plan_id)


class CheckerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_shipped_page_passes(self):
        result = run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("check-aa-cli-rate: OK", result.stdout)

    def tampered_page(self, mutate):
        text = read(PAGE)
        data = page_data(text)
        mutate(data)
        path = self.base / "index.html"
        path.write_text(with_data(text, data), encoding="utf-8")
        return path

    def test_tampered_plan_figure_fails(self):
        def mutate(data):
            row = next(r for r in data["series"]["cai21"] if r["model"] == "opus@5.5" and r["effort"] == "max")
            row["plan_usd"]["claude_max"]["point"] = round(row["plan_usd"]["claude_max"]["point"] * 1.01, 6)
        result = run_checker("--page", str(self.tampered_page(mutate)))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("cai21 opus@5.5 max claude_max", result.stdout)

    def test_tampered_factor_fails(self):
        def mutate(data):
            data["subsidy"]["factors"]["claude_max"]["factor"]["point"] = 14.6
        result = run_checker("--page", str(self.tampered_page(mutate)))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("page subsidy claude_max", result.stdout)

    def test_tampered_model_status_fails(self):
        def mutate(data):
            data["subsidy"]["model_factors"]["haiku@5.5"]["claude_max"]["factor"]["status"] = "measured"
        result = run_checker("--page", str(self.tampered_page(mutate)))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("haiku@5.5 claude_max status", result.stdout)

    def test_rounding_noise_passes(self):
        def mutate(data):
            value = data["series"]["ii"][0]["plan_usd"]
            key = sorted(value)[0]
            value[key]["point"] = value[key]["point"] + 0.0000004
        result = run_checker("--page", str(self.tampered_page(mutate)))
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_missing_row_fails(self):
        def mutate(data):
            data["series"]["ii"] = [r for r in data["series"]["ii"] if r["model"] != "gemini-neon@4"]
        result = run_checker("--page", str(self.tampered_page(mutate)))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("ii rows", result.stdout)

    def test_changed_source_value_fails(self):
        public = load_json(PUBLIC)
        hits = [row for row in public if row["metric"] == "aa_cai21_cost_per_task_usd" and row["lane"] == "sol"
                and row["effort"] == "max" and row["date"] == "2026-12-12"]
        self.assertTrue(hits)
        for row in hits:  # every row for the figure, so the latest-row tie-break cannot hide the change
            row["value"] = 1.6
        path = self.base / "public.json"
        path.write_text(json.dumps(public), encoding="utf-8")
        result = run_checker("--public", str(path))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("cai21 gpt-sol@6.2 max api_usd", result.stdout)

    def test_findings_subsidy_mismatch_fails(self):
        findings = load_json(FINDINGS)
        findings["subsidy"]["factors"]["claude_max"]["factor"]["interval"][1] = 70.0
        path = self.base / "findings.json"
        write_json(path, findings)
        result = run_checker("--findings", str(path))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("claude_max", result.stdout)

    def test_checker_figures_follow_findings_inputs(self):
        # A changed input, with the page and findings.json both regenerated from it, passes.
        gen = load_generator()
        findings = load_json(FINDINGS)
        plan_entry(findings, "google_pro")["weekly_api_usd"]["point"] = 100
        data, block = gen.build(load_json(PUBLIC), findings)
        findings["subsidy"] = block
        findings_path = self.base / "findings.json"
        write_json(findings_path, findings)
        page = self.base / "index.html"
        page.write_text(with_data(read(PAGE), data), encoding="utf-8")
        result = run_checker("--page", str(page), "--findings", str(findings_path))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(block["factors"]["google_pro"]["factor"]["point"], round(100 * 4.345 / 19.99, 3))

    def test_page_disagreeing_with_findings_fails(self):
        findings = load_json(FINDINGS)
        plan_entry(findings, "google_pro")["weekly_api_usd"]["point"] = 100
        path = self.base / "findings.json"
        write_json(path, findings)
        result = run_checker("--findings", str(path))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("page subsidy google_pro", result.stdout)


class GeneratorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gen = load_generator()

    def build(self, findings=None):
        return self.gen.build(load_json(PUBLIC), load_json(FINDINGS) if findings is None else findings)

    def test_page_is_current(self):
        data, _ = self.build()
        self.assertEqual(page_data(read(PAGE)), json.loads(json.dumps(data)))

    def test_findings_subsidy_is_current(self):
        _, block = self.build()
        self.assertEqual(load_json(FINDINGS).get("subsidy"), json.loads(json.dumps(block)))

    def test_deterministic(self):
        first, _ = self.build()
        second, _ = self.build()
        self.assertEqual(self.gen.page_json(first), self.gen.page_json(second))

    def test_headline_factors(self):
        _, block = self.build()
        factors = block["factors"]
        expected = {  # plan: weekly point x 4.345 / monthly price
            "claude_pro": 170 * 4.345 / 20, "claude_max": 1440 * 4.345 / 100, "claude_ultra": 1590 * 4.345 / 200,
            "chatgpt_plus": 58 * 4.345 / 20, "chatgpt_pro100": 672 * 4.345 / 100, "chatgpt_pro200": 1095 * 4.345 / 200,
            "google_pro": 120 * 4.345 / 19.99, "google_pro_discount": 120 * 4.345 / 5.2,
            "google_ultra20": 2190 * 4.345 / 199.99,
        }
        self.assertEqual(set(factors), set(expected))
        for plan_id, want in expected.items():
            self.assertAlmostEqual(factors[plan_id]["factor"]["point"], want, delta=HALF_UNIT, msg=plan_id)

    def test_claude_max_interval_and_conflict_recorded(self):
        _, block = self.build()
        mx = block["factors"]["claude_max"]
        self.assertEqual(mx["weekly_api_usd"]["point"], 1440)
        self.assertEqual(mx["weekly_api_usd"]["interval"], [785, 1510])
        self.assertAlmostEqual(mx["factor"]["interval"][0], 785 * 4.345 / 100, delta=HALF_UNIT)
        self.assertAlmostEqual(mx["factor"]["interval"][1], 1510 * 4.345 / 100, delta=HALF_UNIT)
        self.assertIn("Wokey", mx["source"])
        self.assertIn("785", mx["source"])

    def test_null_interval_stays_null(self):  # ChatGPT Pro 200 and Google AI Ultra 20x have no interval
        data, block = self.build()
        for plan_id in ("chatgpt_pro200", "google_ultra20"):
            self.assertEqual(block["factors"][plan_id]["factor"]["interval"], [None, None], plan_id)
        task = plan_per_task(data, "ii", "gpt-sol@6.2", "max", "chatgpt_pro200")
        self.assertIsNone(task["low"])
        self.assertIsNone(task["high"])
        self.assertIsNotNone(task["point"])

    def test_fable_is_capped_at_half_the_week(self):
        _, block = self.build()
        fable = block["model_factors"]["fable@5.2"]["claude_max"]
        self.assertTrue(fable["capped"])
        self.assertAlmostEqual(fable["weekly_api_usd"]["point"], 240.0, delta=0.01)
        self.assertAlmostEqual(fable["factor"]["point"], 240 * 4.345 / 100, delta=HALF_UNIT)
        sonnet = block["model_factors"]["sonnet@5.5"]["claude_max"]
        self.assertFalse(sonnet["capped"])
        self.assertAlmostEqual(sonnet["weekly_api_usd"]["point"], 1440 * 0.67 / 1.0, delta=0.01)

    def test_haiku_is_pending_with_a_low_bound_only(self):  # the same rule as before: no upper bound
        data, block = self.build()
        haiku = block["model_factors"]["haiku@5.5"]["claude_max"]
        self.assertEqual(haiku["factor"]["status"], "pending")
        self.assertIsNotNone(haiku["factor"]["interval"][0])
        self.assertIsNone(haiku["factor"]["interval"][1])
        task = plan_per_task(data, "cai21", "haiku@5.5", "max", "claude_max")
        self.assertIsNone(task["low"])
        self.assertIsNotNone(task["high"])
        self.assertIsNotNone(task["point"])

    def test_gemini_carbon_weighs_three(self):
        _, block = self.build()
        carbon = block["model_factors"]["gemini-carbon@4"]["google_pro"]
        self.assertAlmostEqual(carbon["weekly_api_usd"]["point"], 120 * 1.0 / 3.0, delta=0.01)

    def test_grok_has_no_plan_columns(self):
        data, _ = self.build()
        for index in ("cai21", "ii"):
            for row in data["series"][index]:
                if row["model"] == "grok@4.7":
                    self.assertIsNone(row["plan_usd"])

    def test_one_model_per_family(self):
        data, _ = self.build()
        families = [key.split("@")[0] for key in data["models"]]
        self.assertEqual(len(families), len(set(families)))
        self.assertIn("gpt-astra@6.3", data["models"])
        self.assertNotIn("gpt-astra@6", data["models"])

    def test_no_legacy_plan_logic_remains(self):
        _, block = self.build()
        self.assertNotIn('"doubling"', json.dumps(block))  # no doubling key; ChatGPT source text may say "doubling"
        self.assertNotIn("arms.json", read(GENERATOR))
        self.assertNotIn("PRO_LITE", read(GENERATOR))

    def test_factor_scales_with_weekly_and_price(self):  # plan dollars per task move inversely with the factor
        base_data, base_block = self.build()
        findings = load_json(FINDINGS)
        entry = plan_entry(findings, "claude_max")
        entry["weekly_api_usd"]["point"] *= 2
        entry["weekly_api_usd"]["interval"] = [v * 2 for v in entry["weekly_api_usd"]["interval"]]
        more_data, more_block = self.build(findings)
        self.assertAlmostEqual(more_block["factors"]["claude_max"]["factor"]["point"] /
                               base_block["factors"]["claude_max"]["factor"]["point"], 2.0, delta=1e-3)
        base = plan_per_task(base_data, "cai21", "opus@5.5", "max", "claude_max")["point"]
        more = plan_per_task(more_data, "cai21", "opus@5.5", "max", "claude_max")["point"]
        self.assertAlmostEqual(more / base, 0.5, delta=1e-3)

    def test_null_weekly_interval_gives_null_task_span(self):  # null semantics: no interval, no crash
        findings = load_json(FINDINGS)
        plan_entry(findings, "claude_ultra")["weekly_api_usd"]["interval"] = [None, None]
        data, block = self.build(findings)
        self.assertEqual(block["factors"]["claude_ultra"]["factor"]["interval"], [None, None])
        task = plan_per_task(data, "cai21", "opus@5.5", "max", "claude_ultra")
        self.assertEqual((task["low"], task["high"]), (None, None))
        self.assertIsNotNone(task["point"])
        json.dumps(data)

    def test_findings_write_keeps_style(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "findings.json"
            shutil.copy2(str(FINDINGS), str(path))
            original = read(path)
            saved = self.gen.FINDINGS
            try:
                self.gen.FINDINGS = str(path)
                _, block = self.build()
                self.gen.write_findings(block)
                once = read(path)
                self.gen.write_findings(block)
                twice = read(path)
            finally:
                self.gen.FINDINGS = saved
            self.assertEqual(once, twice)
            self.assertEqual(once, original)  # the shipped file already holds the current block
            self.assertIn('\n   "subsidy" : {\n', once)


class ContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = read(PAGE)
        cls.style = re.search(r"<style>(.*?)</style>", cls.text, re.S).group(1)
        cls.markup = DATA_RE.sub("", cls.text)

    def test_title_meta_style_come_first(self):
        head = self.text.lstrip()
        match = re.match(r"<title>([^<]*)</title>\s*<meta name=\"claude:viewport-fit-sides\" content=\"cover\">\s*<style>", head)
        self.assertIsNotNone(match, head[:200])
        title = match.group(1)
        self.assertTrue(2 <= len(title.split()) <= 4, title)
        self.assertNotRegex(title, r"[:–—]| - ")
        self.assertNotIn("artificial", title.lower())

    def test_no_document_skeleton_tags(self):
        self.assertNotRegex(self.text, re.compile(r"<\s*(!doctype|html|head|body)\b", re.I))

    def test_scripts_from_allowed_hosts_pinned(self):
        for src in re.findall(r"<script[^>]*\ssrc=\"([^\"]+)\"", self.markup):
            self.assertTrue(src.startswith(ALLOWED_SCRIPT_HOSTS), src)
            self.assertRegex(src, r"[@/]v?\d+\.\d+\.\d+(/|$)", src)
        for href in re.findall(r"<link[^>]*rel=\"stylesheet\"[^>]*href=\"([^\"]+)\"", self.markup):
            self.assertTrue(href.startswith("https://fonts.googleapis.com/"), href)
        for tag, url in re.findall(r"<(img|iframe|video|audio|source|object|embed)[^>]*\s(?:src|data)=\"([^\"]+)\"", self.markup):
            self.fail("external or embedded resource: <{} {}>".format(tag, url))
        self.assertNotRegex(self.markup, r"\bfetch\(|XMLHttpRequest|window\.print|\sdownload[\s=>]")

    def test_fonts_have_fallbacks(self):
        for decl in re.findall(r"--font-[\w-]+:\s*([^;]+);", self.style):
            self.assertRegex(decl, r"(sans-serif|serif|monospace)\s*$", decl)

    def test_tokens_defined_for_light_and_both_dark_blocks(self):
        light = re.search(r"(?<![\w\]\)])\:root\s*\{(.*?)\}", self.style, re.S)
        media = re.search(r"@media \(prefers-color-scheme: dark\)\s*\{\s*:root:not\(\[data-theme=\"light\"\]\)\s*\{(.*?)\}\s*\}",
                          self.style, re.S)
        explicit = re.search(r":root\[data-theme=\"dark\"\]\s*\{(.*?)\}", self.style, re.S)
        self.assertTrue(light and media and explicit)

        def tokens(block):
            return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", block))

        light_t, media_t, explicit_t = tokens(light.group(1)), tokens(media.group(1)), tokens(explicit.group(1))
        colors = {k for k, v in light_t.items() if re.match(r"(#|rgba?\(|hsla?\()", v.strip())}
        self.assertGreater(len(colors), 10)
        self.assertEqual(set(media_t), colors)
        self.assertEqual(media_t, explicit_t)
        for block in (media.group(1), explicit.group(1)):
            self.assertRegex(block, r"color-scheme:\s*dark")
        used = set(re.findall(r"var\((--[\w-]+)", self.markup))
        self.assertFalse(used - set(light_t), used - set(light_t))
        self.assertRegex(self.style, r"\bbody\s*\{[^}]*background:\s*var\(--")
        # Outside the token blocks, no literal colors in the CSS or the script.
        rest = self.style.replace(light.group(0), "").replace(media.group(0), "").replace(explicit.group(0), "")
        rest += self.markup.split("<script>", 1)[1]
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b|rgba?\([^)]*\)|hsla?\([^)]*\)", rest), [])

    def test_side_gutter_and_padding_block(self):
        rule = re.search(r"\.page\s*\{(.*?)\}", self.style, re.S).group(1)
        self.assertIn("padding-left: max(16px, env(safe-area-inset-left, 0px))", rule)
        self.assertIn("padding-right: max(16px, env(safe-area-inset-right, 0px))", rule)
        self.assertIn("padding-block:", rule)
        self.assertNotRegex(rule, r"(^|[\s;])padding:")
        self.assertIn("overflow-x: auto", self.style)

    def test_every_control_has_an_id_and_focus_state(self):
        controls = re.findall(r"<(input|select|button|textarea|summary)\b([^>]*)>", self.markup)
        self.assertGreater(len(controls), 10)
        ids = []
        for tag, attrs in controls:
            found = re.search(r"\sid=\"([^\"]+)\"", " " + attrs)
            self.assertIsNotNone(found, "<{}{}> has no id".format(tag, attrs))
            ids.append(found.group(1))
        self.assertEqual(len(ids), len(set(ids)))
        for selector in ("input:focus-visible + label", "summary:focus-visible", ":focus-visible"):
            self.assertIn(selector, self.style)
        script = self.markup.split("<script>", 1)[1]
        self.assertNotRegex(script, r"createElement\(\"(input|select|button|textarea)\"")

    def test_numbers_in_columns_use_tabular_figures(self):
        self.assertRegex(self.style, r"td\.num[^{]*\{[^}]*tabular-nums")

    def test_local_storage_is_guarded(self):
        script = self.markup.split("<script>", 1)[1]
        for match in re.finditer(r"localStorage", script):
            before = script[max(0, match.start() - 200):match.start()]
            self.assertIn("try", before)

    def test_one_data_block_and_cited_sources(self):
        self.assertEqual(len(DATA_RE.findall(self.text)), 1)
        data = page_data(self.text)
        self.assertTrue(data["sources"])
        self.assertTrue(all(s["url"].startswith("https://artificialanalysis.ai/") for s in data["sources"]))
        self.assertTrue(all(s["date"] == "2026-12-12" for s in data["sources"]))

    def test_script_ids_exist_in_markup(self):
        for element_id in PAGE_IDS:
            self.assertIn('id="{}"'.format(element_id), self.markup, element_id)

    def test_bounds_and_pending_are_shown(self):  # bounds, the "or more" open end, pending Haiku, n/a
        script = self.markup.split("<script>", 1)[1]
        self.assertIn('" or more"', script)
        self.assertIn('"up to "', script)
        self.assertIn('"pending to "', script)
        self.assertIn('" bound"', script)
        self.assertIn('"n/a"', script)
        self.assertIn("Haiku", self.markup)

    def test_no_doubling_or_pro_lite_left_on_the_page(self):
        self.assertNotIn("doubling", self.markup.lower())
        self.assertNotIn("pro lite", self.markup.lower())
        self.assertNotIn("max 20x", self.markup.lower())


if __name__ == "__main__":
    unittest.main()
