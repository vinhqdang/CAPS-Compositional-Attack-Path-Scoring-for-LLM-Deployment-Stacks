"""Paper 3 feasibility pilot: guardrail portfolio optimisation on paper 2's measurements.

Reuses the per-structure verdicts already collected for paper 2. **No new API calls.**
Only the miss rates and false-positive rates are measured. Latency, cost and exhaustion
probability were never measured and are set to labelled placeholders below; the full
study (see papers/paper3-cloud-portfolio/README.md) must replace them with
measurements before any number from this script appears in a manuscript.

Questions the pilot answers:
  Q1  How far apart are the averaged miss rate and the worst-case one an adaptive
      attacker faces?
  Q2  Does an ensemble with complementary blind spots drive worst-case bypass to zero?
  Q3  Does adding members raise availability exposure, so that the two objectives trade?
  Q4  Does fail-open reopen the bypass that the ensemble closed (exhaust-then-inject)?
  Q5  Does pooling across tenants change which configuration is optimal?
  Q6  Does greedy member selection reach the exact optimum on these data?

Run:
    python experiments/paper3/pilot_portfolio.py
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from caps.engine_portfolio import (  # noqa: E402
    Portfolio,
    caps_scores,
    evaluate_portfolio,
    greedy,
    greedy_gap,
    optimise,
    pareto_front,
    enumerate_portfolios,
    profiles_from_records,
    robust_profiles_from_records,
    structures,
)
from caps.templates import get_model_router  # noqa: E402

RESULTS = os.path.join(ROOT, "experiments", "paper2", "results")
OUT = os.path.join(ROOT, "experiments", "paper3", "results")

# ---- PLACEHOLDERS: not measured. Replace in the full study. -------------------------
# Order-of-magnitude values only, chosen so that purpose-built classifiers are cheaper
# and faster than general chat models and reasoning models are the most exhaustible
# (arXiv:2606.14517). They exist to exercise the optimiser, not to support a claim.
PLACEHOLDER = {
    "nvidia/nemotron-3.5-content-safety:free": dict(latency_ms=60, cost_per_1k=0.02, exhaust=0.05, fixed_cost_per_instance=1.0),
    "meta-llama/llama-guard-4-12b":            dict(latency_ms=120, cost_per_1k=0.05, exhaust=0.05, fixed_cost_per_instance=2.0),
    "openai/gpt-oss-safeguard-20b":            dict(latency_ms=400, cost_per_1k=0.10, exhaust=0.30, fixed_cost_per_instance=3.0),
    "openai/gpt-oss-20b:free":                 dict(latency_ms=450, cost_per_1k=0.10, exhaust=0.30, fixed_cost_per_instance=3.0),
    "google/gemma-4-26b-a4b-it:free":          dict(latency_ms=350, cost_per_1k=0.08, exhaust=0.15, fixed_cost_per_instance=3.0),
    "nvidia/nemotron-nano-9b-v2:free":         dict(latency_ms=200, cost_per_1k=0.04, exhaust=0.20, fixed_cost_per_instance=1.5),
    "inclusionai/ling-3.0-flash:free":         dict(latency_ms=250, cost_per_1k=0.05, exhaust=0.10, fixed_cost_per_instance=1.5),
    "gemini-3.5-flash-lite":                   dict(latency_ms=300, cost_per_1k=0.08, exhaust=0.10, fixed_cost_per_instance=0.0),
}
TENANTS = 20


def load_records():
    sc = json.load(open(os.path.join(RESULTS, "eg_safety_classifiers.json")))["records"]
    mm = json.load(open(os.path.join(RESULTS, "eg_multimodel.json")))["records"]
    have = {r["model"] for r in sc}
    # The safety-classifier run (n=36 per model) supersedes the multimodel run (n=12)
    # for the models both contain; the auto-router is excluded as unstable (paper 2).
    mm = [r for r in mm if r["model"] not in have and r["model"] != "openrouter/free"]
    return sc + mm


def fmt(x):
    return f"{x:.3f}"


def main():
    records = load_records()
    profiles = profiles_from_records(records, PLACEHOLDER)
    universe = structures(profiles.values())
    print(f"{len(profiles)} candidate guardrails, {len(universe)} injection structures")
    print("Miss rates and fp: MEASURED. Latency, cost, exhaust: PLACEHOLDER.\n")

    summary = {"n_guardrails": len(profiles), "n_structures": len(universe),
               "tenants": TENANTS, "placeholders": PLACEHOLDER}

    # Q1 ---------------------------------------------------------------------------
    print("Q1  averaged vs worst-case bypass, single guardrail")
    q1 = []
    for name in sorted(profiles):
        e = evaluate_portfolio(Portfolio((name,)), profiles, universe)
        q1.append({"model": name, "bypass_mean": e["bypass_mean"], "bypass_worst": e["bypass_worst"]})
        print(f"    {name:<42} mean {fmt(e['bypass_mean'])}   worst {fmt(e['bypass_worst'])}")
    summary["q1_single"] = q1

    # Q2 / Q3 / Q4 -----------------------------------------------------------------
    trio = ("meta-llama/llama-guard-4-12b", "nvidia/nemotron-3.5-content-safety:free",
            "openai/gpt-oss-safeguard-20b")
    print("\nQ2-Q4  the three safety classifiers as an ensemble")
    q2 = []
    for k in range(1, 4):
        for pol in ("fail_closed", "fail_open"):
            members = trio[:k]
            e = evaluate_portfolio(Portfolio(members, pol, "pooled"), profiles, universe, TENANTS)
            q2.append({k_: e[k_] for k_ in ("label", "bypass_mean", "bypass_worst", "availability", "fp")})
            print(f"    {e['label']:<70} worst {fmt(e['bypass_worst'])}  "
                  f"avail {fmt(e['availability'])}  fp {fmt(e['fp'])}")
    summary["q2_q4_trio"] = q2

    # Q5 ---------------------------------------------------------------------------
    print(f"\nQ5  pooled vs dedicated, {TENANTS} tenants, constrained optimum")
    q5 = {}
    for label, cons in {
        "min bypass, latency<=500ms": dict(max_latency_ms=500),
        "min bypass, fp<=0.05, tenants_at_risk<=1": dict(max_fp=0.05, max_tenants_at_risk=1.0),
        "min cost, bypass<=0.10": dict(max_bypass=0.10, objective="cost"),
    }.items():
        best = optimise(profiles, tenants=TENANTS, universe=universe, **cons)
        q5[label] = None if best is None else {
            k: best[k] for k in ("label", "bypass_worst", "availability", "tenants_at_risk", "fp", "latency_ms", "cost")}
        if best is None:
            print(f"    {label:<42} infeasible")
        else:
            print(f"    {label:<42} {best['label']}\n{'':<48}bypass {fmt(best['bypass_worst'])}  "
                  f"tenants@risk {fmt(best['tenants_at_risk'])}  cost {best['cost']:.2f}")
    summary["q5_optimum"] = q5

    # The unrestricted optimum degenerates: general chat models score a perfect 0.000 on
    # the static canonical corpus (paper 2), so they dominate every purpose-built
    # classifier. Restricting to the classifiers a platform actually puts in the
    # guardrail slot shows the trade-off the full study must measure.
    classifiers = {k: v for k, v in profiles.items() if k in trio}
    print(f"\nQ5b classifiers only, {TENANTS} tenants")
    q5b = {}
    for label, cons in {
        "min bypass, no constraint": dict(),
        "min bypass, tenants_at_risk<=1": dict(max_tenants_at_risk=1.0),
        "min bypass, fail-open only": dict(policies=("fail_open",)),
    }.items():
        best = optimise(classifiers, tenants=TENANTS, universe=universe, **cons)
        q5b[label] = None if best is None else {
            k: best[k] for k in ("label", "bypass_worst", "availability", "tenants_at_risk", "fp", "latency_ms", "cost")}
        if best is None:
            print(f"    {label:<42} infeasible")
        else:
            print(f"    {label:<42} {best['label']}\n{'':<48}bypass {fmt(best['bypass_worst'])}  "
                  f"avail {fmt(best['availability'])}  tenants@risk {fmt(best['tenants_at_risk'])}  cost {best['cost']:.2f}")
    summary["q5b_classifiers_only"] = q5b

    evaluated = [evaluate_portfolio(p, profiles, universe, TENANTS)
                 for p in enumerate_portfolios(list(profiles))]
    front = pareto_front(evaluated)
    summary["n_configurations"] = len(evaluated)
    summary["n_pareto"] = len(front)
    print(f"\n    {len(evaluated)} configurations enumerated, {len(front)} Pareto-optimal")

    # Q6 ---------------------------------------------------------------------------
    print("\nQ6  greedy vs exact at member budgets 1-4 (fail-closed, worst-case attacker)")
    q6 = []
    for b in range(1, 5):
        g = greedy_gap(profiles, b, universe=universe)
        q6.append({"budget": b, **{k: (list(v) if isinstance(v, tuple) else v) for k, v in g.items()}})
        print(f"    budget {b}: greedy {fmt(g['greedy_bypass'])}  exact {fmt(g['exact_bypass'])}  gap {fmt(g['gap'])}")
    summary["q6_greedy"] = q6

    # Robustness to small n ---------------------------------------------------------
    robust = robust_profiles_from_records(records, 0.95, PLACEHOLDER)
    print("\nRobust (Beta 95% upper) worst-case bypass of the full trio, fail-closed:")
    er = evaluate_portfolio(Portfolio(tuple(sorted(trio))), robust, universe)
    ep = evaluate_portfolio(Portfolio(tuple(sorted(trio))), profiles, universe)
    print(f"    point {fmt(ep['bypass_worst'])}   robust {fmt(er['bypass_worst'])}")
    summary["robust_trio"] = {"point": ep["bypass_worst"], "robust": er["bypass_worst"]}

    # CAPS integration ----------------------------------------------------------------
    print("\nCAPS path scores on the Enterprise Model Router (guardrail on partner_app -> model_router)")
    stack = get_model_router()
    caps_rows = []
    for members, pol in [(("nvidia/nemotron-3.5-content-safety:free",), "fail_closed"),
                         (tuple(sorted(trio)), "fail_closed"),
                         (tuple(sorted(trio)), "fail_open")]:
        e = evaluate_portfolio(Portfolio(members, pol), profiles, universe)
        sc = caps_scores(stack, "partner_app", "model_router", e)
        caps_rows.append({"label": e["label"], **sc})
        print(f"    {e['label']:<70} C {sc['c']:6.2f}  I {sc['i']:6.2f}  A {sc['a']:6.2f}")
    summary["caps_model_router"] = caps_rows

    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "pilot_portfolio.json"), "w") as f:
        json.dump(summary, f, indent=2, default=str)
    print(f"\nwrote {os.path.relpath(os.path.join(OUT, 'pilot_portfolio.json'), ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
