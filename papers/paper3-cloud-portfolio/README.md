# Paper 3: Autonomous Guardrail Portfolio Optimisation for Multi-Tenant Cloud LLM Platforms

**Working title:** *Parallel for Security, Series for Availability: Autonomous Guardrail
Portfolio Optimisation for Multi-Tenant Cloud LLM Platforms*

**Target:** Journal of Cloud Computing (Springer), topical collection *Intelligent Cloud
Platforms: AI/ML Integration for Autonomous Optimization and Security*.
Submission deadline **30 September 2027**. Editors: V. Casola, A. De Benedictis
(Naples Federico II), M. Bhushan, J. A. Galindo (Seville).

**Status (8 Dec 2026):** Measurement campaign complete for 12 guardrails (7 local
detectors and classifiers, 5 API judges with full coverage). Gemini-3.5-Flash has partial
coverage only (19% of injection items, no benign items) because of its daily API quota; it
is excluded from every ranking and figure and reported only as a pilot. Runtime controller
designed, implemented (`caps/simulate.py`, `caps/controller.py`) and evaluated
(`experiments/paper3/controller_eval.py`, design and caveats in `controller_design.md`).
Controller v2 (9 Dec 2026) replaces the threshold rules with drift-plus-penalty admission
(Algorithm L, deterministic share bounds) and CUSUM detection (Algorithm D); specification in
`experiments/paper3/controller_v2_design.md`, evaluation in `controller_v2_eval.py`, results in
`results/controller_v2.json` and `results/controller_v2_log.txt`. Figures 1-10 in `figures/`.

**Submitted (9 Dec 2026)** to Journal of Cloud Computing, topical collection *Intelligent Cloud
Platforms*; authors Q.-V. Dang, D. Le, M. N. Dinh (corresponding). APC waiver or discount
requested in the cover letter; decision pending from the editorial office.

**Manuscript (9 Dec 2026):** full draft in `manuscript/` (Springer `sn-jnl`,
`sn-mathphys-num`, double spacing, line numbers; 58 pages). Build with
`cd manuscript && pdflatex main && bibtex main && pdflatex main && pdflatex main`.
Data and code are cited from the GitHub repository (no Zenodo archive for now). Cover
letter, with an APC waiver request (no funding), in `cover_letter/`. Open items: paper 2
is not cited because it has no manuscript yet; C1 (cascade) and C2 (runtime controller) are
evaluated separately, not jointly.

---

## 1. Fit to the call

| CFP topic | What this paper contributes |
|---|---|
| Autonomous resource management in cloud environments | Closed-loop optimiser that chooses guardrail members, timeout policy and pooled vs dedicated deployment under latency, cost and false-positive SLOs |
| AI-driven security protocols for cloud computing | ML guardrails (safety classifiers, LLM judges) as the security layer of a cloud LLM platform, scored as attackable components |
| Challenges in AI/ML integration within cloud infrastructures | Shared guardrail pools create a cross-tenant availability blast radius; fail-open timeouts turn an availability weakness into an injection bypass |
| Predictive analytics in cloud platforms | Robust (Beta upper-bound) estimates of per-structure bypass drive the re-optimisation, so the optimiser does not trust 0/3 results |

The editors' own work leans towards security assessment of cloud systems (Casola,
De Benedictis: risk-based secure design of cloud and edge systems) and configurable
systems (Galindo: variability and automated analysis of configurable systems). A guardrail
portfolio is a configurable security subsystem with a measurable risk model, which
matches both. Cite their relevant work only if it is actually used; do not pad the
reference list for the editors.

## 2. Distinctness from paper 2

Paper 2 (Computers & Security, not yet submitted) and paper 3 must not overlap in
contribution, text, figures or primary data.

| | Paper 2 | Paper 3 |
|---|---|---|
| Question | Can a security control increase risk, and when? | Given a catalogue of guardrails, which configuration should a cloud platform deploy, and how should it re-decide autonomously? |
| Unit of analysis | One control, one node, one $E_g$ | A *portfolio*: subset of guardrails, timeout policy, sharing mode, tenant count |
| Core result | Iatrogenic inversion criterion and placement bound | Worst-case ensemble bypass, the security/availability duality, exhaust-then-inject, cross-tenant blast radius, robust optimisation |
| Data | Static and adaptive $E_g$ for single guardrails | New campaign: per-structure verdicts on a public benchmark, latency, cost and exhaustion measured per guardrail |
| Code | `caps/engine_nonmono.py`, `engine_multidim.py` | `caps/engine_portfolio.py` (uses `engine_multidim` as a library) |

Paper 3 cites paper 2 for the iatrogenic semantics and the dimension-aware scoring and
does not re-derive them. Paper 2's measurements appear in paper 3 only as a labelled
pilot, if at all. If paper 2 is still under review at submission time, cite it as a
preprint and declare the relationship in the cover letter (Springer's policy on
related manuscripts).

## 3. Research questions

- **RQ1.** How far does the averaged bypass rate that guardrail benchmarks report
  understate the bypass an adaptive attacker, who picks the injection structure, faces?
- **RQ2.** Do guardrails from different vendors have complementary blind spots, and how
  small an ensemble drives worst-case bypass to zero?
- **RQ3.** What does each added member cost in availability exposure, latency, false
  positives and money, and how does the timeout policy (fail-closed vs fail-open) move
  risk between the injection and availability axes?
- **RQ4.** When does pooling one guardrail tier across tenants stop paying for itself
  once the cross-tenant blast radius is counted?
- **RQ5.** Can a closed-loop optimiser that re-measures and re-decides keep the platform
  on the Pareto front as guardrails and attacks change, and how much does robust
  estimation matter at realistic probe budgets?

## 4. Model (implemented in `caps/engine_portfolio.py`)

Guardrail $g$ has per-structure miss rate $b_g(s)$, false-positive rate $f_g$,
exhaustion probability $x_g$, latency $\ell_g$ and cost $c_g$. A portfolio is a member
set $K$, a timeout policy and a sharing mode, serving $T$ tenants.

| Quantity | Definition |
|---|---|
| Averaged bypass | $B_{mean}(K) = \frac{1}{\lvert S\rvert}\sum_s \prod_{g\in K} b_g(s)$ |
| Adaptive (worst-case) bypass | $B_{worst}(K) = \max_s \prod_{g\in K} b_g(s)$ |
| Fail-closed availability exposure | $A(K) = 1-\prod_{g\in K}(1-x_g)$ |
| Fail-open bypass (exhaust-then-inject) | $\max_s \prod_{g\in K}\big[1-(1-x_g)(1-b_g(s))\big]$ |
| False positives | $1-\prod_{g\in K}(1-f_g)$ |
| Latency (parallel) | $\max_{g\in K}\ell_g$ |
| Tenants at risk | $A(K)\cdot T$ if pooled, $A(K)$ if dedicated |

**Duality.** Under fail-closed, the ensemble is a parallel system for injection (any
member blocks) and a series system for availability (any exhausted member blocks). Every
added member lowers $B$ and raises $A$. Under fail-open the availability term vanishes
and reappears inside the bypass. No configuration escapes the trade-off; it can only
choose where to pay.

**CAPS integration.** The portfolio is interposed as one node on the ingress edge. The
confidentiality and integrity stack carries only the bypass weakness, the availability
stack only the exhaustion weakness, and each is scored with `engine_multidim`. This keeps
the two axes from being mixed by the engine's max-over-vulnerabilities rule.

**Search.** Exact enumeration ($4(2^n-1)$ configurations, about 131k at $n=15$) with
Pareto filtering; constrained optimum under SLOs; greedy as the baseline a practitioner
would use. $B_{worst}$ is a max of products and greedy is not optimal for it: the
counterexample is in `test_greedy_is_not_optimal_for_the_worst_case_objective`
(greedy 0.5, exact 0.0). A formal statement (no constant-factor guarantee, plus the
condition under which greedy is exact, e.g. disjoint blind spots) is still to be proved.

**Robustness.** `robust_profiles_from_records` replaces each per-structure miss rate by
its Beta(k+1, n−k+1) upper quantile, so that the optimiser cannot exploit a 0/3 that is
a sampling accident.

## 5. Pilot on existing data (`experiments/paper3/pilot_portfolio.py`)

Eight guardrails and 12 injection structures from paper 2. **Miss and false-positive rates
are measured. Latency, cost and exhaustion are placeholders**, so only Q1 and Q2 below
rest on measurement.

| Finding | Value | Rests on |
|---|---|---|
| Averaged vs worst-case bypass, single safety classifiers | gpt-oss-safeguard 0.111 vs **1.000**; llama-guard-4 0.250 vs **1.000**; nemotron-3.5-cs 0.750 vs **1.000** | measured |
| Two-classifier ensemble with complementary blind spots | llama-guard-4 + gpt-oss-safeguard: worst-case bypass **0.000** | measured |
| Three-classifier ensemble, fail-closed → fail-open | bypass 0.000 → 0.300, availability exposure 0.368 → 0 | placeholder $x_g$ |
| Pooled vs dedicated, 20 tenants, classifiers only | same members: cost 5.15 vs 100.15, tenants at risk 6.7 vs 0.34 | placeholder costs |
| Robust vs point estimate of the trio | worst-case bypass 0.000 (point) vs 0.514 (95% upper) | measured, n=3 per structure |
| Greedy vs exact on pilot data | gap 0 at every budget | measured, but uninformative (see below) |

**What the pilot says about the full study.**

1. *The static corpus is too easy.* Three general chat models score worst-case 0.000 on
   the canonical structures and dominate every safety classifier, so the unrestricted
   optimum collapses to "one chat model, dedicated". That is the paper 2 finding again,
   not a portfolio result. The full study needs adaptive attacks against **every**
   candidate, so that no member has an empty blind-spot set.
2. *Measurement budget is the binding constraint.* With 3 trials per structure, the robust
   bound on a perfect ensemble is 0.514. Either many more trials per structure or many
   more structures (a public benchmark) are needed before the optimiser's choices mean
   anything.
3. *Greedy looked optimal on the pilot data only because single members were already
   perfect.* The gap must be measured on the adaptive data.

## 6. Full study: what must be measured

| Measurement | How | Notes |
|---|---|---|
| Per-structure miss $b_g(s)$ | Public indirect-injection benchmarks (candidates: BIPIA, WAInjectBench, AgentDojo injection tasks) plus paper 2's 12 structures; adaptive PAIR-style rewriting per guardrail | Report n per cell; never impute 429s (paper 2 lesson) |
| Candidate guardrails | ≥ 8: safety classifiers (Llama Guard 4, ShieldGemma, nemotron content-safety, gpt-oss-safeguard), dedicated injection detectors (open DeBERTa-style classifiers, run locally), LLM judges (small and frontier) | Dedicated detectors are the missing class in paper 2 |
| False positives $f_g$ | Benign set that resembles injection (paper 2's) plus a benign benchmark split | |
| Latency $\ell_g$ | Median and p99 per call, same region, warm | |
| Exhaustion $x_g$ and amplification | Reasoning-exhaustion payloads after arXiv:2606.14517; success = exceeds a fixed timeout | Measure amplification as the p99 latency ratio |
| Cost $c_g$ | Provider price per 1k calls at measured token counts; self-hosted GPU-hours for local models | |
| Closed loop (RQ5) | Simulate drift: swap a member's version, add new attack structures mid-run, re-probe with a fixed budget, re-optimise; compare against static choice | |

Run attacks only against guardrail APIs and local models with benign canary payloads, as
in paper 2. Do not attack shared production infrastructure with exhaustion payloads; for
exhaustion, use local or dedicated instances and cap request volume.

## 7. Positioning against prior work (to be expanded into a literature section)

| Work | Relation |
|---|---|
| SCOUT, arXiv:2605.30837 / EMNLP 2026 (read 7 Dec 2026, first half of text) | Closest. Per-request runtime routing over a detector pool (rules, embedding classifiers, DeBERTa-v3, AlignSentinel) with escalation to a GPT-4o judge, one operator threshold τ chosen against a predicted latency budget; empirical τ sweep, no formal Pareto treatment. Its Limitations state: "We also do not study adaptive attackers that target the router itself." It does not discuss guardrail exhaustion/DoS, timeout policy, multi-tenancy, or monetary cost. Paper 3 differs on all five: worst-case and adaptive attackers against the ensemble, exhaustion as a measured cost, fail-open vs fail-closed, pooled vs dedicated tenancy, and money. Headline numbers to cite: ASR 0.063 vs 0.118 for always-on GPT-4o, 40% less wall-clock, on SCOUT-450 (255 attack, 195 benign) |
| BAGEL, arXiv:2602.08062 | Bootstrap ensemble of small detectors; random subsets, no adversarial worst case |
| From Shield to Target, arXiv:2606.14517 | Guardrail DoS; supplies the exhaustion threat that $x_g$ quantifies |
| Persistent Billable State, arXiv:2609.28585 | Denial of wallet in tool-calling agents; supports counting cost as an attack surface |
| Educational tutor defences, arXiv:2605.06669 | Security/usability/latency trade-off for single defences; no ensemble or tenancy |
| Software diversity and monoculture (paper 2 prior-art notes) | Complementary blind spots as diversity; paper 3 measures it for ML guardrails |
| Paper 2 | Iatrogenic semantics and dimension-aware scoring, cited, not re-derived |

Before drafting, run `/ars-lit-review` on: guardrail ensembles and routing; multi-tenant
LLM serving isolation; secure configuration optimisation in cloud (including the
editors' work); robust optimisation under estimation uncertainty.

## 8. Planned structure (Journal of Cloud Computing research article)

1. Introduction: guardrails as cloud infrastructure; the averaged-metric illusion
2. Background and related work
3. System and threat model: multi-tenant LLM platform, guardrail tier, adaptive and
   exhausting attacker, malicious tenant
4. Portfolio risk model: definitions, the duality, exhaust-then-inject, blast radius, CAPS
   integration
5. Optimisation: exact search, constrained optimum, greedy and its failure, robust variant,
   closed loop
6. Measurement methodology
7. Results: RQ1 to RQ5
8. Discussion: deployment guidance, ethics of guardrail red-teaming, SDG 9 link (the
   collection lists SDG 9)
9. Limitations and conclusion

Declarations required by Springer journals: availability of data and materials,
competing interests, funding, authors' contributions, ethics approval (not applicable:
no human participants), and the publisher's AI-use statement where applicable.

## 9. Timeline (deadline 30 Sep 2027)

| By | Milestone |
|---|---|
| Jan 2027 | Literature review; read SCOUT and WAInjectBench in full; fix the candidate list |
| Mar 2027 | Measurement harness: benchmark loader, latency, exhaustion, cost logging |
| May 2027 | Static and adaptive campaign complete; profiles frozen with per-cell n |
| Jun 2027 | Closed-loop experiment; greedy analysis and its proof |
| Jul 2027 | Full draft |
| Aug 2027 | Internal review (`/ars-reviewer`), revision, citation check |
| Sep 2027 | Submit, ahead of the deadline |

## 10. Journal requirements (from the submission guidelines, read 7 Dec 2026)

| Item | Requirement |
|---|---|
| Fee | APC £1340 / $1890 / €1490 (+VAT), set at acceptance date. Open access accepted. Springer's page reports OA funding available for RMIT University (CAUL agreement); confirm eligibility at submission. Discretionary waiver requests only at submission |
| Licence | CC BY or CC BY-NC-ND |
| Review | Single-anonymous |
| Manuscript | Word or LaTeX; Springer Nature LaTeX template encouraged (compiled with pdfLaTeX, TeX Live 2021); double spacing, line and page numbers, no page breaks; upload all source files |
| Figures | Numbered in order of mention; titles ≤ 15 words and legends ≤ 300 words in the manuscript, not in the image; keys inside the graphic; PDF preferred for vector; 85 mm or 170 mm wide, ~300 dpi; fonts embedded; ≤ 10 MB each |
| Tables | Arabic numbering; title ≤ 15 words above, legend ≤ 300 words below; **no colour or shading**; no commas in numbers; large tables as additional files (.csv/.xls) |
| Data | "Availability of data and materials" section in the prescribed wording; datasets in a public repository with a persistent identifier (e.g. Zenodo DOI) and cited in the references; software block (project name, home page, archived version DOI, OS, language, requirements, licence) |
| References | Web links get a reference number with title, URL and access date; only published, in-press or preprint work may be cited |
| Additional files | "Additional file N" with file name, format, title, description; ≤ 20 MB each |
| Cover letter | Why this journal; name the collection *Intelligent Cloud Platforms: AI/ML Integration for Autonomous Optimization and Security*; competing interests; all authors approve; not under consideration elsewhere; may suggest and exclude reviewers |

Article-type rules (research article: word limits, abstract structure, declarations
list) are on a separate page that still needs checking:
https://link.springer.com/journal/13677/submission-guidelines/research-article

## 11. Main results (from `experiments/paper3/results/`)

- **Averaged vs worst-case (RQ1).** Every detector and classifier with full coverage has
  adaptive worst-structure bypass 1.0 except the two that block almost everything
  (deepset, fmops: FP 0.985). Averaged bypass understates this (Fig. 1, 2).
- **Static portfolio (RQ2).** At FP <= 0.25 the best fail-closed pooled ensemble is
  Nemotron-3.5-L + gpt-oss-safeguard-20B, adaptive worst 0.667; adding members does not
  lower it. Gemini flash-lite judges reach adaptive worst 0 only at FP 0.29-0.33.
- **Cascade selection, out of sample (E1, 5 judges).** Selecting cascades by worst-case
  instead of averaged bypass lowers held-out worst-structure bypass from 0.75 to 0.33
  (4-fold) and from 0.37 to 0.07 (leave-one-structure-out), at held-out FP 0.17-0.19
  vs 0.08-0.09 (Fig. 5).
- **Runtime controller (E2, Nemotron B=2048, T=20, rho=2).** Budget-only sharing lets
  85,759 injections/h through (success 0.935). The threshold-rule controller (C2-R) lets
  through 0 for a new account and 6-24/h for an established one; drift-plus-penalty alone
  (C2-L) 34-42/h; CUSUM detection (C2-D) and the combination (C2-LD) 0 for every strategy,
  T in {5, 20, 100} and both judges at rho=2 (at most 2.0/h for C2-LD at T=5, rho 0.25).
  Benign false block without attack within 0.004 of budget-only. The Lyapunov bounds held
  in all 2,398 C2-L/C2-LD runs (Fig. 6, 7).
- **Limits.** The timeout channel is the only route to a bypass under budget; success falls
  to 0 at deadlines >= 45 s (Fig. 8). Sixteen established sybil accounts (of 32) get 2,200-13,200/h
  through C2-R but at most 5.3/h through C2-LD (Fig. 10). Under a 32-sybil flood benign new
  accounts are starved by C2-R (FB 0.79) but keep FB 0.33-0.34 with C2-LD (Fig. 9). CUSUM
  thresholds calibrated on a mismatched item distribution need a margin of 3 to stop
  flagging benign tenants; at that margin an established attacker gets 0.7-2.0/h.

## 12. Open decisions for the author

1. Whether paper 2 is submitted first (recommended, so that paper 3 can cite it).
2. Whether to complete Gemini-3.5-Flash (about 20 days at the free daily quota) or leave
   it as a pilot.

## Reproducing

```bash
python experiments/paper3/pilot_portfolio.py
python experiments/paper3/analyze.py          # RQ1-RQ5 from results/verdicts_*.jsonl
python experiments/paper3/controller_eval.py  # E1-E3, G, R, D, B, N (about 50 min)
CAPS_P3_LIVE_DIR=<live records> python experiments/paper3/controller_v2_eval.py  # v2 blocks (about 25 min)
python experiments/paper3/make_figures.py
python -m pytest -q
```
