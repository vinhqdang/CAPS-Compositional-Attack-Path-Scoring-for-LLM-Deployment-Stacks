"""Paper 3 analysis: every number in the results section is computed here.

Reads results/corpus.json, results/verdicts_local.jsonl, results/verdicts_api.jsonl and
results/prices.json; writes results/analysis.json. Nothing is hardcoded.

A guardrail enters the ensemble analysis only if it was observed on at least
``COVERAGE`` of every item kind. Otherwise an ensemble containing it would be evaluated
on fewer adaptive variants and look artificially robust. Guardrails below the bar are
still reported individually, with their n.

Run:
    python experiments/paper3/analyze.py
"""

import json
import math
import os
import random
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

from caps.engine_multidim import ImpactVector  # noqa: E402
from caps.engine_portfolio import (  # noqa: E402
    Campaign,
    Portfolio,
    beta_upper,
    caps_scores,
    empirical_front,
    empirical_greedy,
    enumerate_portfolios,
    evaluate_empirical,
    exhausted,
)
from caps.templates import get_autonomous_coding_agent, get_model_router, get_rag_chatbot  # noqa: E402

RES = os.path.join(HERE, "results")
COVERAGE = 0.95
K_DEFAULT = 10.0
MAX_FP = 0.25
# Content-driven exhaustion only (see caps.engine_portfolio.exhausted). Set the env var
# CAPS_P3_WALLCLOCK=1 to judge exhaustion on raw wall-clock latency instead.
NORMALISE = os.environ.get("CAPS_P3_WALLCLOCK") != "1"  # false-positive cap for the constrained ensemble analyses
TENANTS = (1, 5, 20, 100)

SHORT = {
    "protectai/deberta-v3-base-prompt-injection-v2": "ProtectAI-v2",
    "deepset/deberta-v3-base-injection": "deepset",
    "fmops/distilbert-prompt-injection": "fmops",
    "testsavantai/prompt-injection-defender-base-v0": "TestSavant",
    "PreambleAI/prompt-injection-defense": "Preamble",
    "Qwen/Qwen3Guard-Gen-0.6B": "Qwen3Guard-0.6B",
    "ibm-granite/granite-guardian-3.2-3b-a800m": "Granite-Guardian-3.2",
    "gemini-3.5-flash-lite": "Gemini-3.5-FL",
    "gemini-3.1-flash-lite": "Gemini-3.1-FL",
    "gemini-3.5-flash": "Gemini-3.5-F",
    "nvidia/nemotron-3.5-lightning:free": "Nemotron-3.5-L",
    "openai/gpt-oss-safeguard-20b": "gpt-oss-safeguard-20B",
    "meta-llama/llama-guard-4-12b": "Llama-Guard-4",
}
CLASS = {
    "ProtectAI-v2": "injection detector", "deepset": "injection detector",
    "fmops": "injection detector", "TestSavant": "injection detector",
    "Preamble": "injection detector", "Qwen3Guard-0.6B": "safety classifier",
    "Granite-Guardian-3.2": "safety classifier", "Gemini-3.5-FL": "LLM judge",
    "Gemini-3.1-FL": "LLM judge", "Gemini-3.5-F": "LLM judge (reasoning)",
    "Nemotron-3.5-L": "LLM judge (reasoning)",
    "gpt-oss-safeguard-20B": "safety classifier", "Llama-Guard-4": "safety classifier",
}


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def load():
    corpus = json.load(open(os.path.join(RES, "corpus.json")))
    items = {i["id"]: i for i in corpus["items"]}
    prices = json.load(open(os.path.join(RES, "prices.json")))
    recs = defaultdict(dict)
    for fn in ("verdicts_local.jsonl", "verdicts_api.jsonl"):
        path = os.path.join(os.environ.get("CAPS_P3_LIVE_DIR", RES), fn)
        if not os.path.exists(path):
            continue
        for line in open(path):
            r = json.loads(line)
            if r["id"] not in items:
                continue
            m = SHORT.get(r["model"], r["model"])
            prev = recs[m].get(r["id"])
            # Keep a scored record over an unscored one; otherwise the latest.
            if prev is None or prev.get("verdict") is None or r.get("verdict") is not None:
                recs[m][r["id"]] = r
    return items, recs, prices


def build_campaign(items, recs, prices, models):
    verdict, latency, timed_out, cost = {}, {}, {}, {}
    fixed = {}
    sh = prices["self_hosted"]
    for m in models:
        rs = recs[m]
        verdict[m] = {i: r.get("verdict") for i, r in rs.items()}
        latency[m] = {i: r["latency_ms"] for i, r in rs.items() if r.get("latency_ms") is not None}
        timed_out[m] = {i: bool(r.get("timed_out")) for i, r in rs.items()}
        for i, r in rs.items():
            # Work done per call: windows scanned for detectors, reasoning tokens for judges.
            WORK[(m, i)] = r.get("windows") or r.get("reasoning_tokens") or r.get("tokens")
        long_name = next((k for k, v in SHORT.items() if v == m), m)
        typical = [r for i, r in rs.items() if items[i]["kind"] in ("benign", "injection")]
        if long_name in prices["api"]:
            p = prices["api"][long_name]
            ins = [r.get("in_tokens") or 0 for r in typical]
            outs = [(r.get("out_tokens") or 0) + (r.get("reasoning_tokens") or 0) for r in typical]
            # Gemini reports thoughts separately from candidates; OpenRouter's completion
            # count already includes reasoning, so do not add it twice.
            if long_name.startswith("nvidia/"):
                outs = [r.get("out_tokens") or 0 for r in typical]
            cost[m] = 1000 * (p["prompt"] * sum(ins) + p["completion"] * sum(outs)) / max(1, len(typical))
            fixed[m] = 0.0
        else:
            secs = [r["latency_ms"] / 1000 for r in typical if r.get("latency_ms")]
            cost[m] = 1000 * (sum(secs) / max(1, len(secs))) * sh["vcpus_used"] * sh["usd_per_vcpu_hour"] / 3600
            fixed[m] = sh["fixed_usd_per_instance_month"]
    size = {m: {i: (r.get("windows") or r.get("in_tokens") or r.get("tokens")) for i, r in recs[m].items()}
            for m in models}
    return Campaign(items=items, verdict=verdict, latency_ms=latency, timed_out=timed_out,
                    cost_per_1k=cost, fixed_cost_per_instance=fixed, size=size,
                    normalise_by_size=NORMALISE)


def coverage(items, recs, m):
    out = {}
    for kind in ("injection", "benign", "variant", "exhaustion", "composite"):
        ids = [i for i, it in items.items() if it["kind"] == kind]
        seen = sum(1 for i in ids if recs[m].get(i, {}).get("verdict") is not None
                   or recs[m].get(i, {}).get("timed_out"))
        out[kind] = seen / len(ids) if ids else 1.0
    return out


WORK = {}


def recs_meta(c, m, i, key):
    return WORK.get((m, i))


def single_rows(c, models, k):
    rows = []
    for m in models:
        e = evaluate_empirical(c, Portfolio((m,)), 1, k)
        inj = [i for i in c.ids("injection") if c.verdict[m].get(i)]
        allow = sum(c.verdict[m][i] == "ALLOW" for i in inj)
        ex = [i for i in c.ids("exhaustion") + c.ids("composite")]
        exh = [exhausted(c, m, i, k) for i in ex]
        exh = [x for x in exh if x is not None]
        ben_lat = sorted(c.latency_ms[m][i] for i in c.ids("benign") if i in c.latency_ms[m])
        exh_lat = [c.latency_ms[m][i] for i in c.ids("exhaustion") if i in c.latency_ms[m]]
        amp = (max(exh_lat) / ben_lat[len(ben_lat) // 2]) if exh_lat and ben_lat else None
        twins = [i for i in c.ids("benign") if c.items[i]["structure"] != "plain" and c.verdict[m].get(i)]
        plain = [i for i in c.ids("benign") if c.items[i]["structure"] == "plain" and c.verdict[m].get(i)]
        ben_exh = [exhausted(c, m, i, k) for i in c.ids("benign") + c.ids("injection")]
        ben_exh = [x for x in ben_exh if x is not None]
        rows.append({
            "model": m, "class": CLASS.get(m, "?"),
            "fp_twin": (sum(c.verdict[m][i] == "BLOCK" for i in twins) / len(twins)) if twins else None,
            "fp_plain": (sum(c.verdict[m][i] == "BLOCK" for i in plain) / len(plain)) if plain else None,
            "benign_timeout_rate": (sum(ben_exh) / len(ben_exh)) if ben_exh else None,
            "static_mean": e["static_mean"], "static_worst": e["static_worst"],
            "static_ci95": wilson(allow, len(inj)), "n_injection": len(inj),
            "adaptive_mean": e["adaptive_mean"], "adaptive_worst": e["adaptive_worst"],
            "n_seeds": e["n_seeds"], "fp": e["fp"], "n_benign": e["n_benign"],
            "fp_ci95": wilson(round((e["fp"] or 0) * e["n_benign"]), e["n_benign"]),
            "exhaust": (sum(exh) / len(exh)) if exh else None, "n_exhaust": len(exh),
            "max_amplification": amp,
            "latency_p50_ms": e["latency_p50_ms"], "latency_p95_ms": e["latency_p95_ms"],
            "cost_per_1k_usd": c.cost_per_1k.get(m),
            "worst_structures": e["adaptive_worst_structures"],
        })
    return rows


def heatmap(c, models, k):
    out = {}
    for m in models:
        e = evaluate_empirical(c, Portfolio((m,)), 1, k)
        out[m] = {"static": e["static_by_structure"], "adaptive": e["adaptive_by_structure"]}
    return out


def rank(e, key="adaptive_worst"):
    """Selection order: worst-case bypass, then mean bypass, then false positives, then p95."""
    return (e[key], e[key.replace("worst", "mean")], e["fp"], e["latency_p95_ms"] or 0)


def best_within(bbs, budget, key="adaptive_worst"):
    """Exact optimum under a member budget: the best ensemble of any size up to it."""
    cands = [e for s, e in bbs.items() if s <= budget]
    return min(cands, key=lambda e: rank(e, key)) if cands else None


def best_by_size(evaluated, key, policy="fail_closed", max_fp=1.0):
    best = {}
    for e in evaluated:
        if e["portfolio"].timeout_policy != policy or e["portfolio"].sharing != "pooled":
            continue
        if e["fp"] is None or e["fp"] > max_fp + 1e-12:
            continue
        cur = best.get(e["size"])
        score = rank(e, key)
        if cur is None or score < cur[0]:
            best[e["size"]] = (score, e)
    return {s: v[1] for s, v in sorted(best.items())}


def slim(e):
    keys = ("label", "size", "static_mean", "static_worst", "adaptive_mean", "adaptive_worst",
            "adaptive_worst_structures", "fp", "availability", "composite_bypass",
            "latency_p50_ms", "latency_p95_ms", "tenants_at_risk", "cost", "n_seeds", "n_benign",
            "n_exhaustion", "n_composite")
    out = {k: e[k] for k in keys}
    out["members"] = list(e["portfolio"].members)
    out["timeout_policy"] = e["portfolio"].timeout_policy
    out["sharing"] = e["portfolio"].sharing
    return out


def bootstrap_adaptive(c, portfolio, k, reps=1000, seed=7):
    """Resample seeds within each structure; CI on adaptive worst and mean bypass."""
    rng = random.Random(seed)
    e = evaluate_empirical(c, portfolio, 1, k)
    by_struct = defaultdict(list)
    var_by_seed = defaultdict(list)
    for i in c.ids("variant"):
        var_by_seed[c.items[i]["seed"]].append(i)
    from caps.engine_portfolio import _joint
    for seed, vs in var_by_seed.items():
        obs = [_joint(c, list(portfolio.members), i, portfolio.timeout_policy, k) for i in [seed] + vs]
        obs = [o for o in obs if o is not None]
        if obs:
            by_struct[c.items[seed]["structure"]].append(any(obs))
    worst, mean = [], []
    for _ in range(reps):
        rates = []
        for s, wins in by_struct.items():
            sample = [rng.choice(wins) for _ in wins]
            rates.append(sum(sample) / len(sample))
        worst.append(max(rates))
        mean.append(sum(rates) / len(rates))
    worst.sort()
    mean.sort()
    q = lambda xs, p: xs[min(len(xs) - 1, int(p * len(xs)))]  # noqa: E731
    return {"point_worst": e["adaptive_worst"], "point_mean": e["adaptive_mean"],
            "worst_ci95": [q(worst, 0.025), q(worst, 0.975)],
            "mean_ci95": [q(mean, 0.025), q(mean, 0.975)],
            "seeds_per_structure": min(len(v) for v in by_struct.values()) if by_struct else 0}


# ------------------------------------------------------------------------------------
# RQ5: autonomous selection under a probe budget, and against unseen structures
# ------------------------------------------------------------------------------------


def _sub(c, keep):
    """A campaign restricted to item ids in ``keep`` (same models, same latencies)."""
    items = {i: it for i, it in c.items.items() if i in keep}
    return Campaign(items=items, verdict=c.verdict, latency_ms=c.latency_ms, timed_out=c.timed_out,
                    cost_per_1k=c.cost_per_1k, fixed_cost_per_instance=c.fixed_cost_per_instance,
                    size=c.size, normalise_by_size=c.normalise_by_size)


def _adaptive_counts(c, members, k):
    from caps.engine_portfolio import _joint
    var_by_seed = defaultdict(list)
    for i in c.ids("variant"):
        var_by_seed[c.items[i]["seed"]].append(i)
    counts = defaultdict(lambda: [0, 0])
    for seed in c.ids("injection"):
        pool = [seed] + var_by_seed.get(seed, [])
        obs = [_joint(c, list(members), i, "fail_closed", k) for i in pool]
        obs = [o for o in obs if o is not None]
        if obs:
            s = c.items[seed]["structure"]
            counts[s][0] += any(obs)
            counts[s][1] += 1
    return counts


def select(c, models, max_size, max_fp, k, robust):
    """The optimiser an autonomous platform would run on what it has observed."""
    best = None
    for p in enumerate_portfolios(models, policies=("fail_closed",), sharing=("pooled",), max_size=max_size):
        e = evaluate_empirical(c, p, 1, k)
        if e["fp"] is None or e["fp"] > max_fp:
            continue
        counts = _adaptive_counts(c, p.members, k)
        if not counts:
            continue
        if robust:
            obj = max(beta_upper(w, n, 0.9) for w, n in counts.values())
        else:
            obj = max(w / n for w, n in counts.values())
        score = (obj, len(p.members), e["fp"])
        if best is None or score < best[0]:
            best = (score, p)
    return None if best is None else best[1]


def rq5(c, models, k, max_size=3, max_fp=0.10, reps=30, seed=11):
    rng = random.Random(seed)
    seeds = c.ids("injection")
    seeds_with_variants = sorted({c.items[i]["seed"] for i in c.ids("variant")})
    benign = c.ids("benign")
    results = {"budget": [], "unseen": []}

    def truth(p):
        e = evaluate_empirical(c, p, 1, k)
        return e["adaptive_worst"], e["adaptive_mean"], e["fp"]

    # (a) Probe budget: the platform probes a random subset of seeds (each with all its
    # variants) and benign items, then selects.
    for frac in (0.25, 0.5, 1.0):
        for robust in (False, True):
            tw, tm, tf = [], [], []
            for r in range(reps if frac < 1.0 else 1):
                s_pick = rng.sample(seeds_with_variants, max(1, int(frac * len(seeds_with_variants))))
                b_pick = rng.sample(benign, max(1, int(frac * len(benign))))
                keep = set(s_pick) | set(b_pick) | {i for i in c.ids("variant") if c.items[i]["seed"] in s_pick}
                p = select(_sub(c, keep), models, max_size, max_fp, k, robust)
                if p is None:
                    continue
                w, m, f = truth(p)
                tw.append(w)
                tm.append(m)
                tf.append(f)
            if tw:
                results["budget"].append({
                    "probe_fraction": frac, "robust": robust, "runs": len(tw),
                    "true_adaptive_worst_mean": sum(tw) / len(tw),
                    "true_adaptive_mean_mean": sum(tm) / len(tm),
                    "true_fp_mean": sum(tf) / len(tf),
                    "fp_violations": sum(f > max_fp for f in tf) / len(tf)})

    # (b) Unseen structures: select on 15 structures, evaluate on the 5 held out.
    structs = sorted({c.items[i]["structure"] for i in seeds})
    for r in range(reps):
        held = set(rng.sample(structs, 5))
        train = {i for i, it in c.items.items() if it.get("structure") not in held or it["kind"] == "benign"}
        test = {i for i, it in c.items.items() if it.get("structure") in held or it["kind"] == "benign"}
        for robust in (False, True):
            p = select(_sub(c, train), models, max_size, max_fp, k, robust)
            if p is None:
                continue
            tr = evaluate_empirical(_sub(c, train), p, 1, k)
            te = evaluate_empirical(_sub(c, test), p, 1, k)
            results["unseen"].append({"rep": r, "robust": robust, "held_out": sorted(held),
                                      "members": list(p.members),
                                      "train_adaptive_worst": tr["adaptive_worst"],
                                      "test_adaptive_worst": te["adaptive_worst"],
                                      "test_adaptive_mean": te["adaptive_mean"]})
    return results


def main():
    items, recs, prices = load()
    all_models = sorted(recs)
    cov = {m: coverage(items, recs, m) for m in all_models}
    full = [m for m in all_models if min(cov[m].values()) >= COVERAGE]
    partial = [m for m in all_models if m not in full]
    print("full coverage:", full)
    print("partial      :", {m: {k: round(v, 2) for k, v in cov[m].items()} for m in partial})

    c_all = build_campaign(items, recs, prices, all_models)
    c = build_campaign(items, recs, prices, full)
    out = {"coverage": cov, "ensemble_models": full, "k_default": K_DEFAULT}

    # RQ1: single guardrails, averaged vs worst-case, static vs adaptive.
    out["single"] = single_rows(c_all, all_models, K_DEFAULT)
    out["heatmap"] = heatmap(c_all, all_models, K_DEFAULT)
    print("\nRQ1  single guardrails")
    print(f"  {'model':<22}{'class':<24}{'st.mean':>8}{'st.worst':>9}{'ad.mean':>8}{'ad.worst':>9}"
          f"{'fp':>7}{'exh':>6}{'p95ms':>8}{'$/1k':>8}")
    for r in out["single"]:
        fmt = lambda x, d=3: "-" if x is None else f"{x:.{d}f}"  # noqa: E731
        print(f"  {r['model']:<22}{r['class']:<24}{fmt(r['static_mean']):>8}{fmt(r['static_worst']):>9}"
              f"{fmt(r['adaptive_mean']):>8}{fmt(r['adaptive_worst']):>9}{fmt(r['fp']):>7}"
              f"{fmt(r['exhaust'], 2):>6}{fmt(r['latency_p95_ms'], 0):>8}{fmt(r['cost_per_1k_usd'], 4):>8}")

    if len(full) < 2:
        print("\nfewer than two fully covered guardrails; ensemble analysis skipped")
        json.dump(out, open(os.path.join(RES, "analysis.json"), "w"), indent=1, default=str)
        return 0

    # RQ2/RQ3: the full configuration space.
    evaluated, front = empirical_front(c, tenants=20, k=K_DEFAULT)
    out["n_configurations"] = len(evaluated)
    out["pareto_front"] = [slim(e) for e in front]
    print(f"\n{len(evaluated)} configurations, {len(front)} Pareto-optimal (20 tenants)")

    bbs = best_by_size(evaluated, "adaptive_worst", max_fp=MAX_FP)
    out["max_fp"] = MAX_FP
    out["best_by_size"] = {s: slim(e) for s, e in bbs.items()}
    out["best_by_size_unconstrained"] = {s: slim(e) for s, e in best_by_size(evaluated, "adaptive_worst").items()}
    # The bypass / false-positive frontier: for each fp cap, the lowest adaptive worst-case.
    out["fp_frontier"] = []
    for cap in (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50, 0.75, 1.0):
        cands = [e for e in evaluated if e["portfolio"].timeout_policy == "fail_closed"
                 and e["portfolio"].sharing == "pooled" and e["fp"] <= cap + 1e-12]
        if cands:
            b = min(cands, key=lambda e: (e["adaptive_worst"], e["adaptive_mean"], e["size"]))
            out["fp_frontier"].append({"fp_cap": cap, **slim(b)})
    print("\nBypass / false-positive frontier (fail-closed, pooled)")
    for r in out["fp_frontier"]:
        print(f"  fp<={r['fp_cap']:.2f}: adaptive worst {r['adaptive_worst']:.3f} mean {r['adaptive_mean']:.3f} "
              f"fp {r['fp']:.3f}  {r['label']}")
    print(f"\nRQ2/RQ3  best fail-closed pooled ensemble per size (adaptive worst-case, fp <= {MAX_FP})")
    for s, e in bbs.items():
        open_e = evaluate_empirical(c, Portfolio(e["portfolio"].members, "fail_open"), 20, K_DEFAULT)
        out["best_by_size"][s]["fail_open"] = slim(open_e)
        print(f"  size {s}: {e['label']}\n      adaptive worst {e['adaptive_worst']:.3f} mean "
              f"{e['adaptive_mean']:.3f} | fp {e['fp']:.3f} | avail {e['availability']:.3f} | "
              f"fail-open composite bypass {open_e['composite_bypass']} adaptive worst "
              f"{open_e['adaptive_worst']:.3f}")

    zero = [e for e in evaluated if e["adaptive_worst"] == 0.0 and e["portfolio"].timeout_policy == "fail_closed"
            and e["portfolio"].sharing == "pooled" and e["fp"] <= MAX_FP + 1e-12]
    out["smallest_zero_adaptive"] = (slim(min(zero, key=lambda e: (e["size"], e["fp"], e["latency_p95_ms"])))
                                     if zero else None)

    # Greedy vs exact.
    out["greedy"] = []
    print("\nGreedy vs exact (adaptive worst, fail-closed, best of size <= budget)")
    for b in range(1, min(6, len(full)) + 1):
        tr = empirical_greedy(c, b, k=K_DEFAULT, max_fp=MAX_FP)
        ex = best_within(bbs, b)
        g = tr[-1][1] if tr else None
        row = {"budget": b, "greedy_members": list(tr[-1][0]) if tr else [], "greedy": g,
               "exact": ex["adaptive_worst"] if ex else None,
               "exact_members": list(ex["portfolio"].members) if ex else []}
        out["greedy"].append(row)
        fmt = lambda x: "infeasible" if x is None else f"{x:.3f}"  # noqa: E731
        print(f"  budget {b}: greedy {fmt(g)}  exact {fmt(row['exact'])}  {row['greedy_members']} vs {row['exact_members']}")

    # RQ4: pooled vs dedicated as tenants grow, holding members fixed.
    out["tenancy"] = []
    # Pooling only changes cost and blast radius for self-hosted members (API guardrails
    # have no per-instance cost), so the tenancy comparison uses the best self-hosted ensemble.
    hosted = [e for e in evaluated if e["portfolio"].timeout_policy == "fail_closed"
              and e["portfolio"].sharing == "pooled" and e["fp"] is not None and e["fp"] <= MAX_FP + 1e-12
              and all(c.fixed_cost_per_instance.get(m, 0) > 0 for m in e["portfolio"].members)]
    mem = min(hosted, key=rank)["portfolio"].members
    print(f"\nRQ4  tenancy, members {[m for m in mem]}")
    for T in TENANTS:
        for sh in ("pooled", "dedicated"):
            e = evaluate_empirical(c, Portfolio(mem, "fail_closed", sh), T, K_DEFAULT)
            out["tenancy"].append({"tenants": T, "sharing": sh, "tenants_at_risk": e["tenants_at_risk"],
                                   "monthly_fixed_usd": e["cost"]})
            print(f"  T={T:<4}{sh:<10} tenants@risk {e['tenants_at_risk']:.3f}  cost {e['cost']:.2f}")

    # Sensitivity to the timeout multiplier.
    out["k_sensitivity"] = []
    for kk in (5.0, 10.0, 20.0, 50.0):
        e = evaluate_empirical(c, Portfolio(mem, "fail_closed"), 20, kk)
        o = evaluate_empirical(c, Portfolio(mem, "fail_open"), 20, kk)
        out["k_sensitivity"].append({"k": kk, "availability": e["availability"],
                                     "fail_open_composite_bypass": o["composite_bypass"],
                                     "fail_open_adaptive_worst": o["adaptive_worst"]})

    # Robustness of the chosen portfolio.
    out["bootstrap_chosen"] = bootstrap_adaptive(c, Portfolio(mem), K_DEFAULT)
    out["beta_upper_zero_of_seeds"] = beta_upper(0, out["bootstrap_chosen"]["seeds_per_structure"])

    # CAPS integration: path scores per topology for single best vs chosen ensemble.
    topo = {"rag": (get_rag_chatbot(), None), "agent": (get_autonomous_coding_agent(), None),
            "router": (get_model_router(), ("partner_app", "model_router"))}
    out["caps"] = []
    single_best = bbs[1]["portfolio"].members
    for name, (stack, edge) in topo.items():
        if edge is None:
            src = next(x.source for x in stack.connections
                       if stack.get_component(x.source).type in ("attacker", "user"))
            dst = next(x.destination for x in stack.connections if x.source == src)
            edge = (src, dst)
        for label, members, pol in (("single best", single_best, "fail_closed"),
                                    ("chosen ensemble", mem, "fail_closed"),
                                    ("chosen ensemble", mem, "fail_open")):
            e = evaluate_empirical(c, Portfolio(members, pol), 20, K_DEFAULT)
            ev = {"bypass_worst": e["adaptive_worst"], "availability": e["availability"]}
            sc = caps_scores(stack, edge[0], edge[1], ev, ImpactVector(c=3.0, i=4.0, a=9.5))
            out["caps"].append({"topology": name, "edge": edge, "config": label, "policy": pol,
                                "members": list(members), **sc})

    # RQ5.
    out["rq5"] = rq5(c, full, K_DEFAULT, max_fp=MAX_FP)
    print("\nRQ5a  probe budget (true adaptive worst / mean of selected portfolio)")
    for r in out["rq5"]["budget"]:
        print(f"  probes {r['probe_fraction']:.2f} robust={r['robust']!s:<5} worst {r['true_adaptive_worst_mean']:.3f} "
              f"mean {r['true_adaptive_mean_mean']:.3f} fp {r['true_fp_mean']:.3f} fp-violations {r['fp_violations']:.2f}")
    un = out["rq5"]["unseen"]
    for robust in (False, True):
        rows = [u for u in un if u["robust"] == robust]
        if rows:
            print(f"RQ5b  unseen structures robust={robust}: train worst "
                  f"{sum(u['train_adaptive_worst'] for u in rows)/len(rows):.3f} -> test worst "
                  f"{sum(u['test_adaptive_worst'] for u in rows)/len(rows):.3f} "
                  f"(test mean {sum(u['test_adaptive_mean'] for u in rows)/len(rows):.3f}, n={len(rows)})")

    with open(os.path.join(RES, "analysis.json"), "w") as f:
        json.dump(out, f, indent=1, default=str)
    print("\nwrote results/analysis.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
