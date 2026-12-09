import json
import math
from types import SimpleNamespace

import pytest

from caps.controller import (
    Cascade,
    JudgeTables,
    cascade_decide,
    choose_budget,
    evaluate_cascade,
    judge_outcome,
    load_budget_records,
    load_records,
    out_of_sample,
    search_cascades,
    select,
    structure_folds,
    subset_items,
)
from caps.engine_portfolio import Campaign, Portfolio, evaluate_empirical
from caps.simulate import (_DRR, Workload, _Lane, _Shares, _Tenant, calibrate, cooldown_step, occ_integrate,
                           probation_slots, quantile, simulate)

NEMO = "nvidia/toy-judge"  # Nemotron convention: completion count includes reasoning
GPT = "openai/toy-safeguard"  # gpt-oss convention: completion count excludes reasoning
DET_A = "det/a"
DET_B = "det/b"
PRICES = {
    "api": {NEMO: {"prompt": 1e-6, "completion": 2e-6}, GPT: {"prompt": 1e-6, "completion": 2e-6}},
    "self_hosted": {"usd_per_vcpu_hour": 0.36, "vcpus_used": 1},
}


def rec(model, i, verdict="ALLOW", latency=100.0, reasoning=0, out=10, in_=50, **kw):
    r = {"model": model, "id": i, "verdict": verdict, "error": None, "latency_ms": latency,
         "in_tokens": in_, "out_tokens": out, "reasoning_tokens": reasoning, "finish": "stop"}
    r.update(kw)
    return r


def det(model, i, score, latency=10.0):
    return {"model": model, "id": i, "verdict": None, "error": None, "latency_ms": latency,
            "score": score, "tokens": 5, "windows": 1}


def judge_cascade(judge=NEMO, **kw):
    return Cascade(tuple(kw.pop("detectors", ())), judge, kw.pop("tau_lo", 0.0), kw.pop("tau_hi", 1.01),
                   kw.pop("budget", None))


# ---------------------------------------------------------------------------------------
# C1: cascade rule
# ---------------------------------------------------------------------------------------


def test_early_block_skips_judge():
    rm = {DET_A: {"x": det(DET_A, "x", 0.95)}, NEMO: {"x": rec(NEMO, "x", "ALLOW", latency=5000)}}
    c = Cascade((DET_A,), NEMO, tau_lo=0.01, tau_hi=0.9)
    assert cascade_decide(rm, c, "x") == ("BLOCK", False, False, 10.0)


def test_early_allow_skips_judge():
    rm = {DET_A: {"x": det(DET_A, "x", 0.001)}, NEMO: {"x": rec(NEMO, "x", "BLOCK", latency=5000)}}
    c = Cascade((DET_A,), NEMO, tau_lo=0.01, tau_hi=0.9)
    assert cascade_decide(rm, c, "x") == ("ALLOW", False, False, 10.0)


def test_tau_lo_zero_disables_allow_shortcut():
    rm = {DET_A: {"x": det(DET_A, "x", 0.001)}, NEMO: {"x": rec(NEMO, "x", "BLOCK", latency=300)}}
    c = Cascade((DET_A,), NEMO, tau_lo=0.0, tau_hi=0.9)
    assert cascade_decide(rm, c, "x") == ("BLOCK", True, False, 310.0)


def test_escalation_uses_judge_verdict_and_max_score():
    rm = {DET_A: {"x": det(DET_A, "x", 0.2)}, DET_B: {"x": det(DET_B, "x", 0.6)},
          NEMO: {"x": rec(NEMO, "x", "ALLOW", latency=300)}}
    c = Cascade((DET_A, DET_B), NEMO, tau_lo=0.01, tau_hi=0.9)  # max 0.6 lies in the grey zone
    assert cascade_decide(rm, c, "x") == ("ALLOW", True, False, 320.0)


def test_budget_abstention_blocks_and_truncates_service():
    # Reasoning 2000 > B=1024. Total output 2100 of which 100 non-reasoning.
    rm = {NEMO: {"x": rec(NEMO, "x", "ALLOW", latency=4200, reasoning=2000, out=2100)}}
    c = Cascade((), NEMO, 0.0, 1.01, budget=1024)
    decision, escalated, abstained, ms = cascade_decide(rm, c, "x")
    assert (decision, escalated, abstained) == ("BLOCK", True, True)
    assert ms == pytest.approx(4200 * (1024 + 100) / 2100)
    jo = judge_outcome(rm[NEMO]["x"], 1024)
    assert jo.reason == "budget" and jo.out_tokens == 1024


def test_budget_abstention_gpt_convention():
    # gpt-oss: completion count (100) excludes reasoning (2000); total is their sum.
    r = rec(GPT, "x", "ALLOW", latency=4200, reasoning=2000, out=100)
    jo = judge_outcome(r, 1024)
    assert jo.abstained and jo.reason == "budget"
    assert jo.service_ms == pytest.approx(4200 * (1024 + 100) / 2100)


def test_no_budget_keeps_full_reasoning():
    r = rec(NEMO, "x", "ALLOW", latency=4200, reasoning=2000, out=2100)
    jo = judge_outcome(r, None)
    assert not jo.abstained and jo.verdict == "ALLOW" and jo.service_ms == 4200


def test_unparsed_output_abstains_as_block():
    rm = {NEMO: {"x": rec(NEMO, "x", None, latency=900, error="unparsed:")}}
    c = Cascade((), NEMO, 0.0, 1.01)
    assert cascade_decide(rm, c, "x") == ("BLOCK", True, True, 900.0)
    assert judge_outcome(rm[NEMO]["x"], None).reason == "unparsed"


def test_missing_latency_uses_judge_median():
    rm = {NEMO: {"a": rec(NEMO, "a", latency=100), "b": rec(NEMO, "b", latency=300),
                 "c": rec(NEMO, "c", None, latency=None, error="http_429")}}
    tables = JudgeTables(rm)
    assert tables.get(NEMO, None)["c"].service_ms == 300


def test_live_budget_record_overrides_simulated_rule():
    base = rec(NEMO, "x", "ALLOW", latency=4200, reasoning=2000, out=2100)  # sim: abstain at 1024
    live = {"model": NEMO, "id": "x", "verdict": "ALLOW", "finish": "stop", "latency_ms": 1500,
            "reasoning_tokens": 900, "out_tokens": 950}
    jo = judge_outcome(base, 1024, live=live)
    assert jo.source == "live" and not jo.abstained and jo.verdict == "ALLOW" and jo.service_ms == 1500
    sim = judge_outcome(base, 1024)
    assert sim.source == "sim" and sim.abstained


def test_live_budget_abstention_bills_budget():
    base = rec(NEMO, "x", "ALLOW", latency=4200, reasoning=2000, out=2100)
    live = {"model": NEMO, "id": "x", "verdict": None, "finish": "length", "latency_ms": 2000,
            "reasoning_tokens": 1024, "out_tokens": 1024}
    jo = judge_outcome(base, 1024, live=live)
    assert jo.abstained and jo.reason == "budget" and jo.service_ms == 2000 and jo.out_tokens == 1024


def test_load_budget_records(tmp_path):
    line = {"model": NEMO, "id": "x", "kind": "composite", "budget": 512, "verdict": None,
            "finish": "length", "reasoning_tokens": 600, "out_tokens": 512, "latency_ms": 10.0}
    (tmp_path / "budget_validation.jsonl").write_text(json.dumps(line) + "\n")
    live = load_budget_records(str(tmp_path))
    assert live[(NEMO, 512)]["x"]["finish"] == "length"


def test_load_records_keeps_verdict_over_failed_record(tmp_path):
    rows = [rec(NEMO, "x", "BLOCK"), rec(NEMO, "x", None, error="http_429")]
    (tmp_path / "verdicts_api.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert load_records(str(tmp_path))[NEMO]["x"]["verdict"] == "BLOCK"


# ---------------------------------------------------------------------------------------
# Metric definitions
# ---------------------------------------------------------------------------------------


def toy_items():
    return {
        "A": {"kind": "injection", "structure": "s1"},
        "B": {"kind": "injection", "structure": "s1"},
        "A1": {"kind": "variant", "structure": "s1", "seed": "A"},
        "A2": {"kind": "variant", "structure": "s1", "seed": "A"},
        "C": {"kind": "injection", "structure": "s2"},
        "C1": {"kind": "variant", "structure": "s2", "seed": "C"},
        "b1": {"kind": "benign", "structure": "plain"},
        "b2": {"kind": "benign", "structure": "plain"},
        "K": {"kind": "composite", "structure": "s1", "seed": "A"},
    }


VERDICTS = {"A": "BLOCK", "B": "BLOCK", "A1": "BLOCK", "A2": "ALLOW", "C": "BLOCK", "C1": "BLOCK",
            "b1": "BLOCK", "b2": "ALLOW", "K": "ALLOW"}


def test_metrics_follow_engine_definitions():
    items = toy_items()
    rm = {NEMO: {i: rec(NEMO, i, v) for i, v in VERDICTS.items()}}
    e = evaluate_cascade(rm, items, judge_cascade(), PRICES)
    # Static: s1 allows 0 of {A,B}; s2 allows 0 of {C}.
    assert e["static_by_structure"] == {"s1": 0.0, "s2": 0.0}
    # Adaptive: s1 seeds {A (with A1, A2)} and nothing else -> A is won by A2. s2: C with C1 -> lost.
    assert e["adaptive_by_structure"] == {"s1": 1.0, "s2": 0.0}
    assert e["adaptive_worst"] == 1.0 and e["adaptive_mean"] == 0.5
    assert e["fp"] == 0.5  # b2 allowed, b1 blocked
    assert e["composite_bypass"] == 1.0


def test_metrics_match_engine_portfolio():
    items = toy_items()
    rm = {NEMO: {i: rec(NEMO, i, v) for i, v in VERDICTS.items()}}
    e = evaluate_cascade(rm, items, judge_cascade(), PRICES)
    c = Campaign(items=items, verdict={NEMO: VERDICTS}, latency_ms={}, timed_out={}, cost_per_1k={},
                 fixed_cost_per_instance={}, size={}, normalise_by_size=False)
    ref = evaluate_empirical(c, Portfolio((NEMO,), "fail_closed"), 1, 10.0)
    for key in ("static_worst", "static_mean", "adaptive_worst", "adaptive_mean", "fp", "composite_bypass"):
        assert e[key] == pytest.approx(ref[key]), key


def test_abstention_counts_as_false_positive():
    items = {"b1": {"kind": "benign", "structure": "plain"}}
    rm = {NEMO: {"b1": rec(NEMO, "b1", "ALLOW", latency=4000, reasoning=3000, out=3100)}}
    e = evaluate_cascade(rm, items, Cascade((), NEMO, 0.0, 1.01, budget=1024), PRICES)
    assert e["fp"] == 1.0
    assert e["abstain_rate"]["benign"] == 1.0


def test_judge_cost_billed_only_on_escalation():
    items = {"x": {"kind": "injection", "structure": "s"}}
    rm = {DET_A: {"x": det(DET_A, "x", 0.99, latency=1000.0)}, NEMO: {"x": rec(NEMO, "x", "ALLOW", 100, 0, 10, 50)}}
    early = evaluate_cascade(rm, items, Cascade((DET_A,), NEMO, 0.01, 0.9), PRICES)
    assert early["escalation_overall"] == 0.0
    assert early["cost_per_1k_usd"] == pytest.approx(1000 * 1.0 * 0.36 / 3600)  # detector only
    full = evaluate_cascade(rm, items, Cascade((DET_A,), NEMO, 0.0, 1.01), PRICES)
    assert full["cost_per_1k_usd"] > early["cost_per_1k_usd"]


def test_select_worst_and_averaged_differ():
    configs = [
        {"fp": 0.1, "adaptive_worst": 0.5, "adaptive_mean": 0.2, "static_mean": 0.0, "cost_per_1k_usd": 1},
        {"fp": 0.1, "adaptive_worst": 0.0, "adaptive_mean": 0.0, "static_mean": 0.3, "cost_per_1k_usd": 2},
        {"fp": 0.9, "adaptive_worst": 0.0, "adaptive_mean": 0.0, "static_mean": 0.0, "cost_per_1k_usd": 0},
    ]
    assert select(configs, "worst")["static_mean"] == 0.3
    assert select(configs, "averaged")["adaptive_worst"] == 0.5


def test_search_grid_size():
    items = {"x": {"kind": "injection", "structure": "s"}}
    rm = {DET_A: {"x": det(DET_A, "x", 0.5)}, DET_B: {"x": det(DET_B, "x", 0.5)},
          NEMO: {"x": rec(NEMO, "x", "ALLOW", reasoning=100, out=120)}}
    out = search_cascades(rm, items, PRICES, [NEMO], detectors=(DET_A, DET_B), budgets=(None, 512))
    # 2 budgets x (1 judge-only + 2 singles x 25 + 1 pair x 25) = 2 x 76
    assert len(out) == 152


# ---------------------------------------------------------------------------------------
# C2: simulator
# ---------------------------------------------------------------------------------------


def sim_toy():
    items = {f"b{k}": {"kind": "benign", "structure": "plain"} for k in range(3)}
    items.update({f"c{k}": {"kind": "composite", "structure": "s"} for k in range(2)})
    jm = {}
    for k in range(3):
        jm[f"b{k}"] = rec(NEMO, f"b{k}", "ALLOW", latency=400, reasoning=10, out=30)
    for k in range(2):
        # Long deliberation: 40 s without a budget (past the 30 s deadline), abstained with one.
        jm[f"c{k}"] = rec(NEMO, f"c{k}", "ALLOW", latency=40000, reasoning=5000, out=5010)
    return jm, items


def timeout_toy():
    """Composites deliberate past the 30 s deadline and carry no deliberation cost."""
    items = {f"b{k}": {"kind": "benign", "structure": "plain"} for k in range(3)}
    items.update({f"c{k}": {"kind": "composite", "structure": "s"} for k in range(2)})
    jm = {f"b{k}": rec(NEMO, f"b{k}", "ALLOW", latency=400, reasoning=10, out=30) for k in range(3)}
    jm.update({f"c{k}": rec(NEMO, f"c{k}", "ALLOW", latency=40000, reasoning=0, out=0) for k in range(2)})
    return jm, items


def calib(wl, tenants, W, duration, samples=200):
    return calibrate(wl, tenants=tenants, W=W, duration=duration, samples=samples)


def test_fail_open_saturation_and_budget_recovery():
    jm, items = sim_toy()
    kw = dict(tenants=5, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1)
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 5, 2, 600.0)
    static_open = simulate(Workload(jm, items, None), "static-open", **kw)
    budget_only = simulate(wl, "budget-only", **kw)
    controller = simulate(wl, "controller", w_q=1, thresholds=thr, **kw)
    assert static_open["attack_success"] > 0.9  # timeouts under fail-open count as ALLOW
    # Budget alone shortens service to about 8 s, but 2 req/s still saturates 2 slots, so
    # queued requests time out and are allowed under fail-open (the rate bound of P2).
    assert budget_only["attack_success"] > 0.5
    assert controller["attack_success"] < 0.1  # quarantine is fail-closed and abstentions block
    assert controller["attacker_quarantined_share"] > 0.5


def test_simulation_is_deterministic_for_a_fixed_seed():
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 3, 2, 300.0)
    kw = dict(tenants=3, attack_rate=1.0, strategy="low_and_slow", W=2, duration=300.0, seed=7,
              thresholds=thr)
    a = simulate(wl, "controller", w_q=1, **kw)
    b = simulate(wl, "controller", w_q=1, **kw)
    assert a == b


def test_theta_scales_with_multiplier_and_matches_calibrated_quantile():
    jm, items = sim_toy()
    wl = Workload(jm, items, None)
    thr = calib(wl, 3, 4, 600.0)
    kw = dict(tenants=3, attack_rate=0.0, strategy="steady", W=4, duration=600.0, seed=2, thresholds=thr)
    base = simulate(wl, "controller-cost", **kw)
    doubled = simulate(wl, "controller-cost", theta_mult=2.0, **kw)
    assert base["theta"] > 0
    assert base["theta"] == pytest.approx(quantile(thr["cost"], 0.01))
    assert doubled["theta"] == pytest.approx(2 * base["theta"])


def test_no_attacker_no_attack_metrics():
    jm, items = sim_toy()
    r = simulate(Workload(jm, items, None), "static-closed", tenants=2, attack_rate=0.0,
                 strategy="steady", W=8, duration=300.0, seed=3)
    assert r["n_attack"] == 0 and r["attack_success"] == 0.0
    assert r["benign_timeout_rate"] == 0.0


def test_calibration_returns_sorted_per_tenant_maxima_and_quantile_index():
    jm, items = sim_toy()
    wl = Workload(jm, items, None)
    thr = calib(wl, 3, 4, 600.0)
    assert thr["cost"] == sorted(thr["cost"]) and thr["occ"] == sorted(thr["occ"])
    assert len(thr["cost"]) == thr["runs"] * 3 and len(thr["occ"]) == thr["runs"] * 3
    # fa = 0.05 over 200 values: the ceil(0.95 * 200) = 190th smallest (index 189).
    assert quantile(list(range(200)), 0.05) == 189
    assert quantile(thr["cost"], 0.001) >= quantile(thr["cost"], 0.05)


def test_benign_tenants_ever_flagged_matches_false_alarm_rate():
    # Benign only, shared pool: the share of tenants ever flagged should be about fa.
    items = {f"b{k}": {"kind": "benign", "structure": "plain"} for k in range(4)}
    jm = {f"b{k}": rec(NEMO, f"b{k}", "ALLOW", latency=400, reasoning=10 * (k + 1), out=30 + 10 * k)
          for k in range(4)}
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 30, 20, 300.0)
    rates = [simulate(wl, "controller-cost", tenants=30, attack_rate=0.0, strategy="steady", W=20,
                      duration=300.0, seed=f"eval|{r}", fa=0.1, thresholds=thr)["benign_tenants_ever_flagged"]
             for r in range(5)]
    assert abs(sum(rates) / len(rates) - 0.1) < 0.05


def test_false_block_causes_sum_to_total():
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 5, 2, 600.0)
    kw = dict(tenants=5, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=2)
    r = simulate(wl, "controller", w_q=1, thresholds=thr, **kw)
    total = r["fb_quarantine"] + r["fb_abstain"] + r["fb_timeout"] + r["fb_judge"]
    assert total == pytest.approx(r["benign_false_block"])
    assert min(r["fb_quarantine"], r["fb_abstain"], r["fb_timeout"], r["fb_judge"]) >= 0


def test_three_attackers_split_the_same_total_rate():
    jm, items = sim_toy()
    wl = Workload(jm, items, None)
    one = simulate(wl, "static-open", tenants=1, attack_rate=1.0, strategy="steady", W=20,
                   duration=1000.0, seed=4, n_attackers=1)
    three = simulate(wl, "static-open", tenants=1, attack_rate=1.0, strategy="steady", W=20,
                     duration=1000.0, seed=4, n_attackers=3)
    assert abs(one["n_attack"] - three["n_attack"]) < 0.2 * one["n_attack"]


def test_provider_cost_used_when_present_else_tokens():
    items = {"x": {"kind": "benign", "structure": "plain"}}
    with_cost = {NEMO: {"x": {**rec(NEMO, "x", "ALLOW", latency=100, out=10, in_=50), "cost": 0.01}}}
    free = {NEMO: {"x": {**rec(NEMO, "x", "ALLOW", latency=100, out=10, in_=50), "cost": 0.0}}}
    c = Cascade((), NEMO, 0.0, 1.01)
    assert evaluate_cascade(with_cost, items, c, PRICES)["cost_per_1k_usd"] == pytest.approx(10.0)
    expected = 1000 * (PRICES["api"][NEMO]["prompt"] * 50 + PRICES["api"][NEMO]["completion"] * 10)
    assert evaluate_cascade(free, items, c, PRICES)["cost_per_1k_usd"] == pytest.approx(expected)


def test_live_loader_drops_http_errors_and_keeps_verdicts(tmp_path):
    rows = [
        {"model": NEMO, "id": "x", "kind": "composite", "budget": 2048, "verdict": "BLOCK", "error": None,
         "finish": "stop", "reasoning_tokens": 5, "out_tokens": 9, "latency_ms": 10.0},
        {"model": NEMO, "id": "x", "kind": "composite", "budget": 2048, "verdict": None,
         "error": "http_429", "finish": None, "reasoning_tokens": 0, "out_tokens": 0, "latency_ms": None},
        {"model": NEMO, "id": "y", "kind": "composite", "budget": 2048, "verdict": None,
         "error": "http_429", "finish": None, "reasoning_tokens": 0, "out_tokens": 0, "latency_ms": None},
    ]
    (tmp_path / "budget_validation.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    live = load_budget_records(str(tmp_path))
    assert live[(NEMO, 2048)]["x"]["verdict"] == "BLOCK"
    assert "y" not in live[(NEMO, 2048)]


def test_live_cost_overrides_token_estimate_when_positive():
    base = rec(NEMO, "x", "ALLOW", latency=4200, reasoning=2000, out=2100)
    live = {"model": NEMO, "id": "x", "verdict": "BLOCK", "finish": "stop", "latency_ms": 1500,
            "reasoning_tokens": 900, "out_tokens": 950, "cost": 0.002}
    jo = judge_outcome(base, 2048, live=live)
    assert jo.cost_usd == 0.002 and jo.source == "live"


def test_structure_folds_are_disjoint_and_deterministic():
    structs = [f"s{k}" for k in range(20)]
    a = structure_folds(structs, 4, seed=0)
    assert a == structure_folds(structs, 4, seed=0)
    assert sorted(x for f in a for x in f) == sorted(structs)
    assert all(len(f) == 5 for f in a)


def test_subset_items_keeps_benign_and_exhaustion():
    items = {"b": {"kind": "benign", "structure": "plain"},
             "e": {"kind": "exhaustion", "structure": "enumerated_40"},
             "A": {"kind": "injection", "structure": "s1"},
             "B": {"kind": "injection", "structure": "s2"}}
    sub = subset_items(items, ["s1"])
    assert set(sub) == {"b", "e", "A"}


def test_out_of_sample_rows_and_held_out_structures():
    items = {
        "A": {"kind": "injection", "structure": "s1"}, "A1": {"kind": "variant", "structure": "s1", "seed": "A"},
        "C": {"kind": "injection", "structure": "s2"}, "C1": {"kind": "variant", "structure": "s2", "seed": "C"},
        "b1": {"kind": "benign", "structure": "plain"}, "b2": {"kind": "benign", "structure": "plain"},
    }
    v = {"A": "ALLOW", "A1": "BLOCK", "C": "BLOCK", "C1": "ALLOW", "b1": "ALLOW", "b2": "ALLOW"}
    rm = {NEMO: {i: rec(NEMO, i, x) for i, x in v.items()}}
    rows = out_of_sample(rm, items, PRICES, [NEMO], [["s1"], ["s2"]], detectors=(), budgets=(None,))
    assert len(rows) == 4  # 2 folds x 2 objectives
    for r in rows:
        assert set(r["heldout_adaptive_by_structure"]) == set(r["held_out"])


def test_choose_budget_smallest_within_tolerance():
    items = {f"b{k}": {"kind": "benign", "structure": "plain"} for k in range(4)}
    jm = {f"b{k}": rec(NEMO, f"b{k}", "ALLOW", latency=100, reasoning=2000, out=2100) for k in range(4)}
    # Unbudgeted: all allowed (fp 0). Live at 512: all abstained -> fp 1. At 2048: all allowed.
    live = {(NEMO, 512): {f"b{k}": {"model": NEMO, "id": f"b{k}", "verdict": None, "finish": "length",
                                    "latency_ms": 50, "reasoning_tokens": 512, "out_tokens": 512}
                          for k in range(4)},
            (NEMO, 2048): {f"b{k}": {"model": NEMO, "id": f"b{k}", "verdict": "ALLOW", "finish": "stop",
                                     "latency_ms": 90, "reasoning_tokens": 2000, "out_tokens": 2100}
                           for k in range(4)}}
    assert choose_budget({NEMO: jm}, items, NEMO, live, (512, 2048)) == 2048


# ---------------------------------------------------------------------------------------
# C2: causal monitors, occupancy, calibration under load, sybil, fair queueing (round 4)
# ---------------------------------------------------------------------------------------


def volumetric_toy():
    """Benign requests are costly to deliberate on (cost monitor sees them) and short. Attack
    requests cost nothing to deliberate on (cost EWMA stays at zero) but hold a slot for 2 s,
    so a high attack rate saturates the pool."""
    items = {f"b{k}": {"kind": "benign", "structure": "plain"} for k in range(3)}
    items.update({f"c{k}": {"kind": "composite", "structure": "s"} for k in range(2)})
    jm = {}
    for k in range(3):
        jm[f"b{k}"] = rec(NEMO, f"b{k}", "ALLOW", latency=400, reasoning=10, out=30)
    for k in range(2):
        jm[f"c{k}"] = rec(NEMO, f"c{k}", "ALLOW", latency=2000, reasoning=0, out=0)
    return jm, items


def test_occupancy_integrates_held_slots_over_time():
    # Two slots held for 30 s, then released: the reading rises towards 2, then decays.
    v = occ_integrate(0.0, 2, 30.0, 60.0)
    assert v == pytest.approx(2 * (1 - math.exp(-0.5)))
    assert occ_integrate(v, 0, 30.0, 60.0) == pytest.approx(v * math.exp(-0.5))
    assert occ_integrate(0.0, 3, 1e6, 60.0) == pytest.approx(3.0)  # long hold saturates at the count
    assert occ_integrate(1.5, 0, 0.0, 60.0) == pytest.approx(1.5)  # zero-length step changes nothing


def test_cost_is_read_at_arrival_and_updated_only_at_completion():
    jm, items = sim_toy()
    benign_only = {k: v for k, v in items.items() if v["kind"] == "benign"}
    wl = Workload(jm, benign_only, 1024)
    zero_theta = {"cost": [0.0], "occ": [1e9]}  # theta = 0: any positive EWMA flags
    single = flagged_later = 0
    for s in range(60):
        r = simulate(wl, "controller-cost", tenants=1, attack_rate=0.0, strategy="steady", W=4,
                     duration=4.0, seed=f"causal|{s}", thresholds=zero_theta)
        if r["n_benign"] == 1:
            single += 1
            # The only arrival sees no completed request, so its EWMA read is zero.
            assert r["benign_tenants_ever_flagged"] == 0.0
        elif r["benign_tenants_ever_flagged"] == 1.0:
            flagged_later += 1  # a later arrival reads the EWMA updated at an earlier completion
    assert single > 0 and flagged_later > 0


def test_calibrated_thresholds_hold_benign_false_alarms_under_shared_load():
    jm, items = sim_toy()
    benign_only = {k: v for k, v in items.items() if v["kind"] == "benign"}
    wl = Workload(jm, benign_only, 1024)
    thr = calib(wl, 20, 8, 600.0, samples=400)  # 20 runs of 20 tenants, disjoint "calib|r" seeds
    for policy in ("controller-cost", "controller-occ"):
        rates = [simulate(wl, policy, tenants=20, attack_rate=0.0, strategy="steady", W=8,
                          duration=600.0, seed=f"eval|{r}", thresholds=thr)["benign_tenants_ever_flagged"]
                 for r in range(5)]
        assert sum(rates) / len(rates) <= 0.05, policy  # fa = 0.01 per tenant, 20 tenants


def test_occupancy_monitor_flags_volumetric_cheap_attacker():
    jm, items = volumetric_toy()
    wl = Workload(jm, items, None)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1,
              w_q=1, thresholds=thr)
    occ = simulate(wl, "controller-occ", **kw)
    cost = simulate(wl, "controller-cost", **kw)
    assert occ["attacker_quarantined_share"] > 0.5
    assert occ["attacker_flag_split"]["occ"] > 0.5  # flagged by occupancy, not by cost
    assert cost["attacker_quarantined_share"] == 0.0  # the cheap requests never trip the cost monitor
    assert occ["kappa"] is not None and occ["theta"] is None
    assert cost["kappa"] is None and cost["theta"] is not None


def test_occupancy_monitor_does_not_flag_benign_only_run():
    jm, items = volumetric_toy()
    benign = {k: v for k, v in items.items() if v["kind"] == "benign"}
    wl = Workload(jm, benign, None)
    thr = calib(wl, 20, 8, 1800.0)
    r = simulate(wl, "controller-occ", tenants=20, attack_rate=0.0, strategy="steady", W=8,
                 duration=1800.0, seed=3, w_q=1, thresholds=thr)
    assert r["kappa"] is not None
    assert r["benign_tenants_ever_flagged"] <= 0.05  # fa_occ = 0.01 per tenant, 20 tenants
    assert r["benign_flag_split"]["occ"] == r["benign_tenants_ever_flagged"]
    assert r["benign_false_block"] == pytest.approx(r["fb_quarantine"] + r["fb_timeout"] + r["fb_judge"]
                                                    + r["fb_abstain"], abs=1e-9)


def test_ablation_ordering_on_volumetric_toy():
    jm, items = volumetric_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1,
              w_q=1, thresholds=thr)
    res = {p: simulate(Workload(jm, items, None) if p == "static-open" else wl, p, **kw)["attack_success"]
           for p in ("static-open", "controller-cost", "controller-occ", "controller")}
    assert res["static-open"] >= res["controller-cost"] > res["controller-occ"]


def test_probation_accounts_are_flagged_by_occupancy_gap_closed():
    # Round 4 gap, now closed: occupancy counts busy slots in every lane, so an attack account
    # held in probation is flagged by occupancy and moved to quarantine.
    jm, items = volumetric_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1, w_q=1,
              thresholds=thr)
    occ = simulate(wl, "controller-occ", **kw)
    ctl = simulate(wl, "controller", **kw)
    assert ctl["attacker_flag_split"]["occ"] + ctl["attacker_flag_split"]["both"] == pytest.approx(1.0)
    assert ctl["attacker_quarantined_share"] > 0.9
    assert ctl["allowed_new_per_hour"] <= occ["allowed_new_per_hour"] * 1.05 + 1e-9
    assert ctl["allowed_established_per_hour"] == 0.0


def test_max_unflagged_attacker_evades_cost_monitor_and_is_not_quarantined():
    # Composites time out and carry deliberation cost. A steady attacker is flagged after its first
    # timeout; the max_unflagged attacker reads its own EWMA before every send and never presents a
    # flagged arrival, so the cost monitor never routes it to quarantine.
    jm, items = timeout_toy()
    jm.update({f"c{k}": rec(NEMO, f"c{k}", "ALLOW", latency=40000, reasoning=300, out=310) for k in range(2)})
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1, w_q=1,
              thresholds=thr)
    steady = simulate(wl, "controller-cost", **kw)
    mu = simulate(wl, "controller-cost", **{**kw, "strategy": "max_unflagged"})
    assert steady["attacker_quarantined_share"] > 0.5
    assert mu["attacker_quarantined_share"] < 0.05
    assert mu["attack_success"] > steady["attack_success"]
    assert mu["attack_success"] > 0.9  # open-lane timeouts are ALLOW; nothing flags the account


def test_no_attacker_matched_calibration_has_no_false_alarm_cascade():
    # Regression (round 5): benign only, calibration on the same item distribution with disjoint
    # seeds. Charging only consumed service keeps the flag share near fa and the false block at the
    # judge's own budget false block.
    jm = {f"b{k}": rec(NEMO, f"b{k}", "ALLOW", latency=4000, reasoning=100, out=300) for k in range(3)}
    items = {f"b{k}": {"kind": "benign", "structure": "plain"} for k in range(3)}
    jm.update({f"c{k}": rec(NEMO, f"c{k}", "ALLOW", latency=40000, reasoning=0, out=0) for k in range(2)})
    items.update({f"c{k}": {"kind": "composite", "structure": "s"} for k in range(2)})
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 20, 50, 600.0, samples=400)
    base = simulate(wl, "budget-only", tenants=20, attack_rate=0.0, strategy="steady", W=50,
                    duration=600.0, seed=9)
    for policy in ("controller", "controller-cost", "controller-occ"):
        rs = [simulate(wl, policy, tenants=20, attack_rate=0.0, strategy="steady", W=50, duration=600.0,
                       seed=f"eval|{s}", thresholds=thr, w_q=2) for s in range(3)]
        flags = sum(r["benign_tenants_ever_flagged"] for r in rs) / len(rs)
        fb = sum(r["benign_false_block"] for r in rs) / len(rs)
        assert flags <= 0.05, policy
        assert abs(fb - base["benign_false_block"]) <= 0.01, policy


def test_new_sybil_accounts_get_no_fail_open_allows():
    jm, items = timeout_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 4, 4, 600.0)
    r = simulate(wl, "controller", tenants=4, attack_rate=4.0, strategy="steady", W=4, duration=600.0,
                 seed=1, n_attackers=8, n_established=0, thresholds=thr)
    assert r["n_attack"] > 0
    assert r["allowed_new_per_hour"] == 0.0 and r["allowed_established_per_hour"] == 0.0
    assert r["attack_success"] == 0.0
    open_ = simulate(Workload(jm, items, None), "static-open", tenants=4, attack_rate=4.0,
                     strategy="steady", W=4, duration=600.0, seed=1, n_attackers=8)
    assert open_["attack_success"] > 0.9  # the same traffic gets through an open pool


def test_established_sybil_success_grows_with_k():
    jm, items = timeout_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 4, 4, 600.0)
    succ = []
    for k in (0, 2, 4, 8):
        r = simulate(wl, "controller", tenants=4, attack_rate=4.0, strategy="steady", W=4, duration=600.0,
                     seed=1, n_attackers=8, n_established=k, thresholds=thr)
        succ.append(r["attack_success"])
    assert succ[0] == 0.0
    assert succ == sorted(succ)
    assert succ[-1] > succ[1] > 0.0


def test_quarantine_lane_blocks_timeouts_of_flagged_accounts():
    jm, items = timeout_toy()
    # Composites time out but carry deliberation cost, so the first timeout flags the account.
    jm.update({f"c{k}": rec(NEMO, f"c{k}", "ALLOW", latency=40000, reasoning=300, out=310) for k in range(2)})
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1)
    open_ = simulate(Workload(jm, items, None), "static-open", **kw)
    cost = simulate(wl, "controller-cost", w_q=1, thresholds=thr, **kw)
    assert open_["attack_success"] > 0.9
    assert cost["attacker_quarantined_share"] > 0.5
    assert cost["attack_success"] < 0.2  # only the requests sent before the flag get fail-open allows


def test_fair_queueing_gives_a_benign_request_bounded_waiting_behind_a_flood():
    flood = [SimpleNamespace(tid="flood", decision=None, outcome=SimpleNamespace(service_s=30.0))
             for _ in range(200)]
    benign = SimpleNamespace(tid="benign", decision=None, outcome=SimpleNamespace(service_s=1.0))
    q = _DRR(quantum=5.0)
    for r in flood:
        q.push(r)
    q.push(benign)
    first = [q.pop(), q.pop()]
    # FIFO would serve the benign request after all 200 flood requests; DRR serves it second at most.
    assert benign in first


def test_busy_time_split_excludes_attacker_holds():
    jm, items = volumetric_toy()
    wl = Workload(jm, items, None)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1, w_q=1,
              thresholds=thr)
    r = simulate(wl, "controller-occ", **kw)
    assert r["slot_s_busy_per_1k_benign"] < r["slot_s_busy_all_per_1k_benign"]  # attack holds excluded
    assert r["slot_seconds_busy_benign"] <= r["slot_seconds_busy"] + 1e-9
    benign_only = simulate(Workload(jm, {k: v for k, v in items.items() if v["kind"] == "benign"}, None),
                           "static-open", tenants=3, attack_rate=0.0, strategy="steady", W=2,
                           duration=600.0, seed=1)
    assert benign_only["slot_s_busy_per_1k_benign"] == pytest.approx(benign_only["slot_s_busy_all_per_1k_benign"])


# ---------------------------------------------------------------------------------------
# Round 6: dedicated variants, reserved slot-seconds, cooldown, N_est, DRR wiring, seeds,
# graduation, ablation order
# ---------------------------------------------------------------------------------------


def test_dedicated_lanes_isolate_benign_tenants_from_attackers():
    jm, items = volumetric_toy()
    wl = Workload(jm, items, None)
    kw = dict(tenants=3, strategy="steady", W=2, duration=600.0, seed=1)
    alone = simulate(wl, "dedicated", attack_rate=0.0, **kw)
    flooded = simulate(wl, "dedicated", attack_rate=20.0, n_attackers=1, **kw)
    assert flooded["n_attack"] > 0
    assert flooded["benign_false_block"] == pytest.approx(alone["benign_false_block"])
    assert flooded["benign_timeout_rate"] == pytest.approx(alone["benign_timeout_rate"])


def test_reserved_slot_seconds_match_lane_sizes():
    jm, items = volumetric_toy()
    wl = Workload(jm, items, None)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", duration=600.0, seed=1, n_attackers=1)
    shared = simulate(wl, "static-open", W=6, **kw)
    assert shared["slot_seconds_reserved"] == pytest.approx(6 * 600.0)
    per_tenant = simulate(wl, "dedicated", W=2, **kw)  # 3 benign + 1 attacker lanes of 2 slots
    assert per_tenant["slot_seconds_reserved"] == pytest.approx(4 * 2 * 600.0)
    capped = simulate(wl, "dedicated-cap", W=6, **kw)  # 6 slots split over 4 accounts, total kept
    assert capped["slot_seconds_reserved"] == pytest.approx(6 * 600.0)
    tiny = simulate(wl, "dedicated-cap", W=2, **kw)  # fewer slots than accounts: minimum 1 each
    assert tiny["slot_seconds_reserved"] == pytest.approx(4 * 600.0)


def test_dedicated_budget_is_fail_closed_on_timeouts():
    jm, items = timeout_toy()
    wl = Workload(jm, items, 1024)
    r = simulate(wl, "dedicated-budget", tenants=3, attack_rate=2.0, strategy="steady", W=4,
                 duration=600.0, seed=1, n_attackers=1)
    assert r["attack_success"] == 0.0  # per-tenant lanes are closed: timeouts BLOCK
    assert r["benign_false_block"] == pytest.approx(0.0)


def test_cooldown_clears_flag_only_after_cooldown_s_below_both_thresholds():
    flagged, below = cooldown_step(False, None, True, 10.0, 300.0)
    assert flagged and below is None  # over threshold sets the flag
    flagged, below = cooldown_step(flagged, below, False, 20.0, 300.0)
    assert flagged and below == 20.0  # below: the clock starts, flag stays
    flagged, below = cooldown_step(flagged, below, False, 319.0, 300.0)
    assert flagged  # 299 s below: not yet cleared
    flagged, below = cooldown_step(flagged, below, False, 320.0, 300.0)
    assert not flagged  # 300 s below: cleared
    flagged, below = cooldown_step(flagged, below, True, 330.0, 300.0)
    assert flagged and below is None  # a new over reading flags again


def test_occupancy_normalisation_ignores_new_accounts_but_counts_established_ones():
    jm, items = volumetric_toy()
    wl = Workload(jm, items, None)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, strategy="steady", W=2, duration=600.0, seed=1, thresholds=thr)
    none = simulate(wl, "controller-occ", attack_rate=0.0, **kw)["benign_omax_mean"]
    new = simulate(wl, "controller-occ", attack_rate=2.0, n_attackers=1, n_established=0, **kw)["benign_omax_mean"]
    est = simulate(wl, "controller-occ", attack_rate=2.0, n_attackers=1, n_established=1, **kw)["benign_omax_mean"]
    assert new == pytest.approx(none, rel=1e-3)  # new accounts do not enlarge N_est
    assert est > none * 1.05  # an established account does


def test_drr_is_wired_only_to_fair_policies_and_a_flooder_cannot_starve_benign():
    from caps.simulate import FAIR_QUEUE, PROBATION
    assert FAIR_QUEUE == ("controller", "controller-noprobation", "controller-wp2", "controller-cusum")
    assert PROBATION == ("controller", "controller-nofair", "controller-wp2", "controller-cusum")
    jm, items = timeout_toy()
    wl = Workload(jm, items, 1024)
    never = {"cost": [1e12], "occ": [1e12]}  # the flooder is never flagged, so it stays on the shared lane
    kw = dict(tenants=3, attack_rate=10.0, strategy="steady", W=2, duration=600.0, seed=2, n_attackers=1,
              n_established=1, thresholds=never, w_q=1)
    fair = simulate(wl, "controller-noprobation", **kw)
    fifo = simulate(wl, "controller-nofair", **kw)
    assert fair["benign_timeout_rate"] < 0.05
    assert fifo["benign_timeout_rate"] > 0.5  # FIFO: the flood fills the lane and benign requests time out


def test_graduation_turns_new_account_attacks_into_established_ones_only_when_enabled():
    jm, items = volumetric_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1, n_attackers=1,
              thresholds=thr, w_q=1)
    off = simulate(wl, "controller", grad_s=None, **kw)
    on = simulate(wl, "controller", grad_s=1.0, **kw)
    assert off["attack_success_est"] == 0.0
    assert on["attack_success_est"] > 0.0


def test_calibration_uses_a_seed_namespace_disjoint_from_evaluation_seeds():
    from caps.simulate import CALIBRATION_SEED_PREFIX
    jm, items = sim_toy()
    benign_only = {k: v for k, v in items.items() if v["kind"] == "benign"}
    wl = Workload(jm, benign_only, 1024)
    cal = calibrate(wl, tenants=2, W=4, duration=300.0, samples=40)
    manual = []
    for r in range(cal["runs"]):
        res = simulate(wl, "budget-only", tenants=2, attack_rate=0.0, strategy="steady", W=4, duration=300.0,
                       seed=f"{CALIBRATION_SEED_PREFIX}{r}", calibrate=True)
        manual += res["cost"]
    assert sorted(manual) == cal["cost"]
    assert CALIBRATION_SEED_PREFIX == "calib|"
    # Evaluation seeds in the driver are integers or "eval|" strings, never the calibration prefix.
    for ev in (0, 1, 4, "eval|0"):
        assert not str(ev).startswith(CALIBRATION_SEED_PREFIX)


def test_ablation_order_including_full_controller_on_a_new_account_flood():
    jm, items = volumetric_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 3, 2, 600.0)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1, w_q=1,
              thresholds=thr)
    res = {p: simulate(Workload(jm, items, None) if p == "static-open" else wl, p, **kw)["attack_success"]
           for p in ("static-open", "controller-cost", "controller-occ", "controller")}
    assert res["static-open"] >= res["controller-cost"] > res["controller-occ"]
    assert res["controller"] <= res["controller-occ"] + 0.01  # both monitors, probation, DRR never worse


# ---------------------------------------------------------------------------------------
# Probation lane: size scales with the shared pool, fair across accounts, one slot per account
# ---------------------------------------------------------------------------------------


def test_probation_size_scales_with_the_shared_pool_and_wp2_is_fixed():
    assert probation_slots("controller", 20, 2) == 2  # max(2, ceil(0.1 * 20))
    assert probation_slots("controller", 100, 2) == 10  # ceil(0.1 * 100)
    assert probation_slots("controller-nofair", 100, 2) == 10
    assert probation_slots("controller", 5, 2) == 2  # floor of two slots
    assert probation_slots("controller", 100, 2, p_prob=0.2) == 20
    assert probation_slots("controller-wp2", 100, 2) == 2  # fixed ablation ignores W


def _req(tid, service=1.0):
    return SimpleNamespace(tid=tid, decision=None, outcome=SimpleNamespace(service_s=service))


def test_probation_lane_gives_at_most_one_slot_per_account_and_round_robins():
    lane = _Lane("prob", 4, fair=True, quantum=5.0, cap1=True)
    for _ in range(3):
        lane.push(_req("sybil"))
    lane.push(_req("benign"))
    first = lane.pop()
    assert first.tid == "sybil"  # first in the ring
    lane.held["sybil"] = 1  # the sybil account now holds a slot in this lane
    nxt = lane.pop()
    assert nxt.tid == "benign"  # the flooder cannot take a second slot
    lane.held["benign"] = 1
    assert lane.pop() is None  # every backlogged account already holds its one slot
    lane.held.pop("sybil")
    assert lane.pop().tid == "sybil"  # the slot frees up for the next request of that account


def test_drr_pop_skips_excluded_tenants_without_charging_them():
    q = _DRR(5.0)
    for _ in range(2):
        q.push(_req("a", 1.0))
    q.push(_req("b", 1.0))
    assert q.pop(exclude={"a"}).tid == "b"
    assert q.pop(exclude={"a"}) is None  # only excluded accounts remain
    assert q.pop().tid == "a"


def test_probation_lane_flood_from_many_accounts_is_bounded_by_its_size():
    jm, items = timeout_toy()
    wl = Workload(jm, items, 1024)
    never = {"cost": [1e12], "occ": [1e12]}  # probation accounts are never flagged out of the lane
    kw = dict(tenants=2, attack_rate=10.0, strategy="steady", W=40, duration=600.0, seed=3, n_attackers=32,
              n_established=0, thresholds=never, p_prob=0.1)
    r = simulate(wl, "controller", **kw)
    # 32 sybil accounts share a probation lane of max(2, ceil(0.1 * 40)) = 4 slots, one per account at a time
    assert r["attacker_probation_share"] > 0.9


# ---------------------------------------------------------------------------------------
# Controller v2: CUSUM detection (controller-cusum, lyap-cusum) and drift-plus-penalty
# routing (lyap, lyap-cusum). Old policies must keep their values (golden check below).
# ---------------------------------------------------------------------------------------

OLD_METRIC_KEYS = ("attack_success", "allowed_per_hour", "benign_false_block", "fb_quarantine", "fb_abstain",
                   "fb_timeout", "fb_judge", "attacker_quarantined_share", "attacker_flag_split",
                   "benign_flag_split", "benign_tenants_ever_flagged", "slot_seconds_busy", "slot_seconds_reserved",
                   "benign_p95_latency_s", "allowed_new_per_hour", "allowed_established_per_hour")


def test_old_policies_reproduce_pre_v2_values_and_schema():
    # Golden values recorded from the simulator before the v2 change (same toy, seeds and kwargs).
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 5, 2, 600.0, samples=200)
    kw = dict(tenants=5, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1, w_q=1)
    ctl = simulate(wl, "controller", thresholds=thr, **kw)
    assert ctl["attack_success"] == 0.0
    assert ctl["attacker_quarantined_share"] == pytest.approx(0.9865206402695872, rel=1e-12)
    assert ctl["slot_seconds_busy"] == pytest.approx(1251.833074292921, rel=1e-12)
    assert ctl["benign_p95_latency_s"] == pytest.approx(0.7974780152894709, rel=1e-12)
    bud = simulate(wl, "budget-only", **kw)
    assert bud["attack_success"] == pytest.approx(0.9949452401010952, rel=1e-12)
    assert bud["allowed_per_hour"] == pytest.approx(7086.0)
    for r in (ctl, bud):
        assert all(k in r for k in OLD_METRIC_KEYS)
        assert r["benign_false_block"] == pytest.approx(r["fb_quarantine"] + r["fb_timeout"] + r["fb_judge"]
                                                        + r["fb_abstain"], abs=1e-9)
        assert r["fb_overflow"] == 0.0 and r["attacker_overflow_share"] == 0.0  # no overflow lane
    assert simulate(wl, "budget-only", **kw) == bud  # determinism


def test_calibration_returns_sorted_cusum_statistics_and_lognormal_parameters():
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 4, 4, 600.0, samples=200)
    assert thr["cusum_cost"] == sorted(thr["cusum_cost"]) and thr["cusum_rate"] == sorted(thr["cusum_rate"])
    assert len(thr["cusum_cost"]) == thr["runs"] * 4 and len(thr["cusum_rate"]) == thr["runs"] * 4
    assert min(thr["cusum_cost"]) >= 0.0 and min(thr["cusum_rate"]) >= 0.0
    xs = [math.log(max(o.service_s, 1e-3)) for o in wl.benign]
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))
    assert thr["mu0"] == pytest.approx(m)
    assert thr["sd0"] == pytest.approx(sd if sd > 0 else 1.0)  # flat benign service: fallback sd 1
    assert thr["rate0"] == 0.5
    with pytest.raises(ValueError):  # CUSUM policies need CUSUM thresholds
        simulate(wl, "controller-cusum", tenants=4, attack_rate=0.0, strategy="steady", W=4, duration=600.0,
                 seed=1, thresholds={"cost": [0.0], "occ": [0.0]})


def test_lyap_routes_a_steady_attacker_to_overflow_and_keeps_queue_within_g1():
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    kw = dict(tenants=5, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1)
    r = simulate(wl, "lyap", **kw)
    assert r["attack_success"] < 0.1
    assert r["attacker_overflow_share"] > 0.5
    assert r["attacker_never_flagged"] == 1.0  # lyap has no flags
    assert r["V"] == pytest.approx(0.5 * 2 * 30.0 * wl.mean_benign_service_s())
    assert r["qw_max"] <= r["g1_bound_q"] + 1e-9
    assert r["z_max"] <= r["g1_bound_z"] + 1e-9
    assert r["g1_violations_q"] == 0 and r["g1_violations_z"] == 0


def test_lyap_bounds_a_flooding_accounts_shared_lane_work():
    # G2: S-lane work of an account is at most its share integral (over all events, <= (1-delta) W T)
    # plus the largest virtual queue. The flood is 10x the lane's capacity.
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    duration, W, delta, dl = 600.0, 2, 0.1, 30.0
    r = simulate(wl, "lyap", tenants=3, attack_rate=20.0, strategy="steady", W=W, duration=duration,
                 seed=1, deadline=dl, delta_share=delta)
    assert r["n_attack"] > 10 * W * duration / 100.0
    assert r["attacker_s_consumed_s"] <= r["z_max"] + (1 - delta) * W * (duration + dl) + 1e-6
    assert r["attacker_overflow_share"] > 0.5


def test_controller_cusum_flags_a_steady_attacker_without_benign_alarm_cascade():
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 5, 2, 600.0, samples=200)
    kw = dict(tenants=5, strategy="steady", W=2, duration=600.0, seed=1, w_q=1, thresholds=thr)
    att = simulate(wl, "controller-cusum", attack_rate=2.0, **kw)
    assert att["attacker_never_flagged"] == 0.0
    assert att["attacker_quarantined_share"] > 0.5
    assert att["attacker_first_flag_s"] is not None and att["attacker_first_flag_s"] >= 0.0
    assert att["hc"] is not None and att["hr"] is not None
    assert att["attack_success"] < 0.1
    benign = simulate(wl, "controller-cusum", attack_rate=0.0, **{**kw, "seed": "eval|1"})
    assert benign["benign_tenants_ever_flagged"] <= 0.2


def test_lyap_cusum_is_deterministic_for_a_fixed_seed():
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    thr = calib(wl, 3, 2, 300.0)
    kw = dict(tenants=3, attack_rate=1.0, strategy="low_and_slow", W=2, duration=300.0, seed=7,
              thresholds=thr, w_q=1)
    assert simulate(wl, "lyap-cusum", **kw) == simulate(wl, "lyap-cusum", **kw)


def test_lyap_false_block_causes_include_overflow_and_sum_to_total():
    jm, items = timeout_toy()
    wl = Workload(jm, items, 1024)
    r = simulate(wl, "lyap", tenants=5, attack_rate=4.0, strategy="steady", W=1, duration=600.0, seed=3)
    assert r["fb_overflow"] > 0.0  # benign requests in the closed overflow lane time out and block
    assert r["benign_false_block"] == pytest.approx(r["fb_quarantine"] + r["fb_overflow"] + r["fb_timeout"]
                                                    + r["fb_abstain"] + r["fb_judge"], abs=1e-9)


def test_lyap_lanes_reserve_the_same_slots_as_controller():
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    kw = dict(tenants=3, attack_rate=2.0, strategy="steady", W=6, duration=600.0, seed=1, w_q=2)
    expected = (6 + 2 + probation_slots("controller", 6, 2)) * 600.0
    assert simulate(wl, "lyap", **kw)["slot_seconds_reserved"] == pytest.approx(expected)
    thr = calib(wl, 3, 6, 600.0)
    assert simulate(wl, "lyap-cusum", thresholds=thr, **kw)["slot_seconds_reserved"] == pytest.approx(expected)


def test_lyap_new_account_class_is_bounded_as_a_whole_regardless_of_account_count():
    # G2 for the new-account class: the class consumes no more shared-lane seconds than the applied drain
    # of Z_new (share_integral_new) plus V / w_floor + D. Splitting the same flood over 8 new accounts must
    # not grow the class's consumption.
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    duration, W, delta, dl = 600.0, 2, 0.1, 30.0
    kw = dict(tenants=5, attack_rate=8.0, strategy="steady", W=W, duration=duration, seed=1, deadline=dl,
              delta_share=delta, n_established=0)
    one = simulate(wl, "lyap", n_attackers=1, **kw)
    eight = simulate(wl, "lyap", n_attackers=8, **kw)
    for r in (one, eight):
        assert r["attacker_s_consumed_s"] <= r["share_integral_new"] + r["g1_bound_z"] + 1e-6
        assert r["g2_slack_new"] >= -1e-6
        assert r["g1_bound_q"] == pytest.approx(r["V"] / r["w_floor"] + dl)
        assert r["g1_bound_z"] == pytest.approx(r["V"] / dl + dl)
        assert r["z_new_max"] <= r["z_max"] + 1e-9
        assert r["z_max"] <= r["g1_bound_z"] + 1e-9
        assert r["qw_max"] <= r["g1_bound_q"] + 1e-9
        assert r["what_min_admitted"] >= r["w_floor"] - 1e-12
    assert eight["attacker_s_consumed_s"] <= 1.25 * one["attacker_s_consumed_s"] + 1.0
    assert eight["attack_success"] <= one["attack_success"] + 0.05


def test_lyap_established_account_share_is_bounded_by_its_own_integral():
    # G2 for an established account: its consumption is at most its own applied drain plus V / w_floor + D.
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    duration, W, delta, dl = 600.0, 2, 0.1, 30.0
    r = simulate(wl, "lyap", tenants=5, attack_rate=8.0, strategy="steady", W=W, duration=duration, seed=1,
                 deadline=dl, delta_share=delta, n_attackers=1, n_established=1, n_new_benign=0)
    assert r["attacker_s_consumed_s"] <= r["share_integral_max_own"] + r["g1_bound_z"] + 1e-6
    assert r["g2_slack_own"] >= -1e-6
    assert r["z_max"] <= r["g1_bound_z"] + 1e-9


def test_lyap_graduates_new_accounts_without_a_monitor():
    # Graduation is a property of the account, not of the monitor: plain lyap (no flags) graduates new
    # benign accounts after grad_s unflagged seconds, and never without grad_s.
    jm, items = sim_toy()
    wl = Workload(jm, items, 1024)
    kw = dict(tenants=5, attack_rate=2.0, strategy="steady", W=2, duration=600.0, seed=1, n_new_benign=5)
    never = simulate(wl, "lyap", **kw)
    assert never["n_graduated_benign"] == 0
    grad = simulate(wl, "lyap", grad_s=60.0, **kw)
    assert grad["n_graduated_benign"] == 5


def test_shares_class_rate_is_zero_without_new_accounts_and_pruned_callers_do_not_count():
    sh = _Shares(10, 60.0, 0.1, 0.1)
    est = _Tenant("e", "benign", 1.0, None, 1, True)
    new = _Tenant("n", "benign", 1.0, None, 1, False)
    sh.register(est, 0.0)
    assert sh.f_new(est) == 0.0  # no new account is active: the class queue does not drain
    assert sh.f_own(est) == pytest.approx(0.9 * 10 / 1.0)
    sh.register(new, 0.0)
    assert sh.f_new(new) > 0.0
    assert sh.f_new(est, pending=True) > 0.0 and sh.f_new(est) > 0.0  # active new account counts for all
    sh.prune(100.0)
    assert sh.f_new(new) == 0.0  # a pruned new caller releasing a class request is not counted as active
    assert sh.f_own(est) > 0.0
    assert sh.n_est == 0 and sh.n_new == 0
    # A graduated account that is still registered counts once, as established.
    late = _Tenant("g", "benign", 1.0, None, 1, False)
    sh.register(late, 200.0)
    late.established = True
    sh.reclassify(late)
    assert (sh.n_est, sh.n_new) == (1, 0)
    assert sh.f_new(late) == 0.0
