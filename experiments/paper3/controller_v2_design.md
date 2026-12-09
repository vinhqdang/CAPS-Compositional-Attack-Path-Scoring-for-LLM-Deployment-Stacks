# Controller v2: drift-plus-penalty routing and CUSUM detection

This note specifies two algorithms that replace the hand-set rules of the C2 controller
(EWMA cost and occupancy thresholds, probation lane), and the experiments that compare them
with it. The v1 controller and its results stay as they are (`controller_design.md`,
`results/controller.json`); v2 adds policies and a separate driver.

## 1. Algorithm L: drift-plus-penalty routing (policies `lyap`, `lyap-cusum`)

Lanes: the shared lane S (W slots, open: timeouts ALLOW, FIFO); an overflow lane C (closed,
deficit round robin over tenants, quantum 5 s); for `lyap-cusum` also the quarantine lane
(closed, w_q slots). Total reserved slots equal those of `controller`:
`lyap` has |C| = w_q + max(2, ceil(0.1 W)); `lyap-cusum` has |Q| = w_q and |C| = max(2, ceil(0.1 W)).

State per tenant i:

- `what_i` (predicted service seconds per request): EWMA with alpha of the service seconds the
  tenant actually consumed (charged at release, partial at a deadline cancellation, as the v1
  cost monitor but in seconds for every judge). Initial value: the deadline D (pessimistic
  prior: a request holds a slot for at most D seconds). The EWMA is not floored.
- Predicted work used by the rule: `what_used_i = max(what_i, w_floor)` with
  `w_floor = 0.5 * sbar`, sbar the mean benign service seconds of the budgeted workload. The floor
  keeps admissions from becoming free when an account's recent outcomes are fast (for example
  budget abstentions), which would otherwise let the virtual queue grow without bound per admission.
  `what_used_i` is what enters `Qw` and the admission test, and `what_min` is taken over it.

Virtual queues (slot-seconds, excess of S-lane work over a share). There are two kinds:

- Class queue `Z_new`: one queue for all accounts that are not established, whatever their
  number. Its drain rate is `f_new = (1 - delta) * W * beta / (N_est + beta)` while at least one new
  account is active, and zero otherwise, where `N_est` is the number of active established accounts
  (weight 1 each) and `beta = 0.1` is the total weight of the new class (not a weight per account).
  Drained lazily with its own time stamp.
- Own queue `Z_i` for each established account i, drained at
  `f_i = (1 - delta) * W / (N_est + beta * [a new account is active])`, lazily, with its own time
  stamp `zt_i`.

Active accounts. An account is active if it has an arrival in the last tau_occ = 60 s. A registered
account counts with the class it was registered in. A graduated account is re-registered as
established at its graduation. An account whose last arrival has expired (pruned) is not counted when
it releases or drops a request: a class request of a pruned account does not make the class active,
and an own-queue request of an established account counts that account, so its denominator is at least
one. `delta = 0.1`.

Reservation accounting. Admission reserves the deadline, not the predicted work:

- At admission to S, the request's queue (`Z_new` or `Z_i`) gains `reserved = D`. The request also
  records `charged = what_used`, which is what enters `Qw`.
- At release of an S request that ran for `consumed` seconds (`consumed <= D`), the queue loses
  `D - consumed`: `Z = max(0, Z - (D - consumed))`. The net charge of a completed request is therefore
  its consumed seconds.
- At a drop of an S request that never started, the queue loses `D`: `Z = max(0, Z - D)`.

Each queue's drain, at its own rate, is applied before any admission, release or drop correction on
that queue. The drain uses the rate in force when the drain is applied, over the interval since the
queue's previous drain. The applied drain is recorded (`share_integral_new` for `Z_new`,
`share_integral_max_own` for the largest own queue); it is at most the rate times the elapsed time.

Graduation. A new account that has run for grad_s seconds without a flag becomes established. This
applies to every policy: a policy without a monitor never flags, so its new accounts graduate after
grad_s. A graduated account is charged to its own queue from then on, starting at zero; its earlier
class reservations are released against `Z_new` when they complete or drop.

Global state: `Qw` = sum of `charged` over requests queued (not started) in S, so it accumulates
`what_used`, not `D`. `Z_max` is the largest level over all queues; `Z_new_max` the largest level of
`Z_new`.

Rule, at each arrival of tenant i (after the drain of the queue i is charged to):

    if lyap-cusum and i is flagged:                        route to quarantine lane
    elif what_used_i * Qw + D * Z_q <= V:                  route to S; Z_q += D, Qw += what_used_i when queued
    else:                                                  route to C

where `Z_q` is `Z_new` for a new account and `Z_i` for an established one. The same expression, with
the drained level the account would see, is the quiet test of an adaptive attacker (section 3). For a
CUSUM policy a flagged account is never quiet.

Trust-dependent timeout verdict. A request admitted to S by a new account has a closed verdict: if it
times out in S, or is dropped there before it starts, the decision is BLOCK. An established account's
S-lane request keeps the open verdict (ALLOW). The budgeted verdict for judge abstentions is BLOCK
under both, so the difference is confined to timeouts. Timeouts of new-account requests are counted
under the `timeout` false-block cause, as before.

The justification is the security/availability duality applied per trust class. Failing open (ALLOW on
timeout) is safe only where the account has a record that makes a missed judgement unlikely to be the
attack itself. A new account has no record, so a timeout cannot be told apart from a judge that was
evaded by load, and it fails closed. An established account has a history, so the same timeout is
treated as an availability event and fails open. The cost falls on benign new accounts whose requests
time out in S; it is measured as the `timeout` false-block cause in the V2-E2 and V2-G tables.

`V = kappa_V * W * D * sbar`, sbar the mean benign service seconds of the (budgeted) workload,
kappa_V = 0.5 by default. For a typical benign request (`what = sbar`, `Z = 0`) the rule admits to S
while `Qw / W <= kappa_V * D`, so kappa_V is the admitted queueing wait as a fraction of the deadline.

Derivation. Slotted model, per-request penalty 1 for routing to C. Lyapunov function
L = (Qw^2 + sum over queues Z_q^2) / 2. An admission to S adds w = what_used to Qw and D to Z_q, so the
drift term of L on admission is w * Qw + D * Z_q plus a quadratic term in (w, D) that does not depend on
the state. Minimising drift plus penalty per request, with the penalty V for routing to C, admits to S
iff w * Qw + D * Z_q <= V, which is the rule above.

Guarantees (slotted model; proofs in the manuscript). Let `w_floor <= D`, which holds because the floor
is half of the mean benign service time and the deadline exceeds it. Since `what <= D` (an EWMA of
consumed seconds, started at D), `what_used <= D`.

- (G1, deterministic, any arrival sequence) `Qw(t) <= V / w_floor + D` and `Z_q(t) <= V / D + D` for
  every queue q. An admission needs `what_used * Qw + D * Z_q <= V` with `what_used >= w_floor` and
  `D * Z_q <= V`, so before the admission `Qw <= V / w_floor` and `Z_q <= V / D`; the admission adds at
  most `what_used <= D` to Qw and exactly `D` to Z_q. Releases and drops only lower the levels. The
  simulator reports `g1_bound_q = V / w_floor + D` and `g1_bound_z = V / D + D`; `g1_bound` equals
  `g1_bound_q` for compatibility.
- (G2, deterministic, any arrival sequence, attackers included) Let `C(t)` be the S-lane seconds
  consumed by requests charged to a queue, released by t, and `I(t)` the applied drain of that queue.
  Each released request has net charge equal to its consumed seconds, so
  `C(t) = Z(t) - (reserved in flight) + I(t) <= I(t) + V / D + D`.
  For the class, `I_new(t) <= int_0^t f_new`, and `f_new <= (1 - delta) W` (equality with no
  established account; zero when no new account is active). So the class consumes at most
  `(1 - delta) W t + V / D + D` seconds, however many new accounts there are. For an established account
  i with its own queue, `C_i(t) <= I_i(t) + V / D + D` and `I_i(t) <= int_0^t f_i`. The simulator reports
  the slacks `g2_slack_new = share_integral_new + V / D + D - (attacker class seconds)` and the minimum
  over attacker accounts of `share_integral_i + V / D + D - (attacker own seconds)`, which must be >= 0.
- (G3, stochastic arrivals i.i.d. over slots) time-average penalty <= optimum + B / V, with
  `Qw`, `Z` = O(V): the [O(1/V), O(V)] trade-off.


## 2. Algorithm D: CUSUM detection (policies `controller-cusum`, `lyap-cusum`)

Two one-sided log-likelihood-ratio CUSUM statistics per tenant, read at arrivals (causal).

- Cost: an observation at each release of any lane (same samples as the v1 cost monitor, in
  seconds): `z = (ln max(x, 1e-3) - mu0) / sd0`, mu0 and sd0 the mean and standard deviation of
  `ln max(service_s, 1e-3)` over the calibration workload's benign outcomes. Increment for
  N(0,1) versus N(dc,1): `dc * z - dc^2 / 2`, dc = 1. `Sc = max(0, Sc + inc)`.
- Rate: an observation at each arrival after the first: gap g since the tenant's previous
  arrival. Increment for an exponential gap at rate lambda0 versus r * lambda0:
  `ln r - (r - 1) * lambda0 * g`, r = 2, lambda0 = the benign per-tenant rate of the history.
  `Sr = max(0, Sr + inc)`.
- Alarm when `Sc > hc` or `Sr > hr` at an arrival; the statistic that alarmed is reset to 0. The
  flag uses the v1 cooldown (cleared after cooldown_s without an alarm).
- Calibration: hc, hr are the (1 - fa) quantiles of each benign tenant's maximum of the
  (never-reset) statistic over a calibration run, pooled over tenants and runs (same calibration
  runs as v1). Under the Gaussian and exponential models, Lorden's bound gives ARL0 >= e^h
  observations, and CUSUM minimises Lorden's worst-case detection delay among tests with the
  same ARL0 (Moustakides 1986); the bound is reported next to the calibrated h, and the
  empirical false-alarm rate is measured.
- `controller-cusum` is `controller` (probation lane, DRR shared lane, quarantine) with the two
  EWMA monitors replaced by the two CUSUM statistics.

## 3. Adaptive attackers against v2

A white-box attacker knows the state the policy reads.

- For `lyap`: an account is quiet when its next request would go to S:
  `(Qw + Z_i) * what_i <= V` (after the drain).
- For CUSUM policies: quiet when sending now does not raise an alarm:
  `Sr + inc_r(g) <= hr` and `Sc + (h_i + 1) * inc_c(z_att) <= hc`, with h_i the account's busy slots
  and z_att the standardised log of the median service of the attack pool.
- `lyap-cusum`: both.
- `max_unflagged` waits wait_s while not quiet; `low_and_slow` sends a benign item while not
  quiet. The other strategies do not read state.

## 4. Experiments (driver `controller_v2_eval.py`, output `results/controller_v2.json`)

Same workloads, deadline, duration, benign rate, seeds and calibration as v1.

- V2-E2: both judges, T in {5, 20, 100}, policies budget-only, dedicated, controller,
  controller-cusum, lyap, lyap-cusum; new attacker (5 strategies, rho in {0.25, 0.5, 1, 2},
  5 seeds), established attacker (steady, low_and_slow, max_unflagged, 3 seeds), no attack.
  v1 policies are rerun with the same seeds; their rows must equal `controller.json`.
- V2-G: sybil accounts, T = 20, n in {1, 4, 8, 16, 32}, new accounts, and k of 32 established.
- V2-V: kappa_V in {0.1, 0.25, 0.5, 1, 2, 4} for lyap (Nemotron and gpt-oss, T = 20): C-routing
  share, max Qw, max Z_i and the G1 bound, benign false block, attack success.
- V2-CUSUM: calibrated h, Lorden bound e^h, empirical benign false-alarm rate, detection delay
  of a steady attacker (time from its first arrival to its first flag).
- V2-R: half-split calibration with margins {1, 1.25, 1.5} on hc and hr.
