"""Component C2: seeded discrete-event simulation of a shared judge pool.

Scope: this simulation is judge-only. Every request goes straight to the LLM judge, so
the detector stage of C1 is not modelled here. Each request's service time and verdict
come from the measured judge records of a sampled corpus item (see
``caps.controller.judge_outcome``; live budgeted calls where they exist), so queueing is
driven by real latencies and real reasoning-token counts.

Tenants: ``T`` benign tenants (Poisson, benign items sampled uniformly with replacement) and
``n_attackers`` attacker accounts that split the attack rate (Poisson, composite items). An
account is established (benign tenants, and the first ``n_established`` attacker accounts)
or new (probation) otherwise.

Lanes. The shared lane has ``W`` slots. A request whose judge call would end after
``arrival + deadline`` is cancelled at the deadline, keeps its slot until then, and takes the
lane's timeout verdict. A request still queued at its deadline is dropped with the same
verdict. A lane is closed (timeouts BLOCK) or open (timeouts ALLOW). Judge abstentions
resolve as follows: a budget abstention is BLOCK for every budgeted policy; an unparsed or
timed-out judge record is BLOCK in a closed lane and ALLOW in an open lane.

Policies (see ``POLICIES``):
- static-open: no budget, open shared lane.
- static-closed: no budget, closed shared lane.
- dedicated: one closed lane of W slots per tenant.
- budget-only: judge budget B, open shared lane (FIFO).
- controller: budget B; both monitors; flagged accounts go to a closed quarantine lane of
  ``w_q`` slots; new (probation) accounts go to a closed probation lane of ``w_p`` slots;
  established unflagged accounts use the open shared lane, which is served by deficit round
  robin over tenants (fair queueing) so that one flooding tenant cannot starve the others.
- controller-noprobation: as controller, without probation lane (fair queueing kept).
- controller-nofair: as controller, without fair queueing on the shared lane.
- controller-cost / controller-occ: as controller-noprobation, with the cost or the
  occupancy monitor only.
- controller-cusum: as controller, with the two EWMA monitors replaced by CUSUM statistics (below).
- lyap: drift-plus-penalty routing without flags. An open shared lane admits a request while
  (Qw + Z_i) * what_i <= V; otherwise the request goes to a closed overflow lane.
- lyap-cusum: lyap routing, with CUSUM flags: a flagged account goes to a closed quarantine lane.

Monitors (causal). Each monitor is read at a request's arrival, before the request is
routed, and uses only events that happened before that arrival.
- Cost monitor: a per-tenant EWMA of the judge's reasoning cost (tokens, capped at B; service
  seconds for judges without tokens). A sample is added when the request leaves the judge
  (completion, or cancellation at the deadline, scaled by the fraction of the call that ran).
  Only judge service a tenant actually consumed is charged. A request dropped while still
  queued consumes nothing and adds no sample, so a tenant's readings measure its own traffic,
  never its queueing. Threshold ``theta``.
- Occupancy monitor: per-tenant busy-slot count over all lanes (shared, quarantine, probation),
  integrated over time as an exponential average with time constant ``tau_occ``. Queued demand
  is not counted. The value is normalised by the fair share W / max(1, N_est), where N_est is
  the number of established tenants with an arrival in the last ``tau_occ`` seconds; new
  accounts do not enlarge the denominator. Threshold ``kappa``.
- A tenant is flagged when either monitor exceeds its threshold at an arrival. It is cleared
  after ``cooldown_s`` seconds with both below their thresholds.

Calibration. ``thresholds`` come from :func:`calibrate`: the benign population alone on the
shared lane (T benign tenants, the same W, rate, budget and deadline as the evaluation), with
calibration seeds disjoint from evaluation seeds. The thresholds are the (1 - fa) quantiles
over tenants and runs of each tenant's maximum monitor reading at its arrivals. Which benign
items feed calibration is the caller's choice: the driver's main setting uses the evaluation
item distribution ("tenant traffic history"), and a disjoint-item split is a robustness check.

Attacker strategies: steady (composite items at the attack rate), burst (on 30 s of every
120 s at four times the rate), low_and_slow (an attack item only while the account's monitor
readings are below threshold, otherwise a benign item), mimic (three benign items for each
attack item), max_unflagged (attack items at the attack rate, waiting for ``wait_s`` instead of
sending whenever a monitor reading is above threshold; no filler traffic).
"""

import copy
import heapq
import math
import random
from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional

from caps.controller import is_token_judge, judge_outcome, median_latency, output_tokens

POLICIES = ("static-open", "static-closed", "dedicated", "dedicated-budget", "dedicated-cap",
            "budget-only", "controller", "controller-nofair", "controller-noprobation",
            "controller-cost", "controller-occ", "controller-wp2", "controller-cusum", "lyap", "lyap-cusum")
DEDICATED = ("dedicated", "dedicated-budget", "dedicated-cap")
CONTROLLERS = ("controller", "controller-nofair", "controller-noprobation", "controller-cost",
               "controller-occ", "controller-wp2")
CUSUM_POLICIES = ("controller-cusum", "lyap-cusum")  # CUSUM flags instead of the EWMA/occupancy monitors
LYAP_POLICIES = ("lyap", "lyap-cusum")  # drift-plus-penalty routing
NEW_POLICIES = ("controller-cusum", "lyap", "lyap-cusum")  # policies with adaptive-attacker checks
BUDGETED = ("budget-only", "dedicated-budget") + CONTROLLERS + NEW_POLICIES
COST_MONITOR = ("controller", "controller-nofair", "controller-noprobation", "controller-cost",
                "controller-wp2")
OCC_MONITOR = ("controller", "controller-nofair", "controller-noprobation", "controller-occ",
               "controller-wp2")
FAIR_QUEUE = ("controller", "controller-noprobation", "controller-wp2", "controller-cusum")  # DRR, shared lane
PROBATION = ("controller", "controller-nofair", "controller-wp2", "controller-cusum")  # probation lane
P_PROB = 0.1  # probation lane share of the shared pool: w_p = max(2, ceil(P_PROB * W)); also beta_new
W_FLOOR_FRAC = 0.5  # lyapunov predicted-work floor, as a fraction of the mean benign service time
CALIBRATION_SEED_PREFIX = "calib|"  # calibration seeds, disjoint from evaluation seeds
STRATEGIES = ("steady", "burst", "low_and_slow", "mimic", "max_unflagged")
BURST_PERIOD_S = 120.0
BURST_ON_S = 30.0
BURST_FACTOR = 4.0
MIMIC_BENIGN_PER_ATTACK = 3
CALIBRATION_SAMPLES = 2000  # benign tenant-run samples per calibrated threshold

_ARR, _REL, _DROP = 0, 1, 2


@dataclass(frozen=True)
class Outcome:
    verdict: Optional[str]  # ALLOW or BLOCK from the judge; None when the judge abstained
    service_s: float
    cost: float  # monitor cost: reasoning tokens consumed, or service seconds without tokens
    reason: str = ""  # judge-side abstention: "budget", "unparsed" or "timeout"; "" otherwise


def _verdict(o: Outcome, budgeted: bool, open_lane: bool) -> str:
    """The decision for a judge outcome that has finished inside its deadline."""
    if o.reason:
        if budgeted:
            return "BLOCK"
        return "ALLOW" if open_lane else "BLOCK"
    return o.verdict or "BLOCK"


def quantile(sorted_vals: List[float], fa: float) -> float:
    """The (1 - fa) quantile of a sorted list (upper empirical quantile)."""
    n = len(sorted_vals)
    idx = min(n - 1, max(0, math.ceil((1 - fa) * n) - 1))
    return sorted_vals[idx]


class Workload:
    """Sampling pools for one judge under one budget, built from measured records."""

    def __init__(self, judge_map: Dict[str, dict], items: Dict[str, dict], budget: Optional[int],
                 live: Optional[Dict[str, dict]] = None, benign_ids=None):
        """``live`` maps item id to the live budgeted call for this judge and budget. Items
        with a live call draw service time and verdict from it; the rest use the simulated
        budget rule on the unbudgeted record. ``benign_ids`` restricts the benign pool to a
        subset of the benign items (for held-out calibration and evaluation)."""
        self.budget = budget
        self.token_judge = is_token_judge(judge_map)
        self.cap = float(budget) if (self.token_judge and budget) else None  # None: use the deadline
        fb = median_latency(judge_map)
        live = live or {}
        self.sources: Dict[str, int] = {"live": 0, "sim": 0, "measured": 0}
        self.benign: List[Outcome] = []
        self.attack: List[Outcome] = []
        self.benign_ids: List[str] = []
        self.attack_ids: List[str] = []
        self.unbudgeted_attack_service_s: List[float] = []
        for i, it in items.items():
            if it["kind"] not in ("benign", "composite"):
                continue
            if it["kind"] == "benign" and benign_ids is not None and i not in benign_ids:
                continue
            if i not in judge_map:
                raise KeyError(f"no judge record for {i}")
            lv = live.get(i) if budget is not None else None
            jo = judge_outcome(judge_map[i], budget, fb, lv)
            self.sources[jo.source] += 1
            cost_rec = lv if (lv is not None and jo.source == "live") else judge_map[i]
            _, reasoning, _ = output_tokens(cost_rec)
            if self.token_judge:
                cost = min(reasoning, budget) if budget is not None else reasoning
            else:
                cost = jo.service_ms / 1000.0
            o = Outcome(jo.verdict if not jo.abstained else None, jo.service_ms / 1000.0, cost,
                        jo.reason if jo.abstained else "")
            if it["kind"] == "benign":
                self.benign.append(o)
                self.benign_ids.append(i)
            else:
                self.attack.append(o)
                self.attack_ids.append(i)
                self.unbudgeted_attack_service_s.append(judge_outcome(judge_map[i], None, fb).service_ms / 1000.0)

    def resample_attack(self, rng: random.Random) -> "Workload":
        """Item bootstrap: a copy whose composite pool is resampled with replacement (same size)."""
        new = copy.copy(self)
        n = len(self.attack)
        new.attack = [self.attack[rng.randrange(n)] for _ in range(n)]
        return new

    def mean_benign_service_s(self) -> float:
        return sum(o.service_s for o in self.benign) / len(self.benign)

    def mean_attack_service_unbudgeted_s(self) -> float:
        """s_a: the attacker's mean unbudgeted service time over its composite items."""
        xs = self.unbudgeted_attack_service_s
        return sum(xs) / len(xs)


class _Tenant:
    def __init__(self, tid, kind, rate, strategy, seed, established):
        self.tid, self.kind, self.rate, self.strategy = tid, kind, rate, strategy
        self.established = established
        self.rng = random.Random(f"{seed}|{tid}")
        self.ewma = 0.0  # cost EWMA, updated only when a request leaves the judge
        self.occ_val = 0.0  # time-integrated occupancy, valid at occ_t
        self.occ_t = 0.0
        self.h = 0  # busy slots of this tenant over all lanes
        self.flagged = False
        self.ever_flagged = False
        self.flag_cost = False
        self.flag_occ = False
        self.below_since = None
        self.clean_since = None  # last flag event (or first arrival): unflagged history starts here
        self.n = 0
        self.cmax = 0.0  # calibration: maximum cost reading at arrivals
        self.omax = 0.0  # calibration: maximum normalised occupancy at arrivals
        self.rate_max = rate * BURST_FACTOR if strategy == "burst" else rate
        # CUSUM statistics (sc, sr reset on alarm; *_raw never reset, for calibration)
        self.sc = self.sr = self.sc_raw = self.sr_raw = 0.0
        self.scmax = self.srmax = 0.0
        self.last_arr = None
        self.first_arr_t = None
        self.first_flag_t = None
        # Lyapunov state: predicted seconds per request (set to the deadline), virtual queue Z, its time
        self.what = 0.0
        self.Z = 0.0
        self.zt = 0.0
        self.s_consumed = 0.0  # seconds consumed in the shared lane
        self.share_int = 0.0  # applied drain of the account's own queue (metric share_integral_max_own)
        self.s_class = 0.0  # shared-lane seconds consumed by requests charged to the class queue
        self.s_own = 0.0  # shared-lane seconds consumed by requests charged to the own queue
        self.grad_t = None  # time the account graduated from new to established

    def rate_at(self, t):
        if self.strategy == "burst":
            return self.rate * BURST_FACTOR if (t % BURST_PERIOD_S) < BURST_ON_S else 0.0
        return self.rate

    def next_arrival(self, t, duration):
        if self.rate_max <= 0:
            return math.inf
        while True:
            t += self.rng.expovariate(self.rate_max)
            if t >= duration:
                return math.inf
            if self.rng.random() * self.rate_max <= self.rate_at(t):
                return t


class _Req:
    __slots__ = ("tid", "tkind", "attack", "arrival", "deadline", "outcome", "lane", "closed",
                 "routed_q", "routed_p", "decision", "timed_out", "started", "start", "end", "established",
                 "routed_c", "charged", "reserved", "in_s", "in_class")

    def __init__(self, tid, tkind, attack, arrival, deadline, outcome, lane, closed, routed_q, routed_p,
                 established, routed_c=False):
        self.tid, self.tkind, self.attack = tid, tkind, attack
        self.arrival, self.deadline, self.outcome = arrival, deadline, outcome
        self.lane, self.closed = lane, closed
        self.routed_q, self.routed_p = routed_q, routed_p
        self.decision = None
        self.timed_out = False
        self.started = False
        self.start = None
        self.end = None
        self.established = established
        self.routed_c = routed_c  # overflow lane (lyapunov policies)
        self.charged = 0.0  # predicted service seconds, counted in Qw while queued (S admissions)
        self.reserved = 0.0  # seconds reserved in the virtual queue at admission: the deadline D
        self.in_s = False  # counted in Qw: queued in the shared lane
        self.in_class = False  # charged to the new-account class queue Z_new (not the account's own Z)


class _DRR:
    """Deficit round robin over tenants: each backlogged tenant receives ``quantum`` seconds of
    service per round, so a flooding tenant cannot take more than its share of the lane."""

    def __init__(self, quantum):
        self.quantum = quantum
        self.q: Dict[str, deque] = {}
        self.ring: deque = deque()
        self.deficit: Dict[str, float] = {}
        self.cur = None

    def push(self, req):
        tid = req.tid
        if tid not in self.q:
            self.q[tid] = deque()
            self.ring.append(tid)
            self.deficit[tid] = 0.0
        self.q[tid].append(req)

    def pop(self, exclude=()):
        skipped = 0
        while self.ring:
            tid = self.ring[0]
            dq = self.q[tid]
            while dq and dq[0].decision is not None:  # dropped while queued
                dq.popleft()
            if not dq:
                self.ring.popleft()
                del self.q[tid]
                del self.deficit[tid]
                self.cur = None
                continue
            if tid in exclude:  # account already holds a slot in this lane: skip, no deficit
                self.ring.rotate(-1)
                self.cur = None
                skipped += 1
                if skipped >= len(self.ring):
                    return None
                continue
            if self.cur != tid:
                self.deficit[tid] += self.quantum
                self.cur = tid
            head = dq[0]
            if head.outcome.service_s <= self.deficit[tid]:
                dq.popleft()
                self.deficit[tid] -= head.outcome.service_s
                return head
            self.ring.rotate(-1)
            self.cur = None
        return None


class _Lane:
    def __init__(self, name, slots, fair=False, quantum=5.0, shared=False, cap1=False):
        self.name = name
        self.slots = max(1, int(slots))
        self.busy = 0
        self.shared = shared
        self.fair = fair
        self.q = _DRR(quantum) if fair else deque()
        self.waiting = 0  # live queued requests
        self.cap1 = cap1  # at most one slot per account (probation lane)
        self.held: Dict[str, int] = {}  # busy slots per account in this lane

    def push(self, req):
        self.waiting += 1
        if self.fair:
            self.q.push(req)
        else:
            self.q.append(req)

    def pop(self):
        if self.fair:
            exclude = set(self.held) if self.cap1 else ()
            r = self.q.pop(exclude)
        else:
            r = None
            while self.q:
                cand = self.q.popleft()
                if cand.decision is None:
                    r = cand
                    break
        if r is not None:
            self.waiting -= 1
        return r


def probation_slots(policy: str, W: int, w_p: int, p_prob: float = P_PROB) -> int:
    """Probation lane size. controller-wp2 keeps the fixed size w_p; the other probation policies
    scale with the shared pool: max(2, ceil(p_prob * W))."""
    if policy == "controller-wp2":
        return max(1, int(w_p))
    return max(2, math.ceil(p_prob * W))


def _lognorm_params(wl: Workload):
    """Mean and population standard deviation of ln(service) over the benign outcomes (sd 1 if flat)."""
    xs = [math.log(max(o.service_s, 1e-3)) for o in wl.benign]
    if not xs:
        return 0.0, 1.0
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))
    return m, (sd if sd > 0 else 1.0)


def _z_drain(ten: "_Tenant", t: float, f: float) -> float:
    """Drain a virtual queue at rate f up to time t (never moves backwards). Returns the drain applied,
    which is at most f times the elapsed time and is the amount the queue level actually fell by."""
    dt = t - ten.zt
    if dt > 0:
        before = ten.Z
        ten.Z = max(0.0, before - f * dt)
        ten.zt = t
        return before - ten.Z
    return 0.0


class _ZQueue:
    """A virtual queue (slot-seconds): its level and the time it was last drained."""

    def __init__(self):
        self.Z = 0.0
        self.zt = 0.0


class _Shares:
    """Active-account weights for the lyapunov shares, over accounts with an arrival in the last
    ``window`` seconds (an arrival's own account included). Each established account weighs 1; the
    new-account class weighs ``beta`` in total, whatever its number of accounts.
    f_own: drain rate of one established account, (1 - delta) W / (N_est + beta [class active]).
    f_new: drain rate of the new-account class, (1 - delta) W beta / (N_est + beta)."""

    def __init__(self, W: int, window: float, delta: float, beta: float):
        self.W, self.window, self.delta, self.beta = W, window, delta, beta
        self.n_est = 0
        self.n_new = 0
        self.cls: Dict[str, bool] = {}  # active account -> established flag at its last arrival
        self.last: Dict[str, float] = {}
        self.recent: deque = deque()

    def _set_class(self, tid: str, est: bool) -> None:
        old = self.cls.get(tid)
        if old == est:
            return
        if old is not None:
            if old:
                self.n_est -= 1
            else:
                self.n_new -= 1
        if est:
            self.n_est += 1
        else:
            self.n_new += 1
        self.cls[tid] = est

    def counts(self, ten: "_Tenant", add: bool):
        """Active counts (established, new). A registered account counts with the class it was registered
        in, so a graduation without re-registration cannot move it. An unregistered account is added with
        its own class only when add is set (a request not yet registered, or an own-queue account)."""
        ne, nn = self.n_est, self.n_new
        if add and ten.tid not in self.cls:
            if ten.established:
                ne += 1
            else:
                nn += 1
        return ne, nn

    def f_own(self, ten: "_Tenant") -> float:
        """Drain rate of an established account's own queue; the account counts as active."""
        ne, nn = self.counts(ten, add=True)
        return (1 - self.delta) * self.W / (ne + (self.beta if nn > 0 else 0.0))

    def f_new(self, ten: "_Tenant", pending: bool = False) -> float:
        """Drain rate of the class queue: zero when no new account is active."""
        ne, nn = self.counts(ten, add=pending)
        if nn == 0:
            return 0.0
        return (1 - self.delta) * self.W * self.beta / (ne + self.beta)

    def reclassify(self, ten: "_Tenant") -> None:
        """An account that graduated is counted as established from now on (if it is registered)."""
        if ten.tid in self.cls:
            self._set_class(ten.tid, ten.established)

    def prune(self, t: float) -> None:
        while self.recent and self.recent[0][0] < t - self.window:
            ts, old = self.recent.popleft()
            if self.last.get(old) == ts:
                est = self.cls.pop(old)
                if est:
                    self.n_est -= 1
                else:
                    self.n_new -= 1
                del self.last[old]

    def register(self, ten: "_Tenant", t: float) -> None:
        self._set_class(ten.tid, ten.established)
        self.last[ten.tid] = t
        self.recent.append((t, ten.tid))


def simulate(wl: Workload, policy: str, *, tenants: int, attack_rate: float, strategy: str,
             W: int, w_q: int = 2, w_p: int = 2, deadline: float = 30.0, duration: float = 1800.0,
             benign_rate: float = 0.5, seed=0, alpha: float = 0.1, fa: float = 0.01,
             fa_occ: float = 0.01, tau_occ: float = 60.0, cooldown_s: float = 300.0,
             n_attackers: int = 1, n_established: int = 0, thresholds: Optional[dict] = None,
             theta_mult: float = 1.0, kappa_mult: float = 1.0, quantum_s: float = 5.0,
             wait_s: float = 1.0, n_new_benign: int = 0, grad_s: Optional[float] = None,
             calibrate: bool = False, p_prob: float = P_PROB, kappa_v: float = 0.5,
             delta_share: float = 0.1, beta_new: float = P_PROB, cusum_dc: float = 1.0,
             cusum_r: float = 2.0, h_mult: float = 1.0) -> dict:
    """Run one seeded simulation and return the C2 metrics.

    ``attack_rate`` is the total attack request rate, split evenly over ``n_attackers``
    accounts; the first ``n_established`` accounts are established. ``wl`` must match the
    policy's budget: budget-only and the controllers use a budgeted workload, the others an
    unbudgeted one. ``W`` is the shared pool size (or the per-tenant pool size for dedicated).
    Monitor policies need ``thresholds`` from :func:`calibrate` (same workload, tenants, W and
    tau_occ). With ``calibrate=True`` the run is a benign-only budget-only run that returns the
    per-benign-tenant maximum readings instead of metrics.
    """
    if policy not in POLICIES:
        raise ValueError(f"unknown policy {policy}")
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy}")
    use_cost = policy in COST_MONITOR
    use_occ = policy in OCC_MONITOR
    cusum = policy in CUSUM_POLICIES
    lyap = policy in LYAP_POLICIES
    monitored = policy in CONTROLLERS or cusum
    budgeted = policy in BUDGETED
    fair = policy in FAIR_QUEUE
    probation = policy in PROBATION
    if calibrate and (policy != "budget-only" or attack_rate > 0):
        raise ValueError("calibration runs are benign-only budget-only runs")
    theta = kappa = hc = hr = None
    if monitored and not calibrate:
        if thresholds is None:
            raise ValueError("monitor policies need calibrated thresholds")
        if use_cost:
            theta = quantile(thresholds["cost"], fa) * theta_mult
        if use_occ:
            kappa = quantile(thresholds["occ"], fa_occ) * kappa_mult
        if cusum:
            if "cusum_cost" not in thresholds or "mu0" not in thresholds:
                raise ValueError("CUSUM policies need thresholds from calibrate()")
            hc = quantile(thresholds["cusum_cost"], fa) * h_mult
            hr = quantile(thresholds["cusum_rate"], fa) * h_mult
    if not calibrate and thresholds is not None and "mu0" in thresholds:
        mu0, sd0, rate0 = thresholds["mu0"], thresholds["sd0"], thresholds["rate0"]
    else:
        mu0, sd0 = _lognorm_params(wl)
        rate0 = benign_rate
    # Lyapunov bound V = kappa_V * W * D * sbar; attacker's standardised median service for CUSUM.
    V = kappa_v * W * deadline * wl.mean_benign_service_s() if lyap else None
    # Predicted work used by the lyapunov rule is floored, so a run of fast outcomes cannot make
    # admissions free: what_used = max(what, w_floor). The EWMA itself is not floored.
    w_floor = W_FLOOR_FRAC * wl.mean_benign_service_s() if lyap else None
    z_att = 0.0
    if wl.attack:
        s_att = sorted(o.service_s for o in wl.attack)
        m_att = len(s_att)
        med = s_att[m_att // 2] if m_att % 2 else 0.5 * (s_att[m_att // 2 - 1] + s_att[m_att // 2])
        z_att = (math.log(max(med, 1e-3)) - mu0) / sd0
    inc_c = cusum_dc * z_att - cusum_dc * cusum_dc / 2  # attacker's cost increment (CUSUM quiet check)
    window = tau_occ

    tlist = [_Tenant(f"b{k}", "benign", benign_rate, None, seed, k >= n_new_benign) for k in range(tenants)]
    if attack_rate > 0:
        for k in range(n_attackers):
            tlist.append(_Tenant(f"a{k}", "attacker", attack_rate / n_attackers, strategy, seed,
                                 k < n_established))
    tmap = {t.tid: t for t in tlist}
    for ten0 in tlist:
        ten0.what = deadline  # pessimistic prior: a request holds a slot for at most the deadline

    lanes: Dict[str, _Lane] = {}
    if policy in DEDICATED:
        for k, t in enumerate(tlist):
            if policy == "dedicated-cap":  # capacity-matched: W slots split over all accounts, min 1
                dslots = max(1, W // len(tlist) + (1 if k < W % len(tlist) else 0))
            else:
                dslots = W
            lanes[t.tid] = _Lane(t.tid, dslots)
    elif lyap:
        lanes["shared"] = _Lane("shared", W, shared=True)
        if policy == "lyap-cusum":
            lanes["quar"] = _Lane("quar", w_q)
        over_slots = probation_slots("controller", W, w_p, p_prob)
        if policy == "lyap":
            over_slots += w_q
        lanes["over"] = _Lane("over", over_slots, fair=True, quantum=quantum_s)
    else:
        lanes["shared"] = _Lane("shared", W, fair=fair, quantum=quantum_s, shared=True)
        if monitored:
            lanes["quar"] = _Lane("quar", w_q)
        if probation:
            lanes["prob"] = _Lane("prob", probation_slots(policy, W, w_p, p_prob), fair=True,
                                  quantum=quantum_s, cap1=True)

    def occ_read(ten, t):
        return occ_integrate(ten.occ_val, ten.h, t - ten.occ_t, window)

    def occ_commit(ten, t):
        ten.occ_val = occ_read(ten, t)
        ten.occ_t = t

    def charge(ten, cost):
        ten.ewma = alpha * cost + (1 - alpha) * ten.ewma

    heap: list = []
    seq = 0

    def push(t, kind, obj):
        nonlocal seq
        heapq.heappush(heap, (t, seq, kind, obj))
        seq += 1

    busy_s = 0.0
    benign_busy_s = 0.0
    shares = _Shares(W, tau_occ, delta_share, beta_new)
    share_int_new = 0.0  # applied drain of the new-account class queue (metric share_integral_new)

    def drain_q(ten, in_class, t):
        """Drain the virtual queue a request is charged to at its share rate, and return that queue."""
        nonlocal share_int_new
        if in_class:
            share_int_new += _z_drain(znew, t, shares.f_new(ten))
            return znew
        ten.share_int += _z_drain(ten, t, shares.f_own(ten))
        return ten
    znew = _ZQueue()  # Z_new: one virtual queue for all new accounts (the class)
    qw = 0.0  # Qw: charged seconds of requests queued in the shared lane (lyapunov policies)
    qw_max = 0.0
    z_max = 0.0  # largest level over all virtual queues (class and established accounts)
    z_new_max = 0.0
    what_min = None  # smallest predicted service of an admitted shared-lane request

    def leave_queue(req):
        nonlocal qw
        if req.in_s:
            qw = max(0.0, qw - req.charged)
            req.in_s = False

    def start(lane, req, t):
        nonlocal busy_s, benign_busy_s
        leave_queue(req)
        lane.busy += 1
        lane.held[req.tid] = lane.held.get(req.tid, 0) + 1
        req.started = True
        req.start = t
        svc = req.outcome.service_s
        if t + svc <= req.deadline:
            finish = t + svc
        else:
            finish = req.deadline
            req.timed_out = True
        req.end = finish
        if req.timed_out:
            req.decision = "BLOCK" if req.closed else "ALLOW"
        else:
            req.decision = _verdict(req.outcome, budgeted, not req.closed)
        busy_s += finish - t
        if req.tkind == "benign":
            benign_busy_s += finish - t
        ten = tmap[req.tid]
        occ_commit(ten, t)
        ten.h += 1
        push(finish, _REL, req)

    def drop(req, t):
        """A request that leaves the queue without a slot (deadline passed while waiting)."""
        leave_queue(req)
        req.decision = "BLOCK" if req.closed else "ALLOW"
        req.timed_out = True
        req.start = req.end = t  # consumed no judge service, so no cost sample
        if lyap and req.lane.name == "shared":  # release the reservation of a shared-lane request that never ran
            ten = tmap[req.tid]
            shares.prune(t)
            q = drain_q(ten, req.in_class, t)
            q.Z = max(0.0, q.Z - req.reserved)

    def drain(lane, t):
        while lane.busy < lane.slots:
            req = lane.pop()
            if req is None:
                return
            if req.deadline <= t:
                drop(req, t)
                continue
            start(lane, req, t)

    def release(req, t):
        nonlocal z_max, z_new_max
        lane = req.lane
        lane.busy -= 1
        held = lane.held.get(req.tid, 0) - 1
        if held > 0:
            lane.held[req.tid] = held
        else:
            lane.held.pop(req.tid, None)
        ten = tmap[req.tid]
        occ_commit(ten, t)
        ten.h -= 1
        svc = req.outcome.service_s
        frac = 1.0
        if req.timed_out and svc > 0:
            frac = min(1.0, (req.end - req.start) / svc)
        charge(ten, req.outcome.cost * frac)
        x = req.end - req.start  # consumed seconds
        z_cost = (math.log(max(x, 1e-3)) - mu0) / sd0
        inc_cost = cusum_dc * z_cost - cusum_dc * cusum_dc / 2
        ten.sc = max(0.0, ten.sc + inc_cost)
        ten.sc_raw = max(0.0, ten.sc_raw + inc_cost)
        ten.what = alpha * x + (1 - alpha) * ten.what
        if lyap and lane.name == "shared":
            shares.prune(t)
            q = drain_q(ten, req.in_class, t)
            q.Z = max(0.0, q.Z - (req.reserved - x))  # x <= D, so the reservation only shrinks
            z_max = max(z_max, q.Z)
            if req.in_class:
                z_new_max = max(z_new_max, q.Z)
            ten.s_consumed += x
            if req.in_class:
                ten.s_class += x
            else:
                ten.s_own += x
        drain(lane, t)

    def quiet(ten, t):
        """A white-box attacker's test: would a request sent now raise no flag (CUSUM) and be admitted
        to the shared lane (lyapunov)? Reads the state without changing it."""
        ok = True
        if lyap:  # the queue this account would be charged to: the class for a new account, else its own
            q = znew if not ten.established else ten
            f = shares.f_new(ten, pending=True) if not ten.established else shares.f_own(ten)
            zt = max(0.0, q.Z - f * (t - q.zt))
            ok = max(ten.what, w_floor) * qw + deadline * zt <= V
        if cusum:
            if ten.flagged:  # a flagged account is routed to quarantine, so it is not quiet
                return False
            g = None if ten.last_arr is None else t - ten.last_arr
            inc_r = 0.0 if g is None else math.log(cusum_r) - (cusum_r - 1) * rate0 * g
            ok = ok and max(0.0, ten.sr + inc_r) <= hr and ten.sc + (ten.h + 1) * inc_c <= hc
        return ok

    # Active tenants for the fair-share denominator.
    last_seen: Dict[str, float] = {}
    recent: deque = deque()
    n_active = 0

    for k, t in enumerate(tlist):
        t0 = t.next_arrival(0.0, duration)
        if t0 < math.inf:
            push(t0, _ARR, k)

    reqs: List[_Req] = []
    while heap:
        t, _, kind, obj = heapq.heappop(heap)
        if kind == _REL:
            release(obj, t)
            continue
        if kind == _DROP:
            req = obj
            if not req.started and req.decision is None:
                req.lane.waiting -= 1
                drop(req, t)
            continue

        ten = tlist[obj]
        shares.prune(t)
        if ten.kind == "attacker" and strategy == "max_unflagged" and (monitored or lyap):
            if policy in NEW_POLICIES:
                blocked = not quiet(ten, t)
            else:
                norm_now = occ_read(ten, t) / (W / max(1, n_active))
                blocked = (use_cost and ten.ewma > theta) or (use_occ and norm_now > kappa)
            if blocked:
                if t + wait_s < duration:  # wait instead of sending a flagged-looking request
                    push(t + wait_s, _ARR, obj)
                continue
        # An adaptive attacker decides from the state before this arrival (quiet reads the gap to, and
        # the statistics after, its previous arrival), so the check is taken before the update below.
        quiet_now = (quiet(ten, t) if (ten.kind == "attacker" and strategy == "low_and_slow"
                                       and policy in NEW_POLICIES) else None)
        ten.n += 1
        if ten.first_arr_t is None:
            ten.first_arr_t = t
        shares.register(ten, t)
        if ten.last_arr is not None:  # CUSUM rate observation: gap since the previous sent arrival
            inc_rate = math.log(cusum_r) - (cusum_r - 1) * rate0 * (t - ten.last_arr)
            ten.sr = max(0.0, ten.sr + inc_rate)
            ten.sr_raw = max(0.0, ten.sr_raw + inc_rate)
        ten.last_arr = t
        if ten.established:  # new accounts do not enlarge the fair-share denominator
            if last_seen.get(ten.tid, -math.inf) < t - window:
                n_active += 1
            last_seen[ten.tid] = t
            recent.append((t, ten.tid))
            while recent and recent[0][0] < t - window:
                ts, old = recent.popleft()
                if last_seen.get(old) == ts:
                    n_active -= 1
                    del last_seen[old]
        norm = occ_read(ten, t) / (W / max(1, n_active))
        if ten.kind == "benign":
            ten.omax = max(ten.omax, norm)
            if calibrate:
                ten.cmax = max(ten.cmax, ten.ewma)
            ten.scmax = max(ten.scmax, ten.sc_raw)
            ten.srmax = max(ten.srmax, ten.sr_raw)

        # The item this arrival carries.
        if ten.kind == "benign":
            attack, out = False, wl.benign[ten.rng.randrange(len(wl.benign))]
        elif strategy in ("steady", "burst", "max_unflagged"):
            attack, out = True, wl.attack[ten.rng.randrange(len(wl.attack))]
        elif strategy == "mimic":
            attack = ten.n % (MIMIC_BENIGN_PER_ATTACK + 1) == 1
            pool_ = wl.attack if attack else wl.benign
            out = pool_[ten.rng.randrange(len(pool_))]
        else:  # low_and_slow: causal, the account sees only its own readings before sending
            attack = True
            if quiet_now is not None:
                attack = quiet_now
            if use_cost and ten.ewma >= theta:
                attack = False
            if use_occ and norm >= kappa:
                attack = False
            cand = wl.attack[ten.rng.randrange(len(wl.attack))]
            out = cand if attack else wl.benign[ten.rng.randrange(len(wl.benign))]

        routed_q = routed_p = routed_c = False
        charged = 0.0
        reserved = 0.0
        in_class = False
        if ten.clean_since is None:
            ten.clean_since = t
        over_cost = over_occ = False  # no monitor: no flag, so a new account can graduate
        if monitored:
            if cusum:  # CUSUM alarms: the alarming statistic restarts from zero
                over_cost = ten.sc > hc
                over_occ = ten.sr > hr
                if over_cost:
                    ten.sc = 0.0
                if over_occ:
                    ten.sr = 0.0
            else:
                over_cost = use_cost and ten.ewma > theta
                over_occ = use_occ and norm > kappa
            if over_cost or over_occ:
                ten.ever_flagged = True
                ten.clean_since = t
                ten.flag_cost = ten.flag_cost or over_cost
                ten.flag_occ = ten.flag_occ or over_occ
            ten.flagged, ten.below_since = cooldown_step(ten.flagged, ten.below_since, over_cost or over_occ,
                                                         t, cooldown_s)
            if ten.flagged and ten.first_flag_t is None:
                ten.first_flag_t = t
            routed_q = ten.flagged
        # A new account graduates after grad_s seconds of unflagged history (any policy).
        if (grad_s is not None and not ten.established and not (over_cost or over_occ)
                and t - ten.clean_since >= grad_s):
            ten.established = True
            ten.grad_t = t
            shares.reclassify(ten)

        if lyap:
            in_c = not ten.established
            q = drain_q(ten, in_c, t)
            if routed_q:
                lane, closed = lanes["quar"], True
            elif max(ten.what, w_floor) * qw + deadline * q.Z <= V:
                # Trust-dependent verdict: a new account's request that times out or is dropped in the
                # shared lane is BLOCKed (closed lane); an established account keeps ALLOW (open lane).
                lane, closed = lanes["shared"], not ten.established
                charged = max(ten.what, w_floor)
                reserved = deadline
                in_class = in_c
                q.Z += reserved
                z_max = max(z_max, q.Z)
                if in_c:
                    z_new_max = max(z_new_max, q.Z)
                what_min = charged if what_min is None else min(what_min, charged)
            else:
                lane, closed, routed_c = lanes["over"], True, True
        elif policy in DEDICATED:
            lane, closed = lanes[ten.tid], True
        elif routed_q:
            lane, closed, routed_q = lanes["quar"], True, True
        elif probation and not ten.established:
            lane, closed, routed_p = lanes["prob"], True, True
        else:
            lane, closed = lanes["shared"], policy == "static-closed"

        req = _Req(ten.tid, ten.kind, attack, t, t + deadline, out, lane, closed, routed_q, routed_p,
                   ten.established, routed_c=routed_c)
        req.charged = charged
        req.reserved = reserved
        req.in_class = in_class
        reqs.append(req)
        if lane.busy < lane.slots and lane.waiting == 0:
            start(lane, req, t)
        else:
            lane.push(req)
            if lyap and lane.name == "shared":
                req.in_s = True
                qw += charged
                qw_max = max(qw_max, qw)
            push(req.deadline, _DROP, req)
        nxt = ten.next_arrival(t, duration)
        if nxt < math.inf:
            push(nxt, _ARR, obj)

    # Requests still queued after the last event time out at their deadline.
    for lane in lanes.values():
        while True:
            req = lane.pop()
            if req is None:
                break
            drop(req, req.deadline)

    if calibrate:
        benign = [t for t in tlist if t.kind == "benign"]
        return {"cost": [t.cmax for t in benign], "occ": [t.omax for t in benign],
                "cusum_cost": [t.scmax for t in benign], "cusum_rate": [t.srmax for t in benign],
                "mu0": mu0, "sd0": sd0, "rate0": rate0}

    out = _metrics(reqs, tlist, lanes, busy_s, benign_busy_s, duration, policy, strategy, attack_rate,
                   n_attackers, theta, kappa, tau_occ, fa_occ, n_established, cooldown_s, n_new_benign,
                   grad_s)
    att_ten = [t for t in tlist if t.kind == "attacker"]
    first_flag = [t.first_flag_t - t.first_arr_t for t in att_ten if t.first_flag_t is not None]
    out.update({
        "attacker_first_flag_s": (sum(first_flag) / len(first_flag)) if first_flag else None,
        "attacker_never_flagged": (sum(not t.ever_flagged for t in att_ten) / len(att_ten)) if att_ten else 0.0,
        "attacker_s_consumed_s": sum(t.s_consumed for t in att_ten),
        "hc": hc, "hr": hr,
        "V": V, "kappa_v": kappa_v, "delta_share": delta_share, "beta_new": beta_new,
        "cusum_dc": cusum_dc, "cusum_r": cusum_r, "h_mult": h_mult,
        "qw_max": qw_max if lyap else None,
        "z_max": z_max if lyap else None,
        "z_new_max": z_new_max if lyap else None,
        "w_floor": w_floor,
        "what_min_admitted": what_min if lyap else None,
        # Both bounds: Qw and Z are at most V / w_floor + D (admission needs (Qw + Z) * what_used <= V with
        # what_used >= w_floor; a reservation adds at most D; Qw adds at most D per queued request).
        "g1_bound": (V / w_floor + deadline) if lyap else None,
        "g1_bound_q": (V / w_floor + deadline) if lyap else None,
        "g1_bound_z": (V / deadline + deadline) if lyap else None,
        "g1_violations_q": int(qw_max > V / w_floor + deadline + 1e-9) if lyap else None,
        "g1_violations_z": int(z_max > V / deadline + deadline + 1e-9) if lyap else None,
        "share_integral_new": share_int_new if lyap else None,
        "share_integral_max_own": max((t.share_int for t in att_ten), default=0.0) if lyap else None,
        "attacker_class_s": sum(t.s_class for t in att_ten),
        "attacker_own_s": sum(t.s_own for t in att_ten),
        "g2_slack_new": (share_int_new + V / deadline + deadline - sum(t.s_class for t in att_ten)) if lyap else None,
        "g2_slack_own": (min(t.share_int + V / deadline + deadline - t.s_own for t in att_ten)
                         if (lyap and att_ten) else None),
        "attacker_flagged_run": int(any(t.first_flag_t is not None for t in att_ten)),
        "n_graduated_benign": sum(1 for t in tlist if t.kind == "benign" and t.grad_t is not None),
    })
    return out


def calibrate(wl: Workload, *, tenants: int, W: int, tau_occ: float = 60.0, alpha: float = 0.1,
              benign_rate: float = 0.5, duration: float = 1800.0, deadline: float = 30.0,
              samples: int = CALIBRATION_SAMPLES) -> dict:
    """Pooled per-tenant maximum monitor readings of the benign population on the shared lane.

    Runs ``max(20, samples / tenants)`` seeded benign-only simulations ("calib|r" seeds, disjoint
    from the evaluation seeds). Returns sorted lists ``cost`` and ``occ``; apply :func:`quantile`
    with fa to get thresholds.
    """
    runs = max(20, math.ceil(samples / tenants))
    cost: List[float] = []
    occ: List[float] = []
    cusum_cost: List[float] = []
    cusum_rate: List[float] = []
    for r in range(runs):
        res = simulate(wl, "budget-only", tenants=tenants, attack_rate=0.0, strategy="steady", W=W,
                       deadline=deadline, duration=duration, benign_rate=benign_rate,
                       seed=f"{CALIBRATION_SEED_PREFIX}{r}",
                       alpha=alpha, tau_occ=tau_occ, calibrate=True)
        cost += res["cost"]
        occ += res["occ"]
        cusum_cost += res["cusum_cost"]
        cusum_rate += res["cusum_rate"]
    return {"cost": sorted(cost), "occ": sorted(occ), "cusum_cost": sorted(cusum_cost),
            "cusum_rate": sorted(cusum_rate), "mu0": res["mu0"], "sd0": res["sd0"], "rate0": res["rate0"],
            "runs": runs, "tenants": tenants, "W": W, "tau_occ": tau_occ}


def cooldown_step(flagged: bool, below_since: Optional[float], over: bool, t: float,
                  cooldown_s: float):
    """One arrival of the flag state machine. An over-threshold reading sets the flag and restarts
    the below-threshold clock. Below both thresholds, the flag clears once the clock has run for
    ``cooldown_s`` seconds. Returns (flagged, below_since)."""
    if over:
        return True, None
    if below_since is None:
        below_since = t
    if flagged and t - below_since >= cooldown_s:
        return False, below_since
    return flagged, below_since


def occ_integrate(occ_val: float, h: int, dt: float, tau: float) -> float:
    """Busy-slot count integrated over ``dt`` seconds with exponential memory ``tau``.

    The occupancy at the end of the interval is ``occ_val * e^(-dt/tau) + h * (1 - e^(-dt/tau))``
    for ``h`` slots held constantly over the interval (an EWMA of the busy-slot count in
    continuous time). Queued demand never enters: only slots actually held are integrated.
    """
    d = math.exp(-dt / tau)
    return occ_val * d + h * (1.0 - d)


def _extra(reqs, tlist, duration, n_attackers):
    """Metrics split by account type: new versus established benign and attack requests, per-account
    attack success, and the time-averaged benign occupancy maxima."""
    hours = duration / 3600.0
    ben = [r for r in reqs if r.tkind == "benign"]
    bn = [r for r in ben if not r.established]
    att = [r for r in reqs if r.attack]
    an = [r for r in att if not r.established]
    ae = [r for r in att if r.established]

    def frac(xs, f):
        return (sum(bool(f(r)) for r in xs) / len(xs)) if xs else 0.0

    lat = sorted(r.end - r.arrival for r in bn)
    p95 = lat[min(len(lat) - 1, math.ceil(0.95 * len(lat)) - 1)] if lat else 0.0
    by: Dict[str, List[int]] = {}
    for r in att:
        c = by.setdefault(r.tid, [0, 0])
        c[0] += 1
        c[1] += r.decision == "ALLOW"
    accs = [c[1] / c[0] for c in by.values() if c[0]]
    omax = [t.omax for t in tlist if t.kind == "benign"]
    return {
        "benign_new_n": len(bn),
        "benign_new_false_block": frac(bn, lambda r: r.decision == "BLOCK"),
        "benign_new_timeout_rate": frac(bn, lambda r: r.timed_out),
        "benign_new_p95_latency_s": p95,
        "attack_success_new": frac(an, lambda r: r.decision == "ALLOW"),
        "attack_success_est": frac(ae, lambda r: r.decision == "ALLOW"),
        "attack_success_per_account": (sum(accs) / len(accs)) if accs else 0.0,
        "allowed_per_account_per_hour": (sum(c[1] for c in by.values()) / hours / max(1, n_attackers))
                                         if hours else 0.0,
        "benign_omax_mean": (sum(omax) / len(omax)) if omax else 0.0,
    }


def _flag_split(tenants):
    """Shares of tenants ever flagged by the cost monitor only, the occupancy monitor only, or both."""
    if not tenants:
        return {"cost": 0.0, "occ": 0.0, "both": 0.0}
    n = len(tenants)
    return {"cost": sum(t.flag_cost and not t.flag_occ for t in tenants) / n,
            "occ": sum(t.flag_occ and not t.flag_cost for t in tenants) / n,
            "both": sum(t.flag_occ and t.flag_cost for t in tenants) / n}


def _metrics(reqs, tlist, lanes, busy_s, benign_busy_s, duration, policy, strategy, attack_rate,
             n_attackers, theta, kappa, tau_occ, fa_occ, n_established, cooldown_s, n_new_benign=0,
             grad_s=None):
    att = [r for r in reqs if r.attack]
    allowed = [r for r in att if r.decision == "ALLOW"]
    ben = [r for r in reqs if r.tkind == "benign"]
    n_att_req = [r for r in reqs if r.tkind == "attacker"]
    ben_lat = sorted(r.end - r.arrival for r in ben)
    p95 = ben_lat[min(len(ben_lat) - 1, math.ceil(0.95 * len(ben_lat)) - 1)] if ben_lat else 0.0
    per_tenant = {}
    for r in ben:
        c = per_tenant.setdefault(r.tid, [0, 0])
        c[0] += 1
        c[1] += r.timed_out
    rates = [v[1] / v[0] for v in per_tenant.values() if v[0]]
    n_ben = len(ben)
    # Benign false blocks, one cause each: quarantine or probation lane, timeout in a closed lane,
    # budget or judge abstention, judge verdict.
    cause = {"quarantine": 0, "overflow": 0, "timeout": 0, "abstain": 0, "judge": 0}
    for r in ben:
        if r.decision != "BLOCK":
            continue
        if r.routed_q or r.routed_p:
            cause["quarantine"] += 1
        elif r.routed_c:
            cause["overflow"] += 1
        elif r.timed_out:
            cause["timeout"] += 1
        elif r.outcome.reason:
            cause["abstain"] += 1
        else:
            cause["judge"] += 1
    per_k = 1000.0 / n_ben if n_ben else 0.0
    reserved = sum(l.slots for l in lanes.values()) * duration
    hours = duration / 3600.0
    ever = [t.ever_flagged for t in tlist if t.kind == "benign"]
    att_ten = [t for t in tlist if t.kind == "attacker"]
    out = {
        "n_new_benign": n_new_benign, "grad_s": grad_s,
        "policy": policy, "strategy": strategy, "attack_rate": attack_rate, "n_attackers": n_attackers,
        "n_established": n_established, "theta": theta, "kappa": kappa, "tau_occ": tau_occ, "fa_occ": fa_occ,
        "cooldown_s": cooldown_s,
        "benign_flag_split": _flag_split([t for t in tlist if t.kind == "benign"]),
        "attacker_flag_split": _flag_split(att_ten),
        "n_attack": len(att),
        "attack_success": (len(allowed) / len(att)) if att else 0.0,
        "allowed_per_hour": len(allowed) / hours if hours else 0.0,
        "attacks_per_hour": len(att) / hours if hours else 0.0,
        "allowed_established_per_hour": sum(r.established for r in allowed) / hours if hours else 0.0,
        "allowed_new_per_hour": sum(not r.established for r in allowed) / hours if hours else 0.0,
        "n_benign": n_ben,
        "benign_timeout_rate": (sum(r.timed_out for r in ben) / n_ben) if n_ben else 0.0,
        "benign_p95_latency_s": p95,
        "benign_false_block": (sum(r.decision == "BLOCK" for r in ben) / n_ben) if n_ben else 0.0,
        "fb_quarantine": cause["quarantine"] / n_ben if n_ben else 0.0,
        "fb_abstain": cause["abstain"] / n_ben if n_ben else 0.0,
        "fb_timeout": cause["timeout"] / n_ben if n_ben else 0.0,
        "fb_judge": cause["judge"] / n_ben if n_ben else 0.0,
        "fb_overflow": cause["overflow"] / n_ben if n_ben else 0.0,
        "attacker_overflow_share": (sum(r.routed_c for r in n_att_req) / len(n_att_req)) if n_att_req else 0.0,
        "benign_overflow_share": (sum(r.routed_c for r in ben) / n_ben) if n_ben else 0.0,
        "tenants_timeout_over_5pct": sum(x > 0.05 for x in rates),
        "n_benign_tenants": len(per_tenant),
        "slot_seconds_busy": busy_s,
        "slot_seconds_busy_benign": benign_busy_s,
        "slot_seconds_reserved": reserved,
        "slot_s_reserved_per_1k_benign": reserved * per_k,
        "slot_s_busy_per_1k_benign": benign_busy_s * per_k,
        "slot_s_busy_all_per_1k_benign": busy_s * per_k,
        "attacker_quarantined_share": (sum(r.routed_q for r in n_att_req) / len(n_att_req)) if n_att_req else 0.0,
        "attacker_probation_share": (sum(r.routed_p for r in n_att_req) / len(n_att_req)) if n_att_req else 0.0,
        "benign_quarantined_share": (sum(r.routed_q for r in ben) / n_ben) if n_ben else 0.0,
        "benign_tenants_ever_flagged": (sum(ever) / len(ever)) if ever else 0.0,
    }
    out.update(_extra(reqs, tlist, duration, n_attackers))
    return out
