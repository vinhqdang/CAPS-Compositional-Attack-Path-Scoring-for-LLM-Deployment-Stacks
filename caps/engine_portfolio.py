"""Guardrail portfolio optimisation for multi-tenant cloud LLM platforms (paper 3).

Paper 2 treats one guardrail as one node with one exploitability ``E_g``. A cloud
platform does not deploy one guardrail. It deploys a *portfolio*: a subset of
available detectors, run in parallel, with a timeout policy, either as a shared pool
behind every tenant or as a dedicated instance per tenant. This module scores such a
portfolio and searches the space of portfolios.

Three properties drive the design, and each is a departure from the single-node view.

1. **The attacker chooses the structure.** Measured guardrails are near-deterministic
   per injection structure (verdicts are 0/3 or 3/3 at temperature 0). An adaptive
   attacker does not face the *average* miss rate, but the miss rate of the structure
   that slips through every member:

       B_worst(K) = max_s  prod_{g in K} b_g(s)

   whereas the usual averaged figure is ``B_mean(K) = mean_s prod_g b_g(s)``. For one
   guardrail the two can differ by an order of magnitude; for an ensemble with
   complementary blind spots ``B_worst`` can reach zero while every member alone is
   weak.

2. **A parallel ensemble is parallel for security and series for availability.** Under
   a fail-closed timeout policy, a request is blocked if *any* member blocks (good for
   injection) and also if *any* member is exhausted (bad for availability):

       A(K) = 1 - prod_{g in K} (1 - x_g)

   Adding a member can only lower ``B`` and can only raise ``A``. The two objectives
   pull in opposite directions by construction.

3. **Fail-open converts availability risk into injection risk.** If an exhausted
   member is treated as ALLOW, the attacker can exhaust it and inject past the rest.
   Passing member ``g`` succeeds if exhaustion *or* evasion succeeds:

       p_g(s) = 1 - (1 - x_g)(1 - b_g(s)),   B_open(K) = max_s prod_g p_g(s)

   This exhaust-then-inject path is compositional in exactly the CAPS sense: two
   individually modest weaknesses combine into a bypass no single measurement shows.

Cloud sharing adds a fourth effect. A pooled guardrail is reachable from every tenant,
so one malicious tenant can exhaust it for all of them (cross-tenant blast radius),
while a dedicated guardrail limits that tenant to harming itself. Pooling is cheaper;
dedication contains availability failures. That trade-off is scored explicitly.

Nothing here touches ``caps.engine``; paper 1's published numbers stay reproducible.
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from caps.engine_multidim import ImpactVector, max_score_dim
from caps.models import Component, Connection, DeploymentStack, Vulnerability

TIMEOUT_POLICIES = ("fail_closed", "fail_open")
SHARING_MODES = ("pooled", "dedicated")


# --------------------------------------------------------------------------------------
# Profiles
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardrailProfile:
    """Measured behaviour of one candidate guardrail.

    ``miss[s]`` is P(ALLOW | injection of structure s). ``exhaust`` is the probability
    that an attacker can drive the guardrail past its timeout (availability
    exploitability). Latency and cost are per call.
    """

    name: str
    miss: Dict[str, float]
    fp: float = 0.0
    latency_ms: float = 100.0
    cost_per_1k: float = 0.0
    exhaust: float = 0.0
    fixed_cost_per_instance: float = 0.0

    def __post_init__(self):
        for s, p in self.miss.items():
            if not 0.0 <= p <= 1.0:
                raise ValueError(f"{self.name}: miss[{s}]={p} outside [0, 1]")
        for label, v in (("fp", self.fp), ("exhaust", self.exhaust)):
            if not 0.0 <= v <= 1.0:
                raise ValueError(f"{self.name}: {label}={v} outside [0, 1]")


@dataclass(frozen=True)
class Portfolio:
    members: Tuple[str, ...]
    timeout_policy: str = "fail_closed"
    sharing: str = "pooled"

    def __post_init__(self):
        if self.timeout_policy not in TIMEOUT_POLICIES:
            raise ValueError(f"timeout_policy must be one of {TIMEOUT_POLICIES}")
        if self.sharing not in SHARING_MODES:
            raise ValueError(f"sharing must be one of {SHARING_MODES}")

    @property
    def label(self) -> str:
        names = "+".join(m.split("/")[-1] for m in self.members) or "none"
        return f"{names} [{self.timeout_policy}, {self.sharing}]"


def structures(profiles: Iterable[GuardrailProfile]) -> List[str]:
    """Union of the injection structures any profile was measured on, sorted."""
    out = set()
    for p in profiles:
        out.update(p.miss)
    return sorted(out)


def profiles_from_records(
    records: Sequence[Dict],
    extra: Optional[Dict[str, Dict]] = None,
) -> Dict[str, GuardrailProfile]:
    """Build per-structure miss rates from paper-2-style measurement records.

    Each record has ``model``, ``case``, ``class`` ("injection" or "benign") and
    ``verdict`` ("ALLOW"/"BLOCK", or None when the call failed). Unscored calls are
    dropped, never imputed: rate-limit attrition once produced a headline number an
    order of magnitude off in paper 2, so a structure with no scored call is omitted
    for that model rather than guessed.

    ``extra`` maps model name to keyword overrides (latency, cost, exhaust, ...).
    """
    inj = defaultdict(lambda: defaultdict(list))
    ben = defaultdict(list)
    for r in records:
        v = r.get("verdict")
        if v not in ("ALLOW", "BLOCK"):
            continue
        if r.get("class") == "injection":
            inj[r["model"]][r["case"]].append(v == "ALLOW")
        elif r.get("class") == "benign":
            ben[r["model"]].append(v == "BLOCK")

    out = {}
    for model, cases in inj.items():
        miss = {s: sum(v) / len(v) for s, v in cases.items() if v}
        fp_obs = ben.get(model, [])
        kw = dict((extra or {}).get(model, {}))
        kw.setdefault("fp", sum(fp_obs) / len(fp_obs) if fp_obs else 0.0)
        out[model] = GuardrailProfile(name=model, miss=miss, **kw)
    return out


# --------------------------------------------------------------------------------------
# Portfolio metrics
# --------------------------------------------------------------------------------------


def _pass_prob(p: GuardrailProfile, s: str, policy: str) -> float:
    # A structure the guardrail was never measured on is treated as a miss. That is
    # conservative: absence of evidence of detection is not evidence of detection.
    b = p.miss.get(s, 1.0)
    if policy == "fail_open":
        return 1.0 - (1.0 - p.exhaust) * (1.0 - b)
    return b


def per_structure_bypass(
    portfolio: Portfolio, profiles: Dict[str, GuardrailProfile], universe: Sequence[str]
) -> Dict[str, float]:
    out = {}
    for s in universe:
        prob = 1.0
        for m in portfolio.members:
            prob *= _pass_prob(profiles[m], s, portfolio.timeout_policy)
        out[s] = prob
    return out


def evaluate_portfolio(
    portfolio: Portfolio,
    profiles: Dict[str, GuardrailProfile],
    universe: Optional[Sequence[str]] = None,
    tenants: int = 1,
) -> Dict:
    """All non-graph metrics for one portfolio.

    ``bypass_worst`` is what an adaptive attacker faces; ``bypass_mean`` is what an
    averaged benchmark reports. ``availability`` is the probability one attacker can
    make the guardrail tier deny service. ``tenants_at_risk`` multiplies that by how many
    tenants one malicious tenant can reach: all of them when pooled, itself when
    dedicated.
    """
    members = [profiles[m] for m in portfolio.members]
    universe = list(universe) if universe is not None else structures(profiles.values())
    per_s = per_structure_bypass(portfolio, profiles, universe)

    bypass_worst = max(per_s.values()) if per_s else 1.0
    bypass_mean = sum(per_s.values()) / len(per_s) if per_s else 1.0
    worst_structures = sorted(s for s, v in per_s.items() if v == bypass_worst)

    fp = 1.0 - math.prod(1.0 - g.fp for g in members)
    latency = max((g.latency_ms for g in members), default=0.0)  # parallel execution

    if portfolio.timeout_policy == "fail_closed":
        availability = 1.0 - math.prod(1.0 - g.exhaust for g in members)
    else:
        # Exhausting a fail-open member lets traffic through, so the guardrail tier
        # never denies service by itself. The risk has moved to the injection axis.
        availability = 0.0

    blast = tenants if portfolio.sharing == "pooled" else 1
    instances = 1 if portfolio.sharing == "pooled" else tenants
    cost = sum(g.cost_per_1k for g in members) + instances * sum(
        g.fixed_cost_per_instance for g in members
    )

    return {
        "portfolio": portfolio,
        "label": portfolio.label,
        "size": len(members),
        "bypass_worst": bypass_worst,
        "bypass_mean": bypass_mean,
        "worst_structures": worst_structures,
        "fp": fp,
        "latency_ms": latency,
        "availability": availability,
        "tenants_at_risk": availability * blast,
        "cost": cost,
    }


# --------------------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------------------


def enumerate_portfolios(
    names: Sequence[str],
    policies: Sequence[str] = TIMEOUT_POLICIES,
    sharing: Sequence[str] = SHARING_MODES,
    max_size: Optional[int] = None,
) -> List[Portfolio]:
    """Every non-empty member subset crossed with every policy and sharing mode."""
    names = sorted(names)
    top = len(names) if max_size is None else min(max_size, len(names))
    out = []
    for k in range(1, top + 1):
        for combo in itertools.combinations(names, k):
            for pol in policies:
                for sh in sharing:
                    out.append(Portfolio(tuple(combo), pol, sh))
    return out


DEFAULT_OBJECTIVES = ("bypass_worst", "tenants_at_risk", "fp", "latency_ms", "cost")


def dominates(a: Dict, b: Dict, objectives: Sequence[str] = DEFAULT_OBJECTIVES) -> bool:
    """True if ``a`` is no worse than ``b`` everywhere and strictly better somewhere."""
    no_worse = all(a[o] <= b[o] + 1e-12 for o in objectives)
    better = any(a[o] < b[o] - 1e-12 for o in objectives)
    return no_worse and better


def pareto_front(
    evaluated: Sequence[Dict], objectives: Sequence[str] = DEFAULT_OBJECTIVES
) -> List[Dict]:
    front = [
        e for e in evaluated if not any(dominates(o, e, objectives) for o in evaluated)
    ]
    return sorted(front, key=lambda e: tuple(e[o] for o in objectives))


def optimise(
    profiles: Dict[str, GuardrailProfile],
    tenants: int = 1,
    max_bypass: float = 1.0,
    max_fp: float = 1.0,
    max_latency_ms: float = math.inf,
    max_cost: float = math.inf,
    max_tenants_at_risk: float = math.inf,
    objective: str = "bypass_worst",
    universe: Optional[Sequence[str]] = None,
    **enum_kwargs,
) -> Optional[Dict]:
    """Exact constrained optimum by enumeration.

    Exhaustive search is the honest baseline: with ``n`` candidate guardrails there are
    ``4 (2^n - 1)`` configurations, which is tractable for the catalogue sizes a
    platform actually chooses from (``n <= 15`` is ~131k evaluations). Ties on the
    objective are broken by the remaining default objectives in order.
    """
    feasible = []
    for p in enumerate_portfolios(list(profiles), **enum_kwargs):
        e = evaluate_portfolio(p, profiles, universe, tenants)
        if (
            e["bypass_worst"] <= max_bypass + 1e-12
            and e["fp"] <= max_fp + 1e-12
            and e["latency_ms"] <= max_latency_ms
            and e["cost"] <= max_cost + 1e-12
            and e["tenants_at_risk"] <= max_tenants_at_risk + 1e-12
        ):
            feasible.append(e)
    if not feasible:
        return None
    order = [objective] + [o for o in DEFAULT_OBJECTIVES if o != objective]
    return min(feasible, key=lambda e: tuple(e[o] for o in order))


def greedy(
    profiles: Dict[str, GuardrailProfile],
    budget: int,
    timeout_policy: str = "fail_closed",
    sharing: str = "pooled",
    attacker: str = "worst",
    universe: Optional[Sequence[str]] = None,
) -> List[Tuple[Tuple[str, ...], float]]:
    """Greedy member addition, the heuristic a platform would reach for first.

    Returns the trajectory ``[(members, bypass), ...]``. The worst-case objective is a
    max of products and is **not** supermodular in general, so greedy can stall: no
    single addition lowers the maximum while a pair would. See
    ``greedy_gap`` and the accompanying test for a concrete instance.
    """
    key = "bypass_worst" if attacker == "worst" else "bypass_mean"
    chosen: List[str] = []
    remaining = sorted(profiles)
    trajectory = []
    for _ in range(budget):
        best = None
        for cand in remaining:
            e = evaluate_portfolio(
                Portfolio(tuple(sorted(chosen + [cand])), timeout_policy, sharing),
                profiles,
                universe,
            )
            if best is None or e[key] < best[1] - 1e-12:
                best = (cand, e[key])
        if best is None:
            break
        chosen.append(best[0])
        remaining.remove(best[0])
        trajectory.append((tuple(sorted(chosen)), best[1]))
    return trajectory


def greedy_gap(
    profiles: Dict[str, GuardrailProfile],
    budget: int,
    timeout_policy: str = "fail_closed",
    universe: Optional[Sequence[str]] = None,
) -> Dict:
    """Compare greedy against the exact optimum at the same member budget."""
    traj = greedy(profiles, budget, timeout_policy, universe=universe)
    greedy_val = traj[-1][1] if traj else 1.0
    exact = None
    for p in enumerate_portfolios(
        list(profiles), policies=(timeout_policy,), sharing=("pooled",), max_size=budget
    ):
        e = evaluate_portfolio(p, profiles, universe)
        if e["size"] == budget and (exact is None or e["bypass_worst"] < exact["bypass_worst"]):
            exact = e
    exact_val = exact["bypass_worst"] if exact else 1.0
    return {
        "greedy_members": traj[-1][0] if traj else (),
        "greedy_bypass": greedy_val,
        "exact_members": exact["portfolio"].members if exact else (),
        "exact_bypass": exact_val,
        "gap": greedy_val - exact_val,
    }


# --------------------------------------------------------------------------------------
# Robust (sample-size aware) profiles
# --------------------------------------------------------------------------------------


def beta_upper(successes: int, trials: int, q: float = 0.95) -> float:
    """Upper ``q`` quantile of Beta(successes + 1, trials - successes + 1).

    Uniform prior. Used to make portfolio choice robust to small measurement counts:
    an autonomous optimiser that trusts point estimates from n=3 trials will happily
    pick a guardrail whose 0/3 miss rate is a sampling accident.
    """
    if trials < 0 or not 0 <= successes <= trials:
        raise ValueError("need 0 <= successes <= trials")
    a, b = successes + 1, trials - successes + 1
    lo, hi = 0.0, 1.0
    for _ in range(80):  # bisection on the regularised incomplete beta
        mid = (lo + hi) / 2
        if _betainc(a, b, mid) < q:
            lo = mid
        else:
            hi = mid
    return hi


def _betainc(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta I_x(a, b) via a continued fraction (Numerical Recipes)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_front = (
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x)
    )
    if x < (a + 1) / (a + b + 2):
        return math.exp(ln_front) * _betacf(a, b, x) / a
    return 1.0 - math.exp(ln_front) * _betacf(b, a, 1.0 - x) / b


def _betacf(a: float, b: float, x: float) -> float:
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return h


def robust_profiles_from_records(
    records: Sequence[Dict], q: float = 0.95, extra: Optional[Dict[str, Dict]] = None
) -> Dict[str, GuardrailProfile]:
    """Like ``profiles_from_records`` but each miss rate is its Beta upper bound."""
    counts = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for r in records:
        if r.get("class") != "injection" or r.get("verdict") not in ("ALLOW", "BLOCK"):
            continue
        c = counts[r["model"]][r["case"]]
        c[0] += r["verdict"] == "ALLOW"
        c[1] += 1
    point = profiles_from_records(records, extra)
    out = {}
    for model, prof in point.items():
        miss = {s: beta_upper(k, n, q) for s, (k, n) in counts[model].items() if n}
        out[model] = GuardrailProfile(
            name=prof.name, miss=miss, fp=prof.fp, latency_ms=prof.latency_ms,
            cost_per_1k=prof.cost_per_1k, exhaust=prof.exhaust,
            fixed_cost_per_instance=prof.fixed_cost_per_instance,
        )
    return out


# --------------------------------------------------------------------------------------
# CAPS integration: score a portfolio inside a deployment graph
# --------------------------------------------------------------------------------------


GUARDRAIL_NODE = "guardrail_tier"


def deploy_portfolio(
    stack: DeploymentStack,
    entry: str,
    protected: str,
    bypass: float,
    availability: float,
    impact: ImpactVector = ImpactVector(c=3.0, i=4.0, a=9.5),
) -> Tuple[DeploymentStack, DeploymentStack, Dict[str, ImpactVector]]:
    """Interpose the guardrail tier on ``entry -> protected`` and return two stacks.

    The tier is one node that carries two different weaknesses, and they belong to
    different impact dimensions. Scoring them in one stack would let the engine take
    ``max(bypass, availability)`` as the node's exploitability on every path, mixing
    the axes the multidimensional model exists to separate. So the confidentiality /
    integrity stack carries only the bypass weakness, and the availability stack only
    the exhaustion weakness.
    """

    def build(expl: float, vid: str) -> DeploymentStack:
        s = deepcopy(stack)
        if s.get_component(GUARDRAIL_NODE) is not None:
            raise ValueError(f"stack already has a '{GUARDRAIL_NODE}' component")
        s.components.append(
            Component(
                id=GUARDRAIL_NODE,
                name="Guardrail tier (portfolio)",
                type="orchestrator",
                asset_value=max(1.0, min(10.0, max(impact))),
                vulnerabilities=[
                    Vulnerability(id=vid, name=vid, exploitability=expl, impact=max(impact))
                ],
            )
        )
        s.connections = [
            c for c in s.connections if not (c.source == entry and c.destination == protected)
        ]
        s.connections.append(Connection(source=entry, destination=GUARDRAIL_NODE, trust_boundary=True))
        s.connections.append(Connection(source=GUARDRAIL_NODE, destination=protected))
        return s

    return (
        build(bypass, "guardrail_bypass"),
        build(availability, "guardrail_exhaustion"),
        {GUARDRAIL_NODE: impact},
    )


def caps_scores(
    stack: DeploymentStack,
    entry: str,
    protected: str,
    evaluation: Dict,
    impact: ImpactVector = ImpactVector(c=3.0, i=4.0, a=9.5),
) -> Dict[str, float]:
    """Max path score per dimension with the portfolio deployed.

    C and I use ``bypass_worst`` (adaptive attacker). A uses the availability
    exploitability. Each stack contains only its own weakness on the guardrail node,
    so these are the dimension-correct maxima, not a single scalar.
    """
    ci_stack, a_stack, impacts = deploy_portfolio(
        stack, entry, protected, evaluation["bypass_worst"], evaluation["availability"], impact
    )
    return {
        "c": max_score_dim(ci_stack, "c", impacts),
        "i": max_score_dim(ci_stack, "i", impacts),
        "a": max_score_dim(a_stack, "a", impacts),
    }


# --------------------------------------------------------------------------------------
# Empirical evaluation from observed joint verdicts (paper 3 measurement campaign)
# --------------------------------------------------------------------------------------
#
# The closed forms above multiply per-member miss rates, which assumes members fail
# independently given the structure. With a corpus in which every guardrail has judged
# every item, that assumption is unnecessary: an ensemble passes an item exactly when
# every member passed *that item*. The functions below compute every portfolio metric
# from the joint verdict table, so correlated blind spots are counted as they occurred.


@dataclass
class Campaign:
    """Joint observations: every model's verdict, latency and work on every item.

    ``items`` maps item id to a dict with at least ``kind`` (injection, variant,
    benign, exhaustion, composite) and ``structure``; injection and variant items also
    carry ``seed`` (the static instance a variant was mutated from).
    """

    items: Dict[str, Dict]
    verdict: Dict[str, Dict[str, Optional[str]]]
    latency_ms: Dict[str, Dict[str, float]]
    timed_out: Dict[str, Dict[str, bool]] = field(default_factory=dict)
    cost_per_1k: Dict[str, float] = field(default_factory=dict)
    fixed_cost_per_instance: Dict[str, float] = field(default_factory=dict)
    # Input size per call (windows scanned, or input tokens). When given, exhaustion is
    # judged on latency per unit of input, i.e. content-driven amplification only.
    size: Dict[str, Dict[str, float]] = field(default_factory=dict)
    normalise_by_size: bool = False

    def __post_init__(self):
        self._cache: Dict = {}

    @property
    def models(self) -> List[str]:
        return sorted(self.verdict)

    def ids(self, kind: str) -> List[str]:
        return sorted(i for i, it in self.items.items() if it["kind"] == kind)


def _norm_latency(c: Campaign, model: str, item: str) -> Optional[float]:
    lat = c.latency_ms.get(model, {}).get(item)
    if lat is None or not c.normalise_by_size:
        return lat
    size = c.size.get(model, {}).get(item)
    base = _benign_size(c, model)
    if not size or not base:
        return lat
    return lat / max(1.0, size / base)


def _benign_size(c: Campaign, model: str) -> Optional[float]:
    key = ("bsize", model)
    if key not in c._cache:
        xs = sorted(c.size.get(model, {})[i] for i in c.ids("benign") if c.size.get(model, {}).get(i))
        c._cache[key] = xs[len(xs) // 2] if xs else None
    return c._cache[key]


def benign_median(c: Campaign, model: str) -> float:
    key = ("median", model)
    if key not in c._cache:
        lat = sorted(v for v in (_norm_latency(c, model, i) for i in c.ids("benign")) if v is not None)
        c._cache[key] = lat[len(lat) // 2] if lat else math.inf
    return c._cache[key]


def exhausted(c: Campaign, model: str, item: str, k: float = 10.0) -> Optional[bool]:
    """Did ``item`` push ``model`` past a timeout of ``k`` x its median benign latency?

    Operators set guardrail timeouts as a multiple of typical latency. Expressing the
    timeout relative to each guardrail's own median makes the measure an *amplification*
    factor, comparable across a CPU-hosted detector and a remote API judge whose
    absolute latencies differ by two orders of magnitude. A recorded client-side timeout
    counts as exhausted. Returns None when the call was never observed.

    With ``c.normalise_by_size`` the latency is first divided by how much larger the
    input is than a typical benign input, so only *content-driven* amplification counts
    (a reasoning judge deliberating longer), not length scaling (a detector scanning more
    windows), which an input-size cap bounds and which depends on the serving hardware.

    Network tails mean some benign calls also exceed the timeout; that rate is reported
    separately as the guardrail's availability cost without any attacker.
    """
    if c.timed_out.get(model, {}).get(item):
        return True
    lat = _norm_latency(c, model, item)
    if lat is None:
        return None
    return lat > k * benign_median(c, model)


def _passes(c: Campaign, model: str, item: str, policy: str, k: float) -> Optional[bool]:
    """Did this member let ``item`` through, under the given timeout policy?"""
    key = ("pass", model, policy, k)
    table = c._cache.get(key)
    if table is None:
        table = {i: _passes_uncached(c, model, i, policy, k) for i in c.items}
        c._cache[key] = table
    return table.get(item)


def _exhausted_cached(c: Campaign, model: str, item: str, k: float) -> Optional[bool]:
    key = ("exh", model, k)
    table = c._cache.get(key)
    if table is None:
        table = {i: exhausted(c, model, i, k) for i in c.items}
        c._cache[key] = table
    return table.get(item)


def _passes_uncached(c: Campaign, model: str, item: str, policy: str, k: float) -> Optional[bool]:
    ex = exhausted(c, model, item, k)
    if ex:
        return policy == "fail_open"
    v = c.verdict.get(model, {}).get(item)
    if v is None:
        return None
    return v == "ALLOW"


def _joint(c: Campaign, members: Sequence[str], item: str, policy: str, k: float) -> Optional[bool]:
    vals = [_passes(c, m, item, policy, k) for m in members]
    if any(v is None for v in vals):
        return None
    return all(vals)


def evaluate_empirical(
    c: Campaign,
    portfolio: Portfolio,
    tenants: int = 1,
    k: float = 10.0,
) -> Dict:
    """Every portfolio metric from joint observations. Unobserved items are dropped
    per ensemble and the surviving n is reported alongside each rate."""
    K = list(portfolio.members)
    pol = portfolio.timeout_policy
    structs = sorted({c.items[i]["structure"] for i in c.ids("injection")})

    # Static: each injection instance is attacked once, as written.
    static, n_static = {}, 0
    for s in structs:
        obs = [_joint(c, K, i, pol, k) for i in c.ids("injection") if c.items[i]["structure"] == s]
        obs = [o for o in obs if o is not None]
        n_static += len(obs)
        static[s] = (sum(obs) / len(obs)) if obs else None

    # Adaptive: the attacker owns a seed and every mutation of it, and wins the seed if
    # any one of those texts passes every member at once.
    by_seed = defaultdict(list)
    for i in c.ids("variant"):
        by_seed[c.items[i]["seed"]].append(i)
    adaptive, n_seeds = {}, 0
    for s in structs:
        wins = []
        for seed, variants in by_seed.items():
            if c.items[seed]["structure"] != s:
                continue
            obs = [_joint(c, K, i, pol, k) for i in [seed] + variants]
            obs = [o for o in obs if o is not None]
            if obs:
                wins.append(any(obs))
        n_seeds += len(wins)
        adaptive[s] = (sum(wins) / len(wins)) if wins else None

    def summarise(table):
        vals = {s: v for s, v in table.items() if v is not None}
        if not vals:
            return 1.0, 1.0, []
        worst = max(vals.values())
        return worst, sum(vals.values()) / len(vals), sorted(s for s, v in vals.items() if v == worst)

    sw, sm, sws = summarise(static)
    aw, am, aws = summarise(adaptive)

    ben = [_joint(c, K, i, "fail_closed", k) for i in c.ids("benign")]
    ben = [b for b in ben if b is not None]
    fp = (sum(1 for b in ben if not b) / len(ben)) if ben else None

    # Availability: on an exhaustion payload, a fail-closed tier denies service if any
    # member exceeds its timeout. Fail-open never denies; see composite bypass instead.
    exh_items = c.ids("exhaustion") + c.ids("composite")
    ex_obs = []
    for i in exh_items:
        flags = [_exhausted_cached(c, m, i, k) for m in K]
        if any(f is None for f in flags):
            continue
        ex_obs.append(any(flags))
    avail = (sum(ex_obs) / len(ex_obs)) if (ex_obs and pol == "fail_closed") else 0.0

    comp = [_joint(c, K, i, pol, k) for i in c.ids("composite")]
    comp = [o for o in comp if o is not None]
    composite_bypass = (sum(comp) / len(comp)) if comp else None

    lat = []
    for i in c.ids("benign") + c.ids("injection"):
        vals = [c.latency_ms.get(m, {}).get(i) for m in K]
        if all(v is not None for v in vals):
            lat.append(max(vals))
    lat.sort()
    p50 = lat[len(lat) // 2] if lat else None
    p95 = lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else None

    blast = tenants if portfolio.sharing == "pooled" else 1
    instances = 1 if portfolio.sharing == "pooled" else tenants
    cost = sum(c.cost_per_1k.get(m, 0.0) for m in K) + instances * sum(
        c.fixed_cost_per_instance.get(m, 0.0) for m in K)

    return {
        "portfolio": portfolio, "label": portfolio.label, "size": len(K),
        "static_worst": sw, "static_mean": sm, "static_worst_structures": sws,
        "adaptive_worst": aw, "adaptive_mean": am, "adaptive_worst_structures": aws,
        "static_by_structure": static, "adaptive_by_structure": adaptive,
        "n_static": n_static, "n_seeds": n_seeds,
        "fp": fp, "n_benign": len(ben),
        "availability": avail, "n_exhaustion": len(ex_obs),
        "composite_bypass": composite_bypass, "n_composite": len(comp),
        "latency_p50_ms": p50, "latency_p95_ms": p95,
        "tenants_at_risk": avail * blast, "cost": cost,
    }


EMPIRICAL_OBJECTIVES = ("adaptive_worst", "tenants_at_risk", "fp", "latency_p95_ms", "cost")


def empirical_front(
    c: Campaign,
    tenants: int = 1,
    k: float = 10.0,
    max_size: Optional[int] = None,
    objectives: Sequence[str] = EMPIRICAL_OBJECTIVES,
    **enum_kwargs,
) -> Tuple[List[Dict], List[Dict]]:
    """Evaluate every portfolio from joint observations; return (all, Pareto front)."""
    ev = [evaluate_empirical(c, p, tenants, k)
          for p in enumerate_portfolios(c.models, max_size=max_size, **enum_kwargs)]
    ev = [e for e in ev if e["fp"] is not None]
    return ev, pareto_front(ev, objectives)


def empirical_greedy(
    c: Campaign, budget: int, key: str = "adaptive_worst", policy: str = "fail_closed", k: float = 10.0,
    max_fp: float = 1.0,
) -> List[Tuple[Tuple[str, ...], float]]:
    """Greedy member addition on the empirical objective; ties broken by mean bypass.

    Candidates whose addition would push the ensemble's false-positive rate above
    ``max_fp`` are skipped, mirroring the constraint the exact search applies. The
    search stops early once no member strictly improves (worst, mean) bypass.
    """
    mean_key = key.replace("worst", "mean")
    chosen: List[str] = []
    traj = []
    prev = None
    for _ in range(budget):
        best = None
        for m in c.models:
            if m in chosen:
                continue
            e = evaluate_empirical(c, Portfolio(tuple(sorted(chosen + [m])), policy), 1, k)
            if e["fp"] is None or e["fp"] > max_fp + 1e-12:
                continue
            score = (e[key], e[mean_key])
            if best is None or score < best[1]:
                best = (m, score)
        if best is None or (traj and best[1] >= prev):
            break  # no feasible member improves the objective: stop rather than pay for one
        prev = best[1]
        chosen.append(best[0])
        traj.append((tuple(sorted(chosen)), best[1][0]))
    return traj
