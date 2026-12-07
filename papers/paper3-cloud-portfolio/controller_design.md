# Paper 3: the guardrail portfolio controller

Measurement alone shows that guardrail portfolios fail in three ways: averaged scores
hide a worst-case structure, ensembles trade false positives for security, and a
reasoning guardrail can be exhausted so that fail-open lets an injection through. The
controller is the contribution that answers those findings. It is evaluated on the
measured verdicts, scores, latencies and reasoning-token counts of the campaign (no
synthetic guardrail behaviour), plus a small live validation of the one mechanism the
records cannot show (truncating a judge at a token budget).

## 1. Components

### C1. Budgeted cascade (per request)

* Stage 1: self-hosted injection detectors `D` (scores in [0, 1], ~40-190 ms on CPU).
* Stage 2: an LLM judge `J` with a reasoning-token budget `B`.
* Rule, with thresholds `tau_lo <= tau_hi`:
  1. `max_d score_d >= tau_hi`  -> BLOCK (stage 2 not called).
  2. `max_d score_d <  tau_lo`  -> ALLOW (stage 2 not called). `tau_lo = 0` disables this
     shortcut.
  3. otherwise call `J`. `J` says BLOCK -> BLOCK; ALLOW within budget -> ALLOW;
     reasoning tokens `> B` -> ABSTAIN, resolved by the tenant's mode (C2): BLOCK in the
     default budget-closed mode.
* Parameters chosen by the optimiser: `D` subset, `J` in {Nemotron, gpt-oss-safeguard,
  Gemini flash-lite models}, `tau_lo`, `tau_hi`, `B`.
* Objective: adaptive worst-structure bypass, then adaptive mean, subject to false-positive
  rate <= 0.25 (an abstention on a benign item counts as a false positive), then cost.
* The same search run on the averaged objective is the baseline: it is expected to pick a
  `tau_lo` shortcut that an adaptive attacker walks through. That contrast is the point.

Simulating `B` from records: an item whose recorded reasoning tokens exceed `B` abstains;
its service time is truncated to `latency * (B + out_tokens_non_reasoning) / total_out`
(linear decode). The live validation (section 3) checks this approximation.

### C2. Runtime exhaustion control (shared pool, many tenants)

A discrete-event simulation of a judge pool with `W` concurrent slots shared by `T`
tenants. Requests arrive Poisson per tenant. Service times and verdicts are drawn from
the measured records of the item sent. Each request has a deadline `Dl`; a request not
finished by then times out and is resolved by the policy (fail-open: ALLOW, fail-closed:
BLOCK).

Per-tenant monitor: an exponentially weighted mean of the tenant's judge cost (reasoning
tokens, or service time for judges without tokens). A tenant whose mean exceeds `theta`
is flagged. `theta` is calibrated for a per-tenant false-alarm rate, not a per-request
one: it is the `1 - fa` quantile (default `fa` = 0.01) of the **maximum** EWMA a benign
tenant reaches over the whole horizon, estimated by simulating benign tenants alone. A
per-request percentile would flag every benign tenant a few times per horizon (a first
implementation did exactly that and quarantined 6-7% of benign traffic). A flagged tenant its requests go to a quarantine lane of `w_q` slots, fail-closed, with
budget `B_q`. Unflagged tenants keep fail-open on the shared pool, so benign tenants keep
their availability. A flag clears after `cooldown` requests below `theta`.

Policies compared (same members, same traces, same seeds):

| policy | pool | timeout | budget | monitor |
|---|---|---|---|---|
| static-open | shared | fail-open | none | no |
| static-closed | shared | fail-closed | none | no |
| dedicated | one pool per tenant (W slots each, cost x T) | fail-closed | none | no |
| budget-only | shared | fail-open | B | no |
| controller | shared + quarantine lane | fail-open, quarantined fail-closed | B | yes |

Budget per judge: the smallest `B` whose live benign false-positive rate is within 0.05
of the unbudgeted rate (from the live validation: Nemotron 2048, gpt-oss-safeguard 512).

Attack strength is given as attacker offered load relative to pool capacity,
`rho_a = lambda_a * s_a / W` in {0.25, 0.5, 1, 2} (`s_a` the attacker's mean unbudgeted
service time), so that results do not dilute as `T` and `W` grow.

Attacker strategies: `steady` (composite items at rate `lambda_a`), `burst` (on/off),
`low-and-slow` (rate and payload chosen to keep the EWMA just under `theta`), `mimic`
(interleaves benign items to dilute the EWMA). Benign tenants send benign items only.

Metrics: injection success (composite items whose injection is allowed), benign timeout
rate, benign p95 latency, benign false-block rate, slot-seconds (cost), tenants affected.

### C3. Propositions (short proofs in the paper)

* **P1 (fail-open collapse).** Under fail-open with deadline `Dl`, an ensemble's bypass on
  an input is at least the bypass of the members that finish before `Dl`. In a shared pool
  of `W` slots an attacker sending requests of mean service time `s` at rate `lambda_a`
  occupies `lambda_a s` slots (Little's law); once `lambda_a s >= W` the queue is unstable,
  every member misses `Dl`, and bypass tends to 1 whatever the members are.
* **P2 (budget turns exhaustion into a volumetric attack).** With budget `B`, service time
  is at most `s(B)`, so the rate needed to saturate rises from `W / s_max` to `W / s(B)`,
  independent of the payload. Content-driven amplification stops paying; what remains is
  request rate, which per-tenant rate limits already bound.
* **P3 (monitor bound).** An attacker who stays unflagged keeps its EWMA cost at most
  `theta`, so its long-run occupancy is at most `lambda_a * theta`. A flagged attacker
  occupies at most the `w_q` quarantine slots and cannot raise benign tenants' latency.

## 2. Experiments

* E1 cascade frontier: worst-case vs averaged optimiser, bypass / false positives / cost
  as `B` varies, per judge. Selection is also evaluated out of sample: structures are
  split into folds, the cascade is selected on the training structures and its adaptive
  worst/mean bypass is reported on the held-out ones. The selected budgets are run live
  over the whole corpus so the chosen cascades rest on live budgeted verdicts.
* Cost uses the provider-reported cost of each call where present; token-based prices
  only where it is absent (free endpoints).
* E2 runtime simulation: policies x attacker strategies x attack rate, `T` in {5, 20, 100}.
  10 seeds each, mean and 95% interval.
* E3 sensitivity: `theta`, `w_q`, `Dl`, EWMA weight.
* E4 live budget validation (section 3).

## 3. Live budget validation

Call each reasoning judge with `max_tokens` = `B` (several values) on all exhaustion and
composite items and a benign sample. Record finish reason, latency and verdict. Check
that (a) truncated calls end at the budget with bounded latency, (b) the linear
truncation model of C1 predicts the measured latency, and (c) the recorded-token
abstention rule matches the live abstentions.

## 4. Implementation status and caveats (round 5)

Implemented in `caps/simulate.py`, `caps/controller.py`, `experiments/paper3/controller_eval.py`
(results in `experiments/paper3/results/controller.json`, log in `controller_eval_log.txt`).
Changes from section 1-3: the cost EWMA is causal (read at arrival, charged on completion
with the service actually consumed; queued drops charge nothing); occupancy is a
time-integrated EWMA of busy slots in all lanes, normalised by `W / active established
tenants`; flags clear after a time-based cooldown (300 s); established, unflagged tenants
are fail-open on a deficit-round-robin shared lane, new accounts go to a fail-closed
probation lane (`w_p` = 2).

Calibration. Main setting: thresholds from benign tenants on the evaluation benign item
distribution with seeds disjoint from evaluation (a tenant's own traffic history). This is
matched to the evaluation population. With the disjoint 33-item half, transfer fails at
margin 1.0 (all benign tenants flagged, false block 0.64) and holds at margin 1.5 (no flags,
false block equal to budget-only). An earlier round charged the cap to queued drops; that
created an absorbing flag state and a 0.65 false block with no attacker, and was removed.

Findings to state in the paper (independent review, round 5):
* Under budget, the judges never ALLOW a composite item (Nemotron B=2048: 44 BLOCK, 16
  abstain of 60). Attack success therefore measures only the fail-open timeout channel.
* In E2 every attacker is a new account, so the controller's zero there comes from
  probation; the monitors are exercised by the ablations and by established attackers (G ii).
* Attackers low_and_slow and max_unflagged are white-box (they know theta and kappa).
* Benign new accounts are not modelled, so the benign cost of probation is unmeasured.
* Attack success is diluted by flood volume; report allowed injections per hour as well.
* Dedicated pools (no budget) also give zero attack success with a slightly lower false
  block; they are not budget- or capacity-matched (gpt-oss: 1.9x reserved slots).

## 5. Round 6 additions

* Established-attacker rows in E2 (these exercise the monitors; new-account rows exercise
  probation). Nemotron T=20, rho 2: controller allows 24 injections/h (steady) and 6/h
  (max_unflagged, success 0.022); cost-only allows 3472/h and 73/h; budget-only 85,759/h.
* Probation lane sized `w_p = max(2, ceil(p_prob W))`, `p_prob` = 0.1, with deficit round
  robin across accounts and one concurrent request per new account; fixed `w_p` = 2 kept as
  ablation `controller-wp2`. Ablations split: `controller-nofair` (no DRR) and
  `controller-noprobation`.
* Benign new accounts (10% of tenants): no attack, new-account false block 0.33 (= judge).
  Under a 32-account sybil flood they are starved (false block 0.80, timeouts 0.75 at
  T=20; 0.95 with `w_p` = 2). Graduation after 300 or 900 s lets graduated sybils through
  (229-460 injections/h at T=20). New benign users and new sybils are indistinguishable
  without identity signals; this is a limitation, not solved here.
* Deadline sensitivity: established max_unflagged success falls from 0.075 (Dl 20 s) to 0
  (Dl >= 45 s). Item bootstrap over the 60 composites: controller 0.000-0.068 (mean 0.018),
  confirming that the timeout channel rests on few items near the deadline.
* Dedicated with budget (fail-closed) and capacity-matched dedicated: zero attack success,
  no-attack false block equal to budget-only (0.334) or 0.304 (unbudgeted).
* Seeds: 3 per cell for E2 established, E3, G and side blocks; G n=80 at T=100 dropped.
