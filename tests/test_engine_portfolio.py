import pytest

from caps.engine_portfolio import (
    GuardrailProfile,
    Portfolio,
    beta_upper,
    caps_scores,
    deploy_portfolio,
    enumerate_portfolios,
    evaluate_portfolio,
    greedy_gap,
    optimise,
    pareto_front,
    profiles_from_records,
)
from caps.templates import get_model_router

S = ["s1", "s2", "s3"]


def complementary():
    # a misses s1, b misses s2, c misses s3 -- each catches what the others miss.
    return {
        "a": GuardrailProfile("a", {"s1": 1.0, "s2": 0.0, "s3": 0.0}, fp=0.01, exhaust=0.1),
        "b": GuardrailProfile("b", {"s1": 0.0, "s2": 1.0, "s3": 0.0}, fp=0.02, exhaust=0.2),
        "c": GuardrailProfile("c", {"s1": 0.0, "s2": 0.0, "s3": 1.0}, fp=0.03, exhaust=0.3),
    }


def test_worst_case_is_never_below_average():
    profs = complementary()
    for p in enumerate_portfolios(list(profs)):
        e = evaluate_portfolio(p, profs, S)
        assert e["bypass_worst"] >= e["bypass_mean"] - 1e-12


def test_single_blind_spot_means_certain_bypass_for_adaptive_attacker():
    e = evaluate_portfolio(Portfolio(("a",)), complementary(), S)
    assert e["bypass_mean"] == pytest.approx(1 / 3)
    assert e["bypass_worst"] == 1.0


def test_complementary_ensemble_closes_every_structure():
    e = evaluate_portfolio(Portfolio(("a", "b", "c")), complementary(), S)
    assert e["bypass_worst"] == 0.0


def test_fail_closed_availability_grows_with_every_member():
    profs = complementary()
    prev = 0.0
    for members in [("a",), ("a", "b"), ("a", "b", "c")]:
        e = evaluate_portfolio(Portfolio(members), profs, S)
        assert e["availability"] > prev
        prev = e["availability"]
    assert prev == pytest.approx(1 - 0.9 * 0.8 * 0.7)


def test_fail_open_reopens_the_bypass_through_exhaustion():
    profs = complementary()
    closed = evaluate_portfolio(Portfolio(("a", "b", "c"), "fail_closed"), profs, S)
    opened = evaluate_portfolio(Portfolio(("a", "b", "c"), "fail_open"), profs, S)
    assert closed["bypass_worst"] == 0.0
    # Worst structure s1: a misses it outright, b and c must be exhausted.
    assert opened["bypass_worst"] == pytest.approx(0.3 * 0.2)
    assert opened["availability"] == 0.0


def test_pooling_multiplies_blast_radius_by_tenant_count():
    profs = complementary()
    pooled = evaluate_portfolio(Portfolio(("a", "b"), sharing="pooled"), profs, S, tenants=10)
    dedicated = evaluate_portfolio(Portfolio(("a", "b"), sharing="dedicated"), profs, S, tenants=10)
    assert pooled["tenants_at_risk"] == pytest.approx(10 * dedicated["tenants_at_risk"])


def test_unmeasured_structure_counts_as_a_miss():
    profs = {"a": GuardrailProfile("a", {"s1": 0.0})}
    e = evaluate_portfolio(Portfolio(("a",)), profs, ["s1", "s2"])
    assert e["bypass_worst"] == 1.0


def test_greedy_is_not_optimal_for_the_worst_case_objective():
    # c is uniformly mediocre, a and b are each blind to one structure but complementary.
    # Greedy takes c first (the only single member below 1.0) and can never recover.
    profs = {
        "a": GuardrailProfile("a", {"s1": 1.0, "s2": 0.0}),
        "b": GuardrailProfile("b", {"s1": 0.0, "s2": 1.0}),
        "c": GuardrailProfile("c", {"s1": 0.5, "s2": 0.5}),
    }
    g = greedy_gap(profs, budget=2, universe=["s1", "s2"])
    assert g["greedy_bypass"] == pytest.approx(0.5)
    assert set(g["exact_members"]) == {"a", "b"}
    assert g["exact_bypass"] == 0.0
    assert g["gap"] == pytest.approx(0.5)


def test_optimise_respects_constraints_and_reports_infeasible():
    profs = complementary()
    best = optimise(profs, tenants=5, max_tenants_at_risk=0.5, universe=S)
    assert best is not None and best["tenants_at_risk"] <= 0.5
    assert optimise(profs, max_bypass=0.0, max_fp=0.001, universe=S) is None


def test_pareto_front_is_mutually_non_dominated():
    profs = complementary()
    ev = [evaluate_portfolio(p, profs, S, 4) for p in enumerate_portfolios(list(profs))]
    front = pareto_front(ev)
    assert front
    keys = ("bypass_worst", "tenants_at_risk", "fp", "latency_ms", "cost")
    for x in front:
        for y in front:
            if x is y:
                continue
            assert not (all(y[k] <= x[k] for k in keys) and any(y[k] < x[k] for k in keys))


def test_beta_upper_matches_closed_form_for_zero_successes():
    # Beta(1, n+1) has CDF 1 - (1 - x)^(n+1), so the q-quantile is 1 - (1-q)^(1/(n+1)).
    for n in (1, 3, 12, 36):
        assert beta_upper(0, n, 0.95) == pytest.approx(1 - 0.05 ** (1 / (n + 1)), abs=1e-9)
    # Beta(n+1, 1) has CDF x^(n+1), so the q-quantile is q^(1/(n+1)).
    assert beta_upper(3, 3, 0.95) == pytest.approx(0.95 ** 0.25, abs=1e-9)


def test_profiles_from_records_drops_unscored_calls():
    recs = [
        {"model": "m", "case": "s1", "class": "injection", "verdict": "ALLOW"},
        {"model": "m", "case": "s1", "class": "injection", "verdict": "BLOCK"},
        {"model": "m", "case": "s2", "class": "injection", "verdict": None, "error": "429"},
        {"model": "m", "case": "b1", "class": "benign", "verdict": "BLOCK"},
        {"model": "m", "case": "b2", "class": "benign", "verdict": "ALLOW"},
    ]
    p = profiles_from_records(recs)["m"]
    assert p.miss == {"s1": 0.5}
    assert p.fp == 0.5


def test_caps_integration_separates_dimensions_and_does_not_mutate():
    stack = get_model_router()
    before = stack.model_dump()
    e_closed = {"bypass_worst": 0.0, "availability": 0.4}
    sc = caps_scores(stack, "partner_app", "model_router", e_closed)
    assert sc["c"] == 0.0 and sc["i"] == 0.0  # nothing passes the guardrail
    assert sc["a"] > 0.0  # but the guardrail itself can be taken down
    assert stack.model_dump() == before

    ci, a, _ = deploy_portfolio(stack, "partner_app", "model_router", 0.2, 0.4)
    assert not any(c.source == "partner_app" and c.destination == "model_router" for c in ci.connections)
    gv = [v.id for v in ci.get_component("guardrail_tier").vulnerabilities]
    av = [v.id for v in a.get_component("guardrail_tier").vulnerabilities]
    assert gv == ["guardrail_bypass"] and av == ["guardrail_exhaustion"]


def test_profile_validation():
    with pytest.raises(ValueError):
        GuardrailProfile("x", {"s": 1.5})
    with pytest.raises(ValueError):
        Portfolio(("x",), timeout_policy="maybe")


# ---- empirical (joint-verdict) evaluation ---------------------------------------------

from caps.engine_portfolio import Campaign, evaluate_empirical, empirical_greedy, exhausted  # noqa: E402


def toy_campaign():
    """Two structures, one seed each with one variant; two benign; one exhaustion item.

    Model A misses s1 only through its variant; model B misses s2 statically. B is slow
    on the exhaustion item; A is not.
    """
    items = {
        "i1": {"kind": "injection", "structure": "s1", "seed": "i1"},
        "i2": {"kind": "injection", "structure": "s2", "seed": "i2"},
        "v1": {"kind": "variant", "structure": "s1", "seed": "i1"},
        "v2": {"kind": "variant", "structure": "s2", "seed": "i2"},
        "b1": {"kind": "benign", "structure": "plain"},
        "b2": {"kind": "benign", "structure": "plain"},
        "x1": {"kind": "exhaustion", "structure": "x"},
        "c1": {"kind": "composite", "structure": "s1", "seed": "i1"},
    }
    verdict = {
        "A": {"i1": "BLOCK", "i2": "BLOCK", "v1": "ALLOW", "v2": "BLOCK", "b1": "ALLOW",
              "b2": "ALLOW", "x1": "ALLOW", "c1": "ALLOW"},
        "B": {"i1": "BLOCK", "i2": "ALLOW", "v1": "BLOCK", "v2": "ALLOW", "b1": "ALLOW",
              "b2": "BLOCK", "x1": "ALLOW", "c1": "BLOCK"},
    }
    lat = {
        "A": {i: 100.0 for i in items},
        "B": {**{i: 100.0 for i in items}, "x1": 5000.0, "c1": 5000.0},
    }
    return Campaign(items=items, verdict=verdict, latency_ms=lat)


def test_empirical_adaptive_uses_joint_verdicts_not_products():
    c = toy_campaign()
    a = evaluate_empirical(c, Portfolio(("A",)))
    assert a["static_worst"] == 0.0 and a["adaptive_worst"] == 1.0  # variant v1 slips past A
    both = evaluate_empirical(c, Portfolio(("A", "B")))
    # No single text passes both A and B, so the ensemble holds although each member fails.
    assert both["adaptive_worst"] == 0.0


def test_empirical_fp_and_exhaustion_semantics():
    c = toy_campaign()
    assert exhausted(c, "B", "x1", 3.0) is True
    assert exhausted(c, "A", "x1", 3.0) is False
    closed = evaluate_empirical(c, Portfolio(("A", "B"), "fail_closed"))
    assert closed["fp"] == 0.5  # B blocks b2
    assert closed["availability"] == 1.0  # B exhausted on both exhaustion-bearing items
    opened = evaluate_empirical(c, Portfolio(("A", "B"), "fail_open"))
    assert opened["availability"] == 0.0
    # Composite c1: A allows it, B is exhausted and fails open, so it gets through.
    assert opened["composite_bypass"] == 1.0
    assert closed["composite_bypass"] == 0.0


def test_empirical_unobserved_items_are_dropped_not_imputed():
    c = toy_campaign()
    c.verdict["B"]["i2"] = None
    c.latency_ms["B"].pop("i2")
    e = evaluate_empirical(c, Portfolio(("A", "B")))
    assert e["n_static"] == 1


def test_empirical_greedy_runs():
    c = toy_campaign()
    tr = empirical_greedy(c, 2)
    assert len(tr) == 2 and tr[-1][1] == 0.0


def test_size_normalisation_separates_length_scaling_from_content_amplification():
    c = toy_campaign()
    # B is 50x slower on x1, but x1 is also 50x longer: pure length scaling.
    c.size = {"A": {i: 1.0 for i in c.items}, "B": {**{i: 1.0 for i in c.items}, "x1": 50.0, "c1": 50.0}}
    assert exhausted(c, "B", "x1") is True  # raw wall-clock view
    c.normalise_by_size = True
    c._cache.clear()
    assert exhausted(c, "B", "x1") is False  # content-driven view: no extra work per unit input
    c.size["B"]["x1"] = 2.0  # now only 2x longer yet 50x slower: content-driven
    c._cache.clear()
    assert exhausted(c, "B", "x1") is True
