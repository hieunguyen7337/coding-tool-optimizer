#!/usr/bin/env python3
"""Check the inline data of findings/aa-cli-rate/index.html against its sources.

Usage: tools/check-aa-cli-rate.py [--page PATH] [--public PATH] [--findings PATH]

Recomputes, without importing tools/make-aa-cli-rate.py, the model selection (the newest version of
each model family, the latest row per model, effort and metric), every plan factor, every model's
factor on each plan and every plan-rate cost per task, from findings/public.json and the
"subsidy_inputs" of findings/findings.json. It compares them with the page's
<script type="application/json" id="data"> block and with the "subsidy" key of findings.json.
Prints a summary; exits 1 on any mismatch beyond rounding.
"""

import argparse
import json
import math
import os
import re
import sys

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TOL_USD = 0.005 + 1e-9        # weekly and monthly dollars, stored to 2 decimals
TOL_FACTOR = 0.0005 + 1e-9    # factors, stored to 3 decimals
TOL_TASK = 0.0000005 + 1e-12  # plan $ per task, stored to 6 decimals

LANES = {"opus": "anthropic", "sonnet": "anthropic", "haiku": "anthropic", "fable": "anthropic",
         "sol": "openai", "terra": "openai", "luna": "openai", "astra": "openai",
         "gemini": "google", "grok": "xai"}
INDEX_METRICS = {
    "cai21": {"score": "aa_cai21_index", "cost": "aa_cai21_cost_per_task_usd", "tb": "aa_cai21_tb_pct",
              "source": r"Coding Agent Index v(\d+(?:\.\d+)*)"},
    "ii": {"score": "aa_ii_score", "cost": "aa_ii_cost_per_task_usd", "tb": None,
           "source": r"Intelligence Index v(\d+(?:\.\d+)*)"},
}
WEEKS_KEY = "weeks_per_month"


def read_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def page_data(path):
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    found = re.findall(r'<script type="application/json" id="data">(.*?)</script>', text, re.S)
    if len(found) != 1:
        raise SystemExit("check-aa-cli-rate: expected one data block in {}, found {}".format(path, len(found)))
    return json.loads(found[0])


def canon(model):
    """family@version of a model name: the harness in parentheses, the version numbers and a leading
    'claude' are not part of the family."""
    bare = re.sub(r"\(.*?\)", "", model).lower()
    numbers = [int(n) for n in re.findall(r"\d+", bare)]
    words = re.findall(r"[a-z]+", bare)
    if words and words[0] == "claude":
        words = words[1:]
    return "-".join(words), tuple(numbers), "-".join(words) + "@" + ".".join(str(n) for n in numbers)


class Report:
    def __init__(self):
        self.checked = 0
        self.problems = []

    def num(self, where, got, want, tol):
        self.checked += 1
        if want is None or got is None:
            if want is not got:
                self.problems.append("{}: page has {!r}, expected {!r}".format(where, got, want))
            return
        if not isinstance(got, (int, float)) or isinstance(got, bool) or not math.isfinite(got) \
                or abs(got - want) > tol:
            self.problems.append("{}: page has {!r}, expected {:.6g}".format(where, got, want))

    def same(self, where, got, want):
        self.checked += 1
        if got != want:
            self.problems.append("{}: page has {!r}, expected {!r}".format(where, got, want))


def select_rows(public):
    """(model key, effort, metric) -> row, for the newest version of each family only."""
    metrics = {m for spec in INDEX_METRICS.values() for m in (spec["score"], spec["cost"], spec["tb"]) if m}
    found = []
    for order, row in enumerate(public):
        if row.get("metric") in metrics and row.get("lane") in LANES:
            family, version, key = canon(row["model"])
            found.append((family, version, key, row, order))
    top = {}
    for family, version, _, _, _ in found:
        top[family] = max(top.get(family, version), version)
    latest = {}
    for family, version, key, row, order in found:
        if version != top[family]:
            continue
        slot = (key, row["effort"], row["metric"])
        stamp = (row.get("date", ""), order)
        if slot not in latest or stamp >= latest[slot][0]:
            latest[slot] = (stamp, row)
    return {slot: pair[1] for slot, pair in latest.items()}


def expected_subsidy(findings):
    inp = findings["subsidy_inputs"]
    weeks = inp[WEEKS_KEY]
    cap = inp["fable_weekly_cap"]
    weights = inp["model_weights"]
    plans = {}
    for plan in inp["plans"]:
        est = plan["weekly_api_usd"]
        p_point, p_lo, p_hi = est["point"], est["interval"][0], est["interval"][1]
        price = plan["price_usd_month"]
        plans[plan["id"]] = {
            "plan": plan, "price": price,
            "weekly": (p_point, p_lo, p_hi),
            "monthly": tuple(None if v is None else v * weeks for v in (p_point, p_lo, p_hi)),
            "factor": tuple(None if v is None else v * weeks / price for v in (p_point, p_lo, p_hi)),
        }
    models = {}
    for plan_id, info in plans.items():
        plan = info["plan"]
        ref_weight = float(weights[plan["reference_model"]]["point"])
        for key in plan["models"]:
            spec = weights[key]
            w = float(spec["point"])
            if spec.get("interval") is not None:
                w_lo, w_hi = float(spec["interval"][0]), float(spec["interval"][1])
            else:
                w_lo, w_hi = w, w
            p_point, p_lo, p_hi = info["weekly"]
            point = p_point * ref_weight / w
            low = None if p_lo is None else p_lo * ref_weight / w_hi
            high = None if p_hi is None or w_lo == 0 else p_hi * ref_weight / w_lo
            if spec.get("cap"):
                limit = cap["max_usd"] * p_point / cap["max_plan_weekly_usd"]
                point = min(point, limit)
                low = None if low is None else min(low, limit)
                high = limit if high is None else min(high, limit)
            status = spec.get("status", "measured")
            models.setdefault(key, {})[plan_id] = {
                "weekly": (point, low, high), "status": status,
                "factor": tuple(None if v is None else v * weeks / info["price"] for v in (point, low, high)),
            }
    return plans, models


def expected_task(api, factor, status):
    point, low, high = factor
    if low is None:
        return {"point": api / point, "low": None, "high": None}
    if high is None:
        low_task = None if status == "pending" else 0.0
    else:
        low_task = api / high
    return {"point": api / point, "low": low_task, "high": api / low}


def check_subsidy(report, label, block, plans, models, weeks):
    block = block if isinstance(block, dict) else {}
    report.same(label + " weeks_per_month", block.get(WEEKS_KEY), weeks)
    factors = block.get("factors") if isinstance(block.get("factors"), dict) else {}
    report.same(label + " plan ids", sorted(factors), sorted(plans))
    for plan_id in sorted(plans):
        got, info = factors.get(plan_id) or {}, plans[plan_id]
        where = "{} {}".format(label, plan_id)
        report.num(where + " price", got.get("price_usd_month"), info["price"], 1e-9)
        for name, want in (("weekly_api_usd", info["weekly"]), ("monthly_api_usd", info["monthly"])):
            money = got.get(name) or {}
            report.num("{} {} point".format(where, name), money.get("point"), want[0], TOL_USD)
            span = money.get("interval") or [None, None]
            report.num("{} {} low".format(where, name), span[0], want[1], TOL_USD)
            report.num("{} {} high".format(where, name), span[1], want[2], TOL_USD)
        point, low, high = info["factor"]
        report.num(where + " factor point", (got.get("factor") or {}).get("point"), point, TOL_FACTOR)
        span = (got.get("factor") or {}).get("interval") or [None, None]
        report.num(where + " factor low", span[0], low, TOL_FACTOR)
        report.num(where + " factor high", span[1], high, TOL_FACTOR)
    model_block = block.get("model_factors") if isinstance(block.get("model_factors"), dict) else {}
    report.same(label + " model keys", sorted(model_block), sorted(models))
    for key in sorted(models):
        per_plan = model_block.get(key) if isinstance(model_block.get(key), dict) else {}
        report.same(label + " " + key + " plans", sorted(per_plan), sorted(models[key]))
        for plan_id in sorted(models[key]):
            want = models[key][plan_id]
            got = per_plan.get(plan_id) or {}
            where = "{} {} {}".format(label, key, plan_id)
            fac = got.get("factor") or {}
            report.num(where + " factor point", fac.get("point"), want["factor"][0], TOL_FACTOR)
            span = fac.get("interval") or [None, None]
            report.num(where + " factor low", span[0], want["factor"][1], TOL_FACTOR)
            report.num(where + " factor high", span[1], want["factor"][2], TOL_FACTOR)
            report.same(where + " status", fac.get("status"), want["status"])


def check_series(report, data, public, plans, models):
    chosen = select_rows(public)
    series = data.get("series", {})
    page_models = data.get("models", {})
    report.same("page model keys", sorted(page_models), sorted({k for k, _, _ in chosen}))
    for index, metrics in sorted(INDEX_METRICS.items()):
        want_pairs = sorted({(k, e) for (k, e, m) in chosen if m == metrics["score"]})
        got_items = series.get(index, [])
        got_pairs = sorted((item.get("model"), item.get("effort")) for item in got_items)
        report.same(index + " rows", got_pairs, want_pairs)
        for item in got_items:
            key, effort = item.get("model"), item.get("effort")
            where = "{} {} {}".format(index, key, effort)
            score = chosen.get((key, effort, metrics["score"]))
            if score is None:
                continue
            report.num(where + " score", item.get("score"), float(score["value"]), 1e-9)
            report.same(where + " url", item.get("url"), score["url"])
            report.same(where + " date", item.get("date"), score["date"])
            if metrics["tb"]:
                tb = chosen.get((key, effort, metrics["tb"]))
                report.num(where + " tb_pct", item.get("tb_pct"), None if tb is None else float(tb["value"]), 1e-9)
                found = re.search(r"Coding Agent Index v\d+(?:\.\d+)*, (.+?) harness agent page", score["source"])
                report.same(where + " harness", item.get("harness"), found.group(1) if found else None)
            cost = chosen.get((key, effort, metrics["cost"]))
            api = None if cost is None else float(cost["value"])
            report.num(where + " api_usd", item.get("api_usd"), api, 1e-9)
            plan_usd = item.get("plan_usd")
            maker = LANES[score["lane"]]
            want_plans = sorted(p for p, info in plans.items()
                                if key in info["plan"]["models"] and info["plan"]["maker"] == maker)
            if api is None or not want_plans:
                report.same(where + " plan_usd", plan_usd, None)
                continue
            plan_usd = plan_usd if isinstance(plan_usd, dict) else {}
            report.same(where + " plan keys", sorted(plan_usd), want_plans)
            for plan_id in want_plans:
                want = expected_task(api, models[key][plan_id]["factor"], models[key][plan_id]["status"])
                got = plan_usd.get(plan_id) or {}
                tag = "{} {}".format(where, plan_id)
                for part in ("point", "low", "high"):
                    report.num(tag + " " + part, got.get(part), want[part], TOL_TASK)
                fac = got.get("factor") or {}
                report.num(tag + " factor point", fac.get("point"), models[key][plan_id]["factor"][0], TOL_FACTOR)
                report.same(tag + " status", fac.get("status"), models[key][plan_id]["status"])
    return chosen


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--page", default=os.path.join(KIT, "findings", "aa-cli-rate", "index.html"))
    parser.add_argument("--public", default=os.path.join(KIT, "findings", "public.json"))
    parser.add_argument("--findings", default=os.path.join(KIT, "findings", "findings.json"))
    args = parser.parse_args()

    data = page_data(args.page)
    public = read_json(args.public)
    findings = read_json(args.findings)
    weeks = findings["subsidy_inputs"][WEEKS_KEY]
    plans, models = expected_subsidy(findings)
    report = Report()

    check_subsidy(report, "page subsidy", data.get("subsidy"), plans, models, weeks)
    if "subsidy" in findings:
        check_subsidy(report, "findings.json subsidy", findings["subsidy"], plans, models, weeks)
    else:
        report.problems.append('findings.json has no "subsidy" key; run tools/make-aa-cli-rate.py --write')
    check_series(report, data, public, plans, models)

    rows = sum(len(v) for v in data.get("series", {}).values())
    print("check-aa-cli-rate: {} figures checked ({} rows, {} plans, {} model factors)".format(
        report.checked, rows, len(plans), sum(len(v) for v in models.values())))
    for plan_id in sorted(plans):
        point, low, high = plans[plan_id]["factor"]
        print("  {:<20} {:8.3f}x  [{}, {}]".format(plan_id, point,
                                                  "n/a" if low is None else "{:.3f}".format(low),
                                                  "null" if high is None else "{:.3f}".format(high)))
    if report.problems:
        print("check-aa-cli-rate: {} mismatch(es):".format(len(report.problems)))
        for problem in report.problems[:50]:
            print("  " + problem)
        if len(report.problems) > 50:
            print("  ... and {} more".format(len(report.problems) - 50))
        sys.exit(1)
    print("check-aa-cli-rate: OK")


if __name__ == "__main__":
    main()
