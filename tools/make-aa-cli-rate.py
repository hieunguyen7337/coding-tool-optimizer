#!/usr/bin/env python3
"""Rebuild the inline data of findings/aa-cli-rate/index.html (public scores against cost per task).

Usage: tools/make-aa-cli-rate.py [--write]

Reads findings/public.json (Coding Agent Index v2.1 and Intelligence Index rows) and
findings/findings.json "subsidy_inputs" (weeks per month, model weights, the Fable weekly cap and the
plan list: each plan's price, its weekly API dollars in its reference model, and the models it
applies to). It computes each plan's factor, each model's factor on each plan, and every plan-rate
cost per task, and rewrites the page's <script type="application/json" id="data"> block. With --write
it also rewrites the top-level "subsidy" key of findings/findings.json, keeping that file's indent,
separators and key order.

Model key: family@version. The family is the model name without its parenthesised harness, its
version numbers and a leading "claude-": "GPT-6 Astra" and "gpt-6.3-astra" are gpt-astra@6 and
gpt-astra@6.3; "claude-fable-5-2" is fable@5.2. Newest model per family: where AA lists more than
one version of a family, only the highest version is shown (gpt-6.3-astra replaces gpt-6-astra and
gpt-6.2-astra; gpt-6.2-sol replaces gpt-6.1-sol). Families with one version are untouched, so the
gemini models (neon, hydrogen, carbon) are three families. Rows are keyed by (model key, effort,
metric); the latest date wins, and a tie goes to the later row in the file.

Weekly API $ of a model on a plan = the plan's weekly $ x (reference weight / model weight). Fable is
also capped: min(weekly, cap), where cap = fable_weekly_cap.max_usd x plan weekly $ /
fable_weekly_cap.max_plan_weekly_usd. Plan factor = weekly API $ x weeks_per_month / price, and a
model's factor on a plan is the same with the model's weekly $. Plan $ per task = API $ per task /
factor. Intervals are [low, high]; a null high is unbounded, and a null bound with no status is not
known (n/a). A model whose weight is pending has no measured weekly figure and its low end is pending.
tools/check-aa-cli-rate.py recomputes every figure independently from the same inputs.
Stdlib only, deterministic.
"""

import argparse
import json
import os
import re
import sys

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC = os.path.join(KIT, "findings", "public.json")
FINDINGS = os.path.join(KIT, "findings", "findings.json")
PAGE = os.path.join(KIT, "findings", "aa-cli-rate", "index.html")

USD_DIGITS = 2        # weekly and monthly API value
FACTOR_DIGITS = 3     # subsidy factor
TASK_DIGITS = 6       # plan $ per task

EFFORTS = ["max", "xhigh", "high", "medium", "low"]

# Lane -> maker. The page colors by maker.
MAKERS = {
    "opus": "anthropic", "sonnet": "anthropic", "haiku": "anthropic", "fable": "anthropic",
    "sol": "openai", "terra": "openai", "luna": "openai", "astra": "openai",
    "gemini": "google", "grok": "xai",
}
MAKER_LABELS = {"anthropic": "Anthropic", "openai": "OpenAI", "google": "Google", "xai": "xAI"}

# Index id -> AA metrics. The label is read from the chosen rows' source ("... Index v2.1, ...").
INDEXES = {
    "cai21": {"label": "Coding Agent Index", "source_re": r"Coding Agent Index v(\d+(?:\.\d+)*)",
              "score": "aa_cai21_index", "cost": "aa_cai21_cost_per_task_usd",
              "extra": {"tb_pct": "aa_cai21_tb_pct"}},
    "ii": {"label": "Intelligence Index", "source_re": r"Intelligence Index v(\d+(?:\.\d+)*)",
           "score": "aa_ii_score", "cost": "aa_ii_cost_per_task_usd", "extra": {}},
}

MODEL_NAMES = {
    "opus@5.5": "Claude Opus 5.5", "sonnet@5.5": "Claude Sonnet 5.5", "haiku@5.5": "Claude Haiku 5.5",
    "fable@5.2": "Claude Fable 5.2", "gpt-astra@6.3": "GPT-6.3 Astra", "gpt-sol@6.2": "GPT-6.2 Sol",
    "gpt-terra@6.1": "GPT-6.1 Terra", "gpt-luna@6": "GPT-6 Luna", "gemini-neon@4": "Gemini 4 Neon",
    "gemini-hydrogen@4": "Gemini 4 Hydrogen", "gemini-carbon@4": "Gemini 4 Carbon", "grok@4.7": "Grok 4.7",
}

DATA_RE = re.compile(r'(<script type="application/json" id="data">)(.*?)(</script>)', re.S)


def load(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def rnd(value, digits):
    return None if value is None else round(value, digits)


def money(point, low, high):
    return {"interval": [rnd(low, USD_DIGITS), rnd(high, USD_DIGITS)], "point": rnd(point, USD_DIGITS)}


def model_key(model):
    """(key, family, version) of an AA model name. The key is family@version, e.g. gpt-astra@6.3."""
    text = re.sub(r"\([^)]*\)", " ", model).lower()
    version = tuple(int(v) for v in re.findall(r"\d+", text))
    if not version:
        raise SystemExit("make-aa-cli-rate: no version in model {!r}".format(model))
    words = [w for w in re.split(r"[^a-z]+", text) if w]
    if words[:1] == ["claude"]:
        words = words[1:]
    family = "-".join(words)
    return "{}@{}".format(family, ".".join(str(v) for v in version)), family, version


def harness_of(source):
    match = re.search(r"Coding Agent Index v\d+(?:\.\d+)*, (.+?) harness agent page", source)
    return match.group(1) if match else None


def pick(public):
    """Chosen rows keyed by (model key, effort, metric), and the model key -> lane map."""
    metrics = set()
    for spec in INDEXES.values():
        metrics.update([spec["score"], spec["cost"]] + list(spec["extra"].values()))
    candidates = []
    for order, row in enumerate(public):
        if row.get("metric") in metrics and row.get("lane") in MAKERS:
            key, family, version = model_key(row["model"])
            candidates.append((row, key, family, version, order))
    newest = {}
    for _, _, family, version, _ in candidates:
        if family not in newest or version > newest[family]:
            newest[family] = version
    best, lanes = {}, {}
    for row, key, family, version, order in candidates:
        if version != newest[family]:
            continue
        slot = (key, row["effort"], row["metric"])
        rank = (row.get("date", ""), order)
        if slot not in best or rank >= best[slot][0]:
            best[slot] = (rank, row)
        lanes.setdefault(key, row["lane"])
    return {slot: value[1] for slot, value in best.items()}, lanes


def weekly_for(plan, model, weights, cap):
    """((point, low, high) weekly API $ of a model on a plan, status, capped)."""
    ref = plan["reference_model"]
    w_ref = float(weights[ref]["point"])
    spec = weights[model]
    w = float(spec["point"])
    if spec.get("interval") is not None:
        w_lo, w_hi = float(spec["interval"][0]), float(spec["interval"][1])
    else:
        w_lo = w_hi = w
    est = plan["weekly_api_usd"]
    big_p, big_l, big_h = est["point"], est["interval"][0], est["interval"][1]
    point = big_p * w_ref / w
    low = None if big_l is None else big_l * w_ref / w_hi
    high = None if big_h is None or w_lo == 0 else big_h * w_ref / w_lo
    capped = bool(spec.get("cap"))
    if capped:
        limit = cap["max_usd"] * big_p / cap["max_plan_weekly_usd"]
        point = min(point, limit)
        low = None if low is None else min(low, limit)
        high = limit if high is None else min(high, limit)
    return (point, low, high), spec.get("status", "measured"), capped


def factor_of(weekly, weeks, price):
    return tuple(None if v is None else v * weeks / price for v in weekly)


def per_task(api, factor, pending):
    """Plan $ per task from the API $ per task and the (point, low, high) factor. A pending factor
    with no upper bound has no low end yet, so its low is None rather than zero."""
    point, low, high = factor
    if low is None:
        return {"high": None, "low": None, "point": rnd(api / point, TASK_DIGITS)}
    if high is None:
        low_task = None if pending else 0.0
    else:
        low_task = rnd(api / high, TASK_DIGITS)
    return {"high": rnd(api / low, TASK_DIGITS), "low": low_task, "point": rnd(api / point, TASK_DIGITS)}


def subsidy_block(inp, weights_used, chosen_models, as_of):
    weeks = inp["weeks_per_month"]
    cap = inp["fable_weekly_cap"]
    factors, model_factors, exact = {}, {}, {}
    for plan in inp["plans"]:
        est = plan["weekly_api_usd"]
        price = plan["price_usd_month"]
        weekly = (est["point"], est["interval"][0], est["interval"][1])
        factor = factor_of(weekly, weeks, price)
        factors[plan["id"]] = {
            "allowance": est["status"],
            "factor": {"interval": [rnd(factor[1], FACTOR_DIGITS), rnd(factor[2], FACTOR_DIGITS)],
                       "point": rnd(factor[0], FACTOR_DIGITS)},
            "maker": plan["maker"],
            "models": sorted(plan["models"]),
            "monthly_api_usd": money(*tuple(None if v is None else v * weeks for v in weekly)),
            "plan": plan["plan"],
            "plan_id": plan["id"],
            "price_usd_month": price,
            "reference_model": plan["reference_model"],
            "source": est["source"],
            "weekly_api_usd": money(*weekly),
        }
        for key in plan["models"]:
            if key not in chosen_models:
                continue
            spec_weekly, status, capped = weekly_for(plan, key, weights_used, cap)
            model_f = factor_of(spec_weekly, weeks, price)
            entry = model_factors.setdefault(key, {})
            entry[plan["id"]] = {
                "capped": capped,
                "factor": {"interval": [rnd(model_f[1], FACTOR_DIGITS), rnd(model_f[2], FACTOR_DIGITS)],
                           "point": rnd(model_f[0], FACTOR_DIGITS), "status": status},
                "weekly_api_usd": money(*spec_weekly),
            }
            exact[(key, plan["id"])] = (model_f, status)
    block = {
        "_note": ("Subsidy factor = API value of a month's allowance / the plan's monthly price; a month is {:g} "
                  "weeks. Intervals are [low, high]; null means unbounded, or n/a when the input is not known. "
                  "Plan $ per task = API $ per task / the model's factor on that plan. Assumes the whole "
                  "allowance is used every week. Allowances are measured or third-party, never "
                  "vendor-published. Generated by tools/make-aa-cli-rate.py, checked by "
                  "tools/check-aa-cli-rate.py.").format(weeks),
        "as_of": as_of,
        "factors": factors,
        "generated_by": "tools/make-aa-cli-rate.py",
        "model_factors": model_factors,
        "weeks_per_month": weeks,
    }
    return block, exact


def build(public, findings):
    inp = findings["subsidy_inputs"]
    weights_used = inp["model_weights"]
    chosen, lanes = pick(public)
    as_of = max(row["date"] for row in chosen.values())

    labels = {}
    for index_id, spec in INDEXES.items():
        versions = set()
        for (key, effort, metric), row in chosen.items():
            if metric == spec["score"]:
                found = re.search(spec["source_re"], row["source"])
                if not found:
                    raise SystemExit("make-aa-cli-rate: source of {} has no {} version".format(key, spec["label"]))
                versions.add(found.group(1))
        if len(versions) != 1:
            raise SystemExit("make-aa-cli-rate: {} rows name more than one version: {}".format(index_id, sorted(versions)))
        labels[index_id] = "{} v{}".format(spec["label"], versions.pop())

    scored = {key for (key, _, metric) in chosen if metric in {s["score"] for s in INDEXES.values()}}
    for key in scored:
        if key not in weights_used and any(key in p["models"] for p in inp["plans"]):
            raise SystemExit("make-aa-cli-rate: no model_weights entry for {}".format(key))
    block, exact = subsidy_block(inp, weights_used, scored, as_of)

    models = {}
    for key in sorted(scored):
        maker = MAKERS[lanes[key]]
        plans = [p["id"] for p in inp["plans"] if key in p["models"] and p["maker"] == maker]
        models[key] = {"maker": maker, "name": MODEL_NAMES.get(key, key), "plans": plans}

    series = {}
    sources = {}
    for index_id, spec in sorted(INDEXES.items()):
        out = []
        pairs = sorted({(key, effort) for (key, effort, metric) in chosen if metric == spec["score"]},
                       key=lambda p: (p[0], EFFORTS.index(p[1]) if p[1] in EFFORTS else 99))
        for key, effort in pairs:
            score_row = chosen[(key, effort, spec["score"])]
            cost_row = chosen.get((key, effort, spec["cost"]))
            api = None if cost_row is None else float(cost_row["value"])
            plan_usd = None
            if api is not None and models[key]["plans"]:
                plan_usd = {}
                for plan_id in models[key]["plans"]:
                    factor, status = exact[(key, plan_id)]
                    task = per_task(api, factor, status == "pending")
                    task["factor"] = block["model_factors"][key][plan_id]["factor"]
                    plan_usd[plan_id] = task
            item = {
                "api_usd": api,
                "date": score_row["date"],
                "effort": effort,
                "model": key,
                "plan_usd": plan_usd,
                "score": score_row["value"],
                "url": score_row["url"],
            }
            if index_id == "cai21":
                item["harness"] = harness_of(score_row["source"])
            for field, metric in sorted(spec["extra"].items()):
                extra = chosen.get((key, effort, metric))
                item[field] = None if extra is None else extra["value"]
            out.append(item)
            sources.setdefault(score_row["url"], {"date": score_row["date"], "index": index_id,
                                                  "url": score_row["url"]})
        series[index_id] = out
    data = {
        "as_of": as_of,
        "efforts": list(EFFORTS),
        "generated_by": "tools/make-aa-cli-rate.py",
        "indexes": {key: {"label": labels[key]} for key in INDEXES},
        "makers": MAKER_LABELS,
        "models": models,
        "series": series,
        "sources": sorted(sources.values(), key=lambda s: (s["index"], s["url"])),
        "subsidy": block,
    }
    return data, block


def sort_tree(value):
    if isinstance(value, dict):
        return {key: sort_tree(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [sort_tree(item) for item in value]
    return value


def page_json(data):
    text = json.dumps(data, sort_keys=True, indent=1, ensure_ascii=True)
    return "\n" + text.replace("</", "<\\/") + "\n"


def write_page(data):
    html = load(PAGE)
    if not DATA_RE.search(html):
        raise SystemExit("make-aa-cli-rate: {} has no data block".format(PAGE))
    new = DATA_RE.sub(lambda m: m.group(1) + page_json(data) + m.group(3), html, count=1)
    if new != html:
        with open(PAGE, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(new)
    return new != html


def findings_style(text):
    indent = 3
    for line in text.splitlines()[1:]:
        stripped = line.lstrip(" ")
        if stripped and len(stripped) < len(line):
            indent = len(line) - len(stripped)
            break
    sep = (",", " : ") if '" : ' in text else (",", ": ")
    ascii_only = all(ord(ch) < 128 for ch in text)
    return indent, sep, ascii_only


def write_findings(block):
    text = load(FINDINGS)
    tree = json.loads(text)
    indent, sep, ascii_only = findings_style(text)

    def dump(obj):
        return json.dumps(obj, indent=indent, separators=sep, ensure_ascii=ascii_only) + "\n"

    if dump(tree) != text:
        print("make-aa-cli-rate: warning: findings.json does not round-trip byte for byte; "
              "it will be re-serialized", file=sys.stderr)
    block = sort_tree(block)
    if "subsidy" in tree:
        tree["subsidy"] = block
        out = tree
    else:
        # Insert at its sorted place among the top-level keys, keeping the others in order.
        out, placed = {}, False
        for key, value in tree.items():
            if not placed and key > "subsidy":
                out["subsidy"] = block
                placed = True
            out[key] = value
        if not placed:
            out["subsidy"] = block
    new = dump(out)
    if new != text:
        with open(FINDINGS, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(new)
    return new != text


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true",
                        help='also rewrite the "subsidy" key of findings/findings.json')
    args = parser.parse_args()
    public = json.loads(load(PUBLIC))
    findings = json.loads(load(FINDINGS))
    data, block = build(public, findings)
    changed = write_page(data)
    print("make-aa-cli-rate: page data {} ({} Coding Agent rows, {} Intelligence rows, {} plan factors, "
          "{} model factors)".format("rewritten" if changed else "unchanged", len(data["series"]["cai21"]),
                                     len(data["series"]["ii"]), len(block["factors"]),
                                     sum(len(v) for v in block["model_factors"].values())))
    if args.write:
        changed = write_findings(block)
        print("make-aa-cli-rate: findings.json subsidy {}".format("rewritten" if changed else "unchanged"))
    for key in sorted(block["factors"]):
        entry = block["factors"][key]
        low, high = entry["factor"]["interval"]
        print("  {:<18} {:>8.3f}x  [{}, {}]  {}".format(key, entry["factor"]["point"],
                                                       "n/a" if low is None else "{:.3f}".format(low),
                                                       "null" if high is None else "{:.3f}".format(high),
                                                       entry["allowance"]))


if __name__ == "__main__":
    main()
