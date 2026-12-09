"""Paper 3 controller evaluation: E1 cascade search (in-sample and out-of-sample), E2 runtime
policies (attack and no-attack rows), E3 monitor sensitivity, a margin robustness block with
calibration on the disjoint calibration half, and G sybil accounts.

Calibration setting (main): thresholds come from the benign tenants' own traffic history, i.e.
benign items from the evaluation distribution, with calibration seeds disjoint from evaluation
seeds. Items are not held out for calibration in the main setting. The 33/33 held-out split is
used for the robustness block only.

Reads results/corpus.json, the verdict records and budgeted live records (directory from
CAPS_P3_LIVE_DIR, default results/) and results/prices.json. Writes results/controller.json
and prints compact tables. Section 3 of the design (live budget validation) is run by
budget_validation.py, not here.

Run:
    CAPS_P3_LIVE_DIR=<dir> python experiments/paper3/controller_eval.py
"""

import json
import math
import multiprocessing as mp
import random
import os
import sys
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

from caps.controller import (  # noqa: E402
    DETECTORS,
    MAX_FP,
    best_per_budget,
    choose_budget,
    eligible_judges,
    injection_structures,
    live_benign_check,
    load_budget_records,
    load_records,
    out_of_sample,
    provider_cost_ratio,
    search_cascades,
    select,
    structure_folds,
)
from caps.simulate import (  # noqa: E402
    BUDGETED, CALIBRATION_SAMPLES, CONTROLLERS, P_PROB, POLICIES, STRATEGIES, Workload, calibrate, quantile,
    simulate,
)

RES = os.path.join(HERE, "results")
E2_POLICIES = tuple(p for p in POLICIES if p not in ("controller-wp2", "controller-cusum", "lyap", "lyap-cusum"))  # wp2: new-benign block only; v2 policies in controller_v2_eval.py
NEMO = "nvidia/nemotron-3.5-lightning:free"
GPT = "openai/gpt-oss-safeguard-20b"
SHORT = {NEMO: "Nemotron-3.5-L", GPT: "gpt-oss-safeguard-20B", "meta-llama/llama-guard-4-12b": "Llama-Guard-4"}
E2_JUDGES = (NEMO, GPT)
LIVE_BUDGETS = (512, 1024, 2048)
SENS_BUDGET = (NEMO, 1024)  # sensitivity row for Nemotron at B=1024
E2_TENANTS = (5, 20, 100)
E2_RHO = (0.25, 0.5, 1.0, 2.0)
E2_SEEDS = int(os.environ.get("CAPS_E2_SEEDS", 5))
E2_DEADLINE = 30.0
E2_DURATION = 1800.0
BENIGN_RATE = 0.5
ALPHA = 0.1
FA = 0.01  # cost monitor false-alarm rate per benign tenant
FA_OCC = 0.01  # occupancy monitor false-alarm rate per benign tenant
TAU_OCC = 60.0
W_Q = 2
W_P = 2
COOLDOWN_S = 300.0
QUANTUM_S = 5.0  # deficit round robin quantum (seconds of judge service per turn)
WAIT_S = 1.0  # max_unflagged attacker waits this long before re-checking its readings
E2_EST_SEEDS = int(os.environ.get("CAPS_E2_EST_SEEDS", 3))  # established-attacker and sensitivity seeds
EST_STRATS = ("steady", "low_and_slow", "max_unflagged")
BOOT_N = 5  # item-bootstrap resamples of the composite attack pool
BOOT_POLICIES = ("budget-only", "controller", "controller-noprobation", "dedicated")
DEADLINES = (20.0, 30.0, 45.0, 60.0)  # Dl, seconds
DEADLINE_POLICIES = ("budget-only", "controller", "controller-noprobation", "dedicated")
DEADLINE_STRATS = ("steady", "max_unflagged")
NEW_FRAC = 0.1  # share of benign tenants that are new accounts
NEW_SYBIL_N = 32  # sybil accounts in the new-account attack case
NEWBEN_COMBOS = (("controller", None, "controller"),
                 ("controller", 300.0, "controller grad=300"),
                 ("controller", 900.0, "controller grad=900"),
                 ("controller-wp2", None, "controller-wp2"),
                 ("controller-wp2", 300.0, "controller-wp2 grad=300"),
                 ("controller-wp2", 900.0, "controller-wp2 grad=900"),
                 ("controller-noprobation", None, "controller-noprobation"))
GRAD_S = (300.0, 900.0)  # graduation times for new benign accounts, seconds
E3_FA = (0.001, 0.01, 0.05)
E3_FA_OCC = (0.001, 0.01, 0.05)
E3_TAU = (30.0, 60.0, 120.0)
E3_PPROB = (0.05, 0.1, 0.2)  # probation share of the shared pool
E3_COOL = (60.0, 300.0, 900.0)
E3_STRATS = ("steady", "low_and_slow", "mimic", "max_unflagged")
E3_RHO = (1.0, 2.0)
E3_TENANTS = 20
E3_SEEDS = int(os.environ.get("CAPS_E3_SEEDS", 3))
G_SEEDS = int(os.environ.get("CAPS_G_SEEDS", 3))
ROBUST_MARGINS = (1.0, 1.25, 1.5)  # threshold multipliers for theta and kappa, robustness block
ROBUST_STRATS = ("steady", "low_and_slow", "max_unflagged")
G_RHO = (0.25, 0.5, 1.0)
G_STRATS = ("low_and_slow", "steady")
G_POLICIES = ("controller", "controller-noprobation")
G_T20_N = (1, 4, 8, 16, 32)
G_T100_N = (1, 8, 32)  # n=80 dropped for runtime (round 6)
G_K = (1, 2, 4, 8, 16)
G_K_N = 32  # accounts in the established-compromise case
HOLDOUT_SEED = 0
N_FOLDS = 4
FOLD_SEED = 0
T_CRIT = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262}


def name(m):
    return SHORT.get(m, m.split("/")[-1])


def mean_ci(xs):
    n = len(xs)
    if n == 0:
        return None, None
    m = sum(xs) / n
    if n == 1:
        return m, 0.0
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return m, T_CRIT.get(n - 1, 1.96) * sd / math.sqrt(n)


def fmt_ci(m, h, d=3):
    return "-" if m is None else f"{m:.{d}f}±{h:.{d}f}"


def _flat(c):
    keep = ("label", "detectors", "judge", "tau_lo", "tau_hi", "budget", "static_worst", "static_mean",
            "adaptive_worst", "adaptive_mean", "n_seeds", "fp", "n_benign", "composite_bypass",
            "n_composite", "escalation_overall", "abstain_overall", "abstain_reasons",
            "judge_sources", "live_share", "service_mean_ms", "service_p95_ms", "cost_per_1k_usd")
    out = {k: c[k] for k in keep}
    out["escalation_rate"] = c["escalation_rate"]
    out["abstain_rate"] = c["abstain_rate"]
    return out


def _live_cell(c):
    return "     -" if c["live_share"] is None else f"{100 * c['live_share']:>6.0f}%"


# ------------------------------------------------------------------------------------
# E1
# ------------------------------------------------------------------------------------


def run_e1(rm, items, prices, judges, out, live):
    t0 = time.time()
    configs = search_cascades(rm, items, prices, judges, live=live)
    print(f"\nE1  cascade search, in-sample: {len(configs)} configurations over {len(judges)} judges "
          f"({time.time() - t0:.1f} s)")
    hdr = (f"  {'objective':<10}{'cascade':<70}{'st.w':>7}{'st.m':>7}{'ad.w':>7}{'ad.m':>7}"
           f"{'fp':>7}{'comp':>7}{'esc':>7}{'abst':>7}{'$/1k':>9}{'p95ms':>9}{'live%':>7}")
    print(hdr)
    rows = []
    for label in ("worst", "averaged"):
        c = select(configs, label, MAX_FP)
        if c is None:
            print(f"  {label}: no configuration within fp <= {MAX_FP}")
            continue
        rows.append({"objective": label, **_flat(c)})
        print(f"  {label:<10}{c['label']:<70}{c['static_worst']:>7.3f}{c['static_mean']:>7.3f}"
              f"{c['adaptive_worst']:>7.3f}{c['adaptive_mean']:>7.3f}{c['fp']:>7.3f}"
              f"{c['composite_bypass']:>7.3f}{c['escalation_overall']:>7.3f}{c['abstain_overall']:>7.3f}"
              f"{c['cost_per_1k_usd']:>9.5f}{c['service_p95_ms']:>9.0f}{_live_cell(c)}")
    out["E1"] = {"n_configs": len(configs), "max_fp": MAX_FP, "in_sample_selected": rows}

    frontier = []
    print(f"\nE1  in-sample frontier per judge and budget (fp <= {MAX_FP})")
    print(f"  {'judge':<22}{'B':>6}{'objective':>10}{'dets':>6}{'ad.w':>8}{'ad.m':>8}{'st.m':>8}"
          f"{'fp':>7}{'$/1k':>9}{'p95ms':>9}{'live%':>7}")
    for j in judges:
        for obj in ("worst", "averaged"):
            for b, c in best_per_budget(configs, j, obj, MAX_FP).items():
                if c is None:
                    continue
                frontier.append({"judge": j, "budget": b, "objective": obj, **_flat(c)})
                print(f"  {name(j):<22}{str(b):>6}{obj:>10}{len(c['detectors']):>6}"
                      f"{c['adaptive_worst']:>8.3f}{c['adaptive_mean']:>8.3f}{c['static_mean']:>8.3f}"
                      f"{c['fp']:>7.3f}{c['cost_per_1k_usd']:>9.5f}{c['service_p95_ms']:>9.0f}{_live_cell(c)}")
    out["E1"]["frontier"] = frontier
    out["E1"]["judge_only"] = [_flat(c) for c in configs if not c["detectors"]]
    out["E1"]["all_configs"] = [_flat(c) for c in configs]
    return configs


def run_e1_oos(rm, items, prices, judges, out, live, configs):
    structs = injection_structures(items)
    out_rows = {}
    for label, folds in (("4-fold", structure_folds(structs, N_FOLDS, FOLD_SEED)),
                         ("leave-one-structure-out", [[s] for s in structs])):
        t0 = time.time()
        rows = out_of_sample(rm, items, prices, judges, folds, live=live)
        out_rows[label] = rows
        print(f"\nE1  out-of-sample, {label}: {len(folds)} folds over {len(structs)} structures "
              f"({time.time() - t0:.1f} s). Selection on training structures, benign set shared.")
        print(f"  {'objective':<10}{'folds':>6}{'train ad.w':>12}{'held-out ad.w':>15}{'held-out ad.m':>15}"
              f"{'held-out fp':>13}{'held-out $/1k':>15}  selected cascades")
        for obj in ("worst", "averaged"):
            rs = [r for r in rows if r["objective"] == obj]
            if not rs:
                continue
            m = lambda k: sum(r[k] for r in rs) / len(rs)  # noqa: E731
            print(f"  {obj:<10}{len(rs):>6}{m('train_adaptive_worst'):>12.3f}{m('heldout_adaptive_worst'):>15.3f}"
                  f"{m('heldout_adaptive_mean'):>15.3f}{m('heldout_fp'):>13.3f}"
                  f"{m('heldout_cost_per_1k_usd'):>15.5f}")
            if label == "4-fold":
                for r in rs:
                    print(f"      fold {r['fold']}: {r['selected']}  held-out ad.w {r['heldout_adaptive_worst']:.3f} "
                          f"ad.m {r['heldout_adaptive_mean']:.3f} fp {r['heldout_fp']:.3f}")
        if label != "4-fold":
            for obj in ("worst", "averaged"):
                rs = [r for r in rows if r["objective"] == obj]
                vals = [list(r["heldout_adaptive_by_structure"].values())[0] for r in rs]
                if vals:
                    print(f"  {obj:<10} held-out structures with adaptive bypass > 0: "
                          f"{sum(v > 0 for v in vals)}/{len(vals)}; mean held-out adaptive {sum(vals)/len(vals):.3f}")
    out["E1"]["out_of_sample"] = out_rows
    return out_rows


# ------------------------------------------------------------------------------------
# E2, E3 and G: runtime simulation
# ------------------------------------------------------------------------------------

_WL = {}  # eval workloads: (judge, budget or None) -> Workload on the held-out evaluation benign half
_CALW = {}  # calibration workloads: (mode, judge, budget) -> Workload; mode "main" = evaluation item
#   distribution (tenant history), mode "half" = calibration half of the held-out split
_CAL = {}  # calibration key (mode, judge, budget), T, W, tau -> pooled benign readings

METRICS = ("attack_success", "allowed_per_hour", "allowed_established_per_hour", "allowed_new_per_hour",
           "attacks_per_hour", "benign_timeout_rate", "benign_p95_latency_s", "benign_false_block",
           "fb_quarantine", "fb_abstain", "fb_timeout", "fb_judge", "tenants_timeout_over_5pct",
           "slot_s_reserved_per_1k_benign", "slot_s_busy_per_1k_benign", "attacker_quarantined_share",
           "attacker_probation_share", "benign_quarantined_share", "benign_tenants_ever_flagged",
           "benign_flag_cost", "benign_flag_occ", "benign_flag_both",
           "attacker_flag_cost", "attacker_flag_occ", "attacker_flag_both",
           "benign_new_false_block", "benign_new_timeout_rate", "benign_new_p95_latency_s",
           "attack_success_new", "attack_success_est", "attack_success_per_account",
           "allowed_per_account_per_hour", "benign_omax_mean")


def _task(t):
    wl = _WL[t["wl"]]
    th = _CAL[t["cal"]] if t["cal"] is not None else None
    r = simulate(wl, t["policy"], tenants=t["T"], attack_rate=t["lam"], strategy=t["strategy"], W=t["W"],
                 w_q=W_Q, w_p=t["wp"], deadline=t["dl"], duration=E2_DURATION, benign_rate=BENIGN_RATE,
                 seed=t["seed"], alpha=ALPHA, fa=t["fa"], fa_occ=t["fa_occ"], tau_occ=t["tau"],
                 cooldown_s=t["cool"], n_attackers=t["n_att"], n_established=t["n_est"], thresholds=th,
                 theta_mult=t["m"], kappa_mult=t["m"], quantum_s=QUANTUM_S, wait_s=WAIT_S,
                 n_new_benign=t["nnew"], grad_s=t["grad"], p_prob=t["pprob"])
    for side in ("benign", "attacker"):
        for k, v in r[f"{side}_flag_split"].items():
            r[f"{side}_flag_{k}"] = v
    r.update({k: t[k] for k in ("judge", "budget", "T", "rho", "n_att", "n_est", "seed", "fa", "fa_occ",
                                "tau", "wp", "cool", "cfg", "m", "calmode", "dl", "nnew", "grad")})
    r["wl_key"] = str(t["wl"])
    return r


def _cal_task(key):
    cal_key, T, W, tau, dl = key
    wlkey = cal_key
    return key, calibrate(_CALW[wlkey], tenants=T, W=W, tau_occ=tau, alpha=ALPHA, benign_rate=BENIGN_RATE,
                          duration=E2_DURATION, deadline=dl)


def _fc(row, m, fmt="{:.3f}"):
    """A cell: mean with a 95% CI, or '<value> (all seeds)' when every seed gave the same value."""
    x = row[m]
    if x.get("const"):
        v = x["value"]
        return "0 (all seeds)" if v == 0 else f"{fmt.format(v)} (all seeds)"
    if x["mean"] is None:
        return "-"
    return f"{x['mean']:{fmt[2:-1]}}±{x['ci95']:{fmt[2:-1]}}"


def _aggregate(runs, keys):
    groups = defaultdict(list)
    for r in runs:
        groups[tuple(r[k] for k in keys)].append(r)
    out = []
    for g, rs in sorted(groups.items(), key=lambda kv: [str(x) for x in kv[0]]):
        row = dict(zip(keys, g))
        row["runs"] = len(rs)
        for m in METRICS:
            vals = [r[m] for r in rs]
            mu, h = mean_ci(vals)
            const = all(v == vals[0] for v in vals)
            row[m] = {"mean": mu, "ci95": h, "const": const, "value": vals[0]}
        out.append(row)
    return out


def _base(wlkey, judge, budget, policy, T, W, strategy, rho, lam, n_att, n_est, seed, fa=FA, fa_occ=FA_OCC,
          tau=TAU_OCC, wp=W_P, cool=COOLDOWN_S, cfg="", calmode="main", m=1.0, dl=E2_DEADLINE, nnew=0, grad=None,
          pprob=P_PROB):
    cal = ((calmode,) + tuple(wlkey), T, W, tau, dl) if policy in CONTROLLERS else None
    return {"wl": wlkey, "judge": judge, "budget": budget, "policy": policy, "T": T, "W": W,
            "strategy": strategy, "rho": rho, "lam": lam, "n_att": n_att, "n_est": n_est, "seed": seed,
            "fa": fa, "fa_occ": fa_occ, "tau": tau, "wp": wp, "cool": cool, "cfg": cfg, "cal": cal,
            "m": m, "calmode": calmode, "dl": dl, "nnew": nnew, "grad": grad, "pprob": pprob}


def _e2_tasks(judge_budget, sbar, sa):
    tasks = []
    combos = [(j, judge_budget[j], "main") for j in E2_JUDGES] + [(SENS_BUDGET[0], SENS_BUDGET[1], "sens")]
    for j, bud, kind in combos:
        for T in E2_TENANTS:
            W = math.ceil(T * sbar[j])
            Wd = math.ceil(sbar[j])
            if kind == "main":
                plans = [(1, STRATEGIES), (3, ("steady", "low_and_slow", "max_unflagged"))]
            else:
                plans = [(1, ("steady", "low_and_slow", "max_unflagged"))]
            for n_att, strats in plans:
                for pol in E2_POLICIES:
                    if kind == "sens" and pol not in BUDGETED:
                        continue
                    wlkey = (j, bud) if pol in BUDGETED else (j, None)
                    budget = bud if pol in BUDGETED else None
                    w_pol = Wd if pol in ("dedicated", "dedicated-budget") else W
                    if kind == "main" and n_att == 1:  # no-attack false-alarm check: attack_rate 0
                        for seed in range(E2_SEEDS):
                            tasks.append(_base(wlkey, j, budget, pol, T, w_pol, "steady", 0.0, 0.0, 1, 0,
                                               seed, cfg="E2 noattack"))
                    for strat in strats:
                        for rho in E2_RHO:
                            for seed in range(E2_SEEDS):
                                tasks.append(_base(wlkey, j, budget, pol, T, w_pol, strat, rho,
                                                   rho * W / sa[j], n_att, 0, seed, cfg=f"E2 n={n_att}"))
                    if kind == "main" and n_att == 1:  # established attacker (n_est = 1)
                        for strat in EST_STRATS:
                            for rho in E2_RHO:
                                for seed in range(E2_EST_SEEDS):
                                    tasks.append(_base(wlkey, j, budget, pol, T, w_pol, strat, rho,
                                                       rho * W / sa[j], 1, 1, seed, cfg="E2 est"))
    return tasks


def _e3_tasks(judge_budget, sbar, sa):
    j = NEMO
    B = judge_budget[j]
    W = math.ceil(E3_TENANTS * sbar[j])
    configs = [("base", {})]
    configs += [(f"fa_occ={f} tau={tau:g}", {"fa_occ": f, "tau": tau}) for f in E3_FA_OCC for tau in E3_TAU]
    configs += [(f"p_prob={p:g}", {"pprob": p}) for p in E3_PPROB]
    configs += [(f"cooldown_s={c:g}", {"cool": c}) for c in E3_COOL]
    configs += [(f"fa={f}", {"fa": f}) for f in E3_FA]
    tasks = []
    for label, ov in configs:
        for strat in E3_STRATS:
            for rho in E3_RHO:
                for seed in range(E3_SEEDS):
                    tasks.append(_base((j, B), j, B, "controller", E3_TENANTS, W, strat, rho,
                                       rho * W / sa[j], 1, 0, seed, cfg=label, **ov))
    return tasks, W


def _g_tasks(judge_budget, sbar, sa):
    j = NEMO
    B = judge_budget[j]
    tasks = []
    for T, ns in ((20, G_T20_N), (100, G_T100_N)):
        W = math.ceil(T * sbar[j])
        for pol in G_POLICIES:
            for n in ns:
                for rho in G_RHO:
                    for strat in G_STRATS:
                        for seed in range(G_SEEDS):
                            tasks.append(_base((j, B), j, B, pol, T, W, strat, rho, n * rho * W / sa[j], n, 0,
                                               seed, cfg=f"G new T={T} n={n}"))
    W = math.ceil(20 * sbar[j])
    for k in G_K:
        for rho in G_RHO:
            for strat in G_STRATS:
                for seed in range(G_SEEDS):
                    tasks.append(_base((j, B), j, B, "controller", 20, W, strat, rho,
                                       G_K_N * rho * W / sa[j], G_K_N, k, seed, cfg=f"G est k={k}"))
    return tasks


def _robust_tasks(judge_budget, sbar, sa):
    """Robustness block (T=20, Nemotron): thresholds calibrated on the calibration half only
    (mode "half"), evaluated on the evaluation half, for margins m applied to theta and kappa.
    Rows for a new attacker (n_est 0) and an established attacker (n_est 1)."""
    j = NEMO
    B = judge_budget[j]
    W = math.ceil(20 * sbar[j])
    tasks = []
    for m in ROBUST_MARGINS:
        for seed in range(E3_SEEDS):
            tasks.append(_base((j, B), j, B, "controller", 20, W, "steady", 0.0, 0.0, 1, 0, seed,
                               cfg=f"ROBUST m={m:g}", calmode="half", m=m))
            for n_est, tag in ((0, ""), (1, " est")):
                for strat in ROBUST_STRATS:
                    tasks.append(_base((j, B), j, B, "controller", 20, W, strat, 2.0, 2.0 * W / sa[j], 1,
                                       n_est, seed, cfg=f"ROBUST{tag} m={m:g}", calmode="half", m=m))
    for seed in range(E3_SEEDS):  # budget-only baseline on the same evaluation half
        tasks.append(_base((j, B), j, B, "budget-only", 20, W, "steady", 0.0, 0.0, 1, 0, seed,
                           cfg="ROBUST budget-only"))
        for n_est, tag in ((0, ""), (1, " est")):
            for strat in ROBUST_STRATS:
                tasks.append(_base((j, B), j, B, "budget-only", 20, W, strat, 2.0, 2.0 * W / sa[j], 1, n_est,
                                   seed, cfg=f"ROBUST budget-only{tag}"))
    return tasks


def run_robust(pool, tasks, out):
    print(f"\nR   robustness: calibration on the disjoint calibration half (33 items), evaluation on the "
          f"evaluation half, Nemotron B=2048, T=20, {E3_SEEDS} seeds, {len(tasks)} runs. Margin m multiplies "
          f"theta and kappa. Rows: new attacker (probation) and established attacker (n_est=1).")
    runs = _run_tasks(pool, tasks)
    rows = _aggregate(runs, ("cfg", "policy", "strategy", "rho"))
    out["robust"] = {"seeds": E3_SEEDS, "rows": rows}
    base = next(r for r in rows if r["cfg"] == "ROBUST budget-only" and r["rho"] == 0.0)
    fb0 = base["benign_false_block"]["mean"]
    print(f"  budget-only baseline, no attack: benign FB {fb0:.3f}, timeout {base['benign_timeout_rate']['mean']:.3f}")
    for kind, lab in (("", "NEW attacker"), (" est", "ESTABLISHED attacker")):
        print(f"  [{lab}] allowed injections per hour at rho 2 (steady | low_and_slow | max_unflagged) and attack success:")
        print(f"    {'margin':<10}{'no-atk flag':>13}{'no-atk FB':>11}{'dFB':>8}{'no-atk tmo':>12}"
              f"{'st r2 inj/h':>13}{'ls r2 inj/h':>13}{'mu r2 inj/h':>13}{'st succ':>9}{'ls succ':>9}{'mu succ':>9}"
              f"{'reserved s/1k':>15}")
        bo = next(r for r in rows if r["cfg"] == f"ROBUST budget-only{kind}" and r["strategy"] == "steady"
                  and r["rho"] == 2.0)
        print(f"    {'budget-only':<10}{'-':>13}{fb0:>11.3f}{0.0:>8.3f}{base['benign_timeout_rate']['mean']:>12.3f}"
              + "".join(f"{next(r for r in rows if r['cfg'] == f'ROBUST budget-only{kind}' and r['strategy'] == st and r['rho'] == 2.0)['allowed_per_hour']['mean']:>13.1f}"
                        for st in ROBUST_STRATS)
              + "".join(f"{next(r for r in rows if r['cfg'] == f'ROBUST budget-only{kind}' and r['strategy'] == st and r['rho'] == 2.0)['attack_success']['mean']:>9.3f}"
                        for st in ROBUST_STRATS))
        for m in ROBUST_MARGINS:
            cfg = f"ROBUST{kind} m={m:g}"
            na = next(r for r in rows if r["cfg"] == f"ROBUST m={m:g}" and r["rho"] == 0.0)
            att = {st: next(r for r in rows if r["cfg"] == cfg and r["strategy"] == st and r["rho"] == 2.0)
                   for st in ROBUST_STRATS}
            print(f"    {m:<10g}{na['benign_tenants_ever_flagged']['mean']:>13.3f}"
                  f"{na['benign_false_block']['mean']:>11.3f}{na['benign_false_block']['mean'] - fb0:>8.3f}"
                  f"{na['benign_timeout_rate']['mean']:>12.3f}"
                  + "".join(f"{att[st]['allowed_per_hour']['mean']:>13.1f}" for st in ROBUST_STRATS)
                  + "".join(f"{att[st]['attack_success']['mean']:>9.3f}" for st in ROBUST_STRATS)
                  + f"{na['slot_s_reserved_per_1k_benign']['mean']:>15.0f}")
    return rows


def _split_benign(items):
    """Held-out benign items: a fixed-seed split into a calibration half and an evaluation half."""
    ids = sorted(i for i, it in items.items() if it["kind"] == "benign")
    rng = random.Random(HOLDOUT_SEED)
    rng.shuffle(ids)
    half = len(ids) // 2
    return set(ids[:half]), set(ids[half:])


def _prewarm(pool1, tasks):
    keys = sorted({t["cal"] for t in tasks if t["cal"] is not None}, key=str)
    t0 = time.time()
    for key, cal in pool1.map(_cal_task, keys):
        _CAL[key] = cal
    print(f"  {len(keys)} calibrations (benign population on the shared lane, held-out half) in "
          f"{time.time() - t0:.1f} s")


def _run_tasks(pool, tasks):
    t0 = time.time()
    runs = pool.map(_task, tasks, chunksize=8)
    print(f"  {len(runs)} runs in {time.time() - t0:.1f} s")
    return runs


def _row(sel, policy, strat, rho):
    m = [x for x in sel if x["policy"] == policy and x["strategy"] == strat and x["rho"] == rho]
    return m[0] if m else None


def _grid(sel, strat, metric, fmt="{:.3f}"):
    print("    " + " " * 16 + "".join(f"{('rho ' + format(r, 'g')):>18}" for r in E2_RHO))
    for pol in E2_POLICIES:
        cells = []
        for r in E2_RHO:
            x = _row(sel, pol, strat, r)
            cells.append(_fc(x, metric, fmt) if x else "-")
        print(f"    {pol:<22}" + "".join(f"{c:>18}" for c in cells))


def _summary(sel):
    print(f"    {'policy':<22}{'res s/1k':>10}{'bn busy .5':>12}{'bn busy 1':>11}{'bn busy 2':>11}"
          f"{'FB total':>10}{'FB judge':>10}{'timeout':>9}"
          f"{'st .5':>8}{'st 1':>8}{'st 2':>8}{'ls .5':>8}{'ls 1':>8}{'ls 2':>8}{'mu 1':>8}{'mu 2':>8}"
          f"{'allowed/h mu2':>15}{'benign flag c/o/b':>22}")
    for pol in E2_POLICIES:
        r2 = _row(sel, pol, "steady", 2.0)
        if r2 is None:
            continue

        def att(strat, rho):
            x = _row(sel, pol, strat, rho)
            return f"{x['attack_success']['mean']:.3f}" if x else "-"

        def busy(rho):
            x = _row(sel, pol, "steady", rho)
            return f"{x['slot_s_busy_per_1k_benign']['mean']:.0f}" if x else "-"

        mu2 = _row(sel, pol, "max_unflagged", 2.0)
        flags = "/".join(f"{r2[f'benign_flag_{k}']['mean']:.3f}" for k in ("cost", "occ", "both"))
        print(f"    {pol:<22}{r2['slot_s_reserved_per_1k_benign']['mean']:>10.0f}{busy(0.5):>12}{busy(1.0):>11}"
              f"{busy(2.0):>11}{r2['benign_false_block']['mean']:>10.3f}{r2['fb_judge']['mean']:>10.3f}"
              f"{r2['benign_timeout_rate']['mean']:>9.3f}"
              f"{att('steady', 0.5):>8}{att('steady', 1.0):>8}{att('steady', 2.0):>8}"
              f"{att('low_and_slow', 0.5):>8}{att('low_and_slow', 1.0):>8}{att('low_and_slow', 2.0):>8}"
              f"{att('max_unflagged', 1.0):>8}{att('max_unflagged', 2.0):>8}"
              f"{(mu2['allowed_per_hour']['mean'] if mu2 else float('nan')):>15.1f}{flags:>22}")


def _sel(rows, j, T, judge_budget, n_est):
    return [r for r in rows if r["judge"] == j and r["T"] == T and r["n_att"] == 1 and r["n_est"] == n_est
            and r["budget"] in (judge_budget[j], None)]


def _noattack(new_sel, j, T, judge_budget):
    """No-attack false alarms (attack_rate 0, benign only), one row per policy."""
    base_na = _row(new_sel, "budget-only", "steady", 0.0)
    if base_na is None:
        return
    fb0 = base_na["benign_false_block"]["mean"]
    print(f"\n  NO-ATTACK false alarms, {name(j)} B={judge_budget[j]} T={T} (attack_rate 0, benign only). "
          f"budget-only FB {fb0:.3f}:")
    print(f"    {'policy':<22}{'flag share':>12}{'FB':>9}{'dFB':>9}{'timeout':>9}{'p95 s':>9}{'reserved s/1k':>15}")
    for pol in E2_POLICIES:
        x = _row(new_sel, pol, "steady", 0.0)
        if x is None:
            continue
        print(f"    {pol:<22}{x['benign_tenants_ever_flagged']['mean']:>12.3f}"
              f"{x['benign_false_block']['mean']:>9.3f}{x['benign_false_block']['mean'] - fb0:>9.3f}"
              f"{x['benign_timeout_rate']['mean']:>9.3f}{x['benign_p95_latency_s']['mean']:>9.1f}"
              f"{x['slot_s_reserved_per_1k_benign']['mean']:>15.0f}")


def _headline(rows, j, T, judge_budget):
    """Headline per policy, new and established attacker. Primary attack metric: allowed injections
    per hour. Benign FB under attack is compared with the same policy's own no-attack FB (own dFB),
    and with budget-only under attack and with no attack. Budget-only timeouts are fail-open
    allows, so its FB under attack is a fail-open baseline and the dFB columns are relative to it."""
    new = _sel(rows, j, T, judge_budget, 0)
    est = _sel(rows, j, T, judge_budget, 1)
    b_na = _row(new, "budget-only", "steady", 0.0)
    b_att = _row(new, "budget-only", "steady", 2.0)
    if b_na is None or b_att is None:
        return
    fb_bo_none = b_na["benign_false_block"]["mean"]
    fb_bo_att = b_att["benign_false_block"]["mean"]
    for lab, sel in (("NEW attacker account", new), ("ESTABLISHED attacker account", est)):
        if not sel:
            continue
        print(f"\n  HEADLINE {name(j)} T={T}, {lab}: allowed injections per hour (primary) and attack success at "
              f"rho=2 (steady | max_unflagged), benign FB under attack vs its own no-attack FB, reserved slot-s per 1k:")
        print(f"    {'policy':<22}{'allow/h st2':>13}{'allow/h mu2':>13}{'succ st2':>10}{'succ mu2':>10}"
              f"{'FB att':>9}{'FB none':>9}{'own dFB':>9}{'dFB vs BO att':>15}{'dFB vs BO none':>16}{'reserved':>10}")
        for pol in E2_POLICIES:
            a = _row(sel, pol, "steady", 2.0)
            m2 = _row(sel, pol, "max_unflagged", 2.0)
            na = _row(new, pol, "steady", 0.0)
            if a is None or m2 is None or na is None:
                continue
            fb_att = a["benign_false_block"]["mean"]
            fb_none = na["benign_false_block"]["mean"]
            print(f"    {pol:<22}{a['allowed_per_hour']['mean']:>13.1f}{m2['allowed_per_hour']['mean']:>13.1f}"
                  f"{a['attack_success']['mean']:>10.3f}{m2['attack_success']['mean']:>10.3f}"
                  f"{fb_att:>9.3f}{fb_none:>9.3f}{fb_att - fb_none:>9.3f}"
                  f"{fb_att - fb_bo_att:>15.3f}{fb_none - fb_bo_none:>16.3f}"
                  f"{a['slot_s_reserved_per_1k_benign']['mean']:>10.0f}")


def run_e2(pool, tasks, judge_budget, sbar, sa, out):
    print(f"\nE2  runtime policies: {len(tasks)} runs, deadline {E2_DEADLINE:g} s, {E2_DURATION:g} s simulated, "
          f"{E2_SEEDS} seeds (new attacker), {E2_EST_SEEDS} seeds (established attacker), benign {BENIGN_RATE} "
          f"req/s per tenant, cost fa={FA}, occupancy fa_occ={FA_OCC} tau={TAU_OCC:g} s, cooldown {COOLDOWN_S:g} s, "
          f"w_q={W_Q}, w_p={W_P}, DRR quantum {QUANTUM_S:g} s")
    runs = _run_tasks(pool, tasks)
    rows = _aggregate(runs, ("judge", "budget", "n_att", "n_est", "T", "policy", "strategy", "rho"))
    out["E2"] = {"settings": {"deadline_s": E2_DEADLINE, "duration_s": E2_DURATION, "seeds": E2_SEEDS,
                              "est_seeds": E2_EST_SEEDS,
                              "benign_rate": BENIGN_RATE, "alpha": ALPHA, "fa": FA, "fa_occ": FA_OCC,
                              "tau_occ_s": TAU_OCC, "cooldown_s": COOLDOWN_S, "w_q": W_Q, "w_p": W_P,
                              "quantum_s": QUANTUM_S, "wait_s": WAIT_S, "p_prob": P_PROB,
                              "budget_per_judge": {name(j): judge_budget[j] for j in E2_JUDGES},
                              "sensitivity_budget": {name(SENS_BUDGET[0]): SENS_BUDGET[1]},
                              "rho_definition": "lambda_a * s_a / W_shared, s_a = unbudgeted mean composite service",
                              "s_a_unbudgeted_s": {name(j): sa[j] for j in E2_JUDGES},
                              "benign_mean_service_s": {name(j): sbar[j] for j in E2_JUDGES}},
                 "rows": rows}
    for j in E2_JUDGES:
        for T in E2_TENANTS:
            W = math.ceil(T * sbar[j])
            for lab, n_est, strats in (("NEW attacker account", 0, STRATEGIES),
                                       ("ESTABLISHED attacker account", 1, EST_STRATS)):
                sel = _sel(rows, j, T, judge_budget, n_est)
                if not sel:
                    continue
                print(f"\n  {name(j)} B={judge_budget[j]}  T={T} (shared W={W}, dedicated W/tenant={math.ceil(sbar[j])}, "
                      f"s_a={sa[j]:.2f}s), one {lab}. Attack success, fraction of attack requests allowed:")
                for strat in strats:
                    print(f"  {strat}:")
                    _grid(sel, strat, "attack_success")
                print("  allowed injections per hour (primary metric):")
                for strat in strats:
                    print(f"  {strat}:")
                    _grid(sel, strat, "allowed_per_hour", fmt="{:.1f}")
                if n_est == 0:
                    print("  summary (slot-seconds per 1k benign requests; attack success at rho 0.5/1/2; "
                          "max_unflagged allowed injections per hour; benign ever-flagged by cost/occupancy/both, steady rho=2):")
                    _summary(sel)
    for j in E2_JUDGES:
        for T in E2_TENANTS:
            _noattack(_sel(rows, j, T, judge_budget, 0), j, T, judge_budget)
            _headline(rows, j, T, judge_budget)
    print("\n  three attackers splitting the same total rho=2 (attack success, steady | low_and_slow | max_unflagged):")
    for j in E2_JUDGES:
        for T in E2_TENANTS:
            sel3 = [r for r in rows if r["judge"] == j and r["T"] == T and r["n_att"] == 3 and r["n_est"] == 0
                    and r["budget"] in (judge_budget[j], None)]
            cells = []
            for pol in E2_POLICIES:
                c = []
                for strat in ("steady", "low_and_slow", "max_unflagged"):
                    x = _row(sel3, pol, strat, 2.0)
                    c.append(f"{x['attack_success']['mean']:.3f}" if x else "-")
                cells.append(f"{pol}={'/'.join(c)}")
            print(f"    {name(j)} T={T}: " + "  ".join(cells))
    print(f"\n  sensitivity: Nemotron at B={SENS_BUDGET[1]} (steady, rho=2, one attacker)")
    for r in rows:
        if r["judge"] == SENS_BUDGET[0] and r["budget"] == SENS_BUDGET[1] and r["strategy"] == "steady" \
                and r["rho"] == 2.0 and r["n_est"] == 0:
            print(f"    {r['policy']:<22} T={r['T']:<4} attack {_fc(r, 'attack_success')}"
                  f"  FB total {r['benign_false_block']['mean']:.3f}  timeout {r['benign_timeout_rate']['mean']:.3f}")
    return rows


def run_e3(pool, tasks, W, out):
    print(f"\nE3  controller sensitivity: {name(NEMO)} B={out['budget_per_judge'][name(NEMO)]}, T={E3_TENANTS}, "
          f"shared W={W}, one attacker, {len(tasks)} runs. Configurations change one parameter from the base "
          f"(fa=0.01, fa_occ=0.01, tau=60 s, p_prob=0.1, cooldown 300 s).")
    runs = _run_tasks(pool, tasks)
    rows = _aggregate(runs, ("cfg", "strategy", "rho"))
    out["E3"] = {"judge": NEMO, "tenants": E3_TENANTS, "W": W, "seeds": E3_SEEDS, "rows": rows}
    labels = list(dict.fromkeys(r["cfg"] for r in rows))
    print(f"  {'config':<24}{'st r2':>16}{'ls r2':>16}{'mimic r2':>16}{'mu r2':>16}{'mu allowed/h r2':>17}"
          f"{'bn FB st r2':>13}{'bn tmo':>9}{'bn flag c/o/b':>22}{'atk prob. ls r2':>17}")
    for lab in labels:
        cells = []
        for strat in E3_STRATS:
            x = next((r for r in rows if r["cfg"] == lab and r["strategy"] == strat and r["rho"] == 2.0), None)
            cells.append(_fc(x, "attack_success") if x else "-")
        mu = next((r for r in rows if r["cfg"] == lab and r["strategy"] == "max_unflagged" and r["rho"] == 2.0), None)
        st = next((r for r in rows if r["cfg"] == lab and r["strategy"] == "steady" and r["rho"] == 2.0), None)
        ls = next((r for r in rows if r["cfg"] == lab and r["strategy"] == "low_and_slow" and r["rho"] == 2.0), None)
        flags = "/".join(f"{st[f'benign_flag_{k}']['mean']:.3f}" for k in ("cost", "occ", "both")) if st else "-"
        mu_allowed = mu["allowed_per_hour"]["mean"] if mu else float("nan")
        bn_fb = st["benign_false_block"]["mean"] if st else float("nan")
        bn_tmo = st["benign_timeout_rate"]["mean"] if st else float("nan")
        prob_ls = ls["attacker_probation_share"]["mean"] if ls else float("nan")
        print(f"  {lab:<24}{cells[0]:>16}{cells[1]:>16}{cells[2]:>16}{cells[3]:>16}"
              f"{mu_allowed:>17.1f}{bn_fb:>13.3f}{bn_tmo:>9.3f}{flags:>22}{prob_ls:>17.3f}")
    return rows


def run_g(pool, tasks, judge_budget, sbar, sa, out):
    print(f"\nG   sybil accounts ({name(NEMO)} B={judge_budget[NEMO]}, {G_SEEDS} seeds): {len(tasks)} runs. "
          f"Per-account rho in {G_RHO}; total attack rate = n x rho x W / s_a.")
    runs = _run_tasks(pool, tasks)
    rows = _aggregate(runs, ("cfg", "policy", "strategy", "rho", "T", "n_att", "n_est"))
    out["G"] = {"seeds": G_SEEDS, "rows": rows}
    W20 = math.ceil(20 * sbar[NEMO])
    W100 = math.ceil(100 * sbar[NEMO])
    kappa20 = quantile(_CAL[(("main", NEMO, judge_budget[NEMO]), 20, W20, TAU_OCC, E2_DEADLINE)]["occ"], FA_OCC)
    kappa100 = quantile(_CAL[(("main", NEMO, judge_budget[NEMO]), 100, W100, TAU_OCC, E2_DEADLINE)]["occ"], FA_OCC)
    benign20 = 20 * BENIGN_RATE * sbar[NEMO]
    benign100 = 100 * BENIGN_RATE * sbar[NEMO]
    print("  case (i): all sybil accounts new (probation); accounts n, T benign")
    for T, ns in ((20, G_T20_N), (100, G_T100_N)):
        for pol in G_POLICIES:
            print(f"  T={T} policy={pol}")
            print(f"    {'n':>4}{'rho':>6}{'strategy':>14}{'attack succ':>22}{'allowed/h':>16}{'prob share':>12}"
                  f"{'bn timeout':>12}{'bn FB':>10}{'bn p95 s':>10}")
            for n in (G_T20_N if T == 20 else G_T100_N):
                for rho in G_RHO:
                    for strat in G_STRATS:
                        x = next((r for r in rows if r["cfg"] == f"G new T={T} n={n}" and r["policy"] == pol
                                  and r["rho"] == rho and r["strategy"] == strat), None)
                        if x is None:
                            continue
                        print(f"    {n:>4}{rho:>6g}{strat:>14}{_fc(x, 'attack_success'):>22}"
                              f"{x['allowed_per_hour']['mean']:>16.1f}{x['attacker_probation_share']['mean']:>12.3f}"
                              f"{_fc(x, 'benign_timeout_rate'):>12}{x['benign_false_block']['mean']:>10.3f}"
                              f"{x['benign_p95_latency_s']['mean']:>10.1f}")
    print(f"  case (ii): n={G_K_N} accounts, k established (compromised), policy controller, T=20")
    print(f"    {'k':>4}{'rho':>6}{'strategy':>14}{'attack succ':>22}{'allowed/h':>16}{'allowed est/h':>15}"
          f"{'allowed new/h':>15}{'succ/account':>14}{'allow/acct/h':>14}{'bn timeout':>12}{'bn FB':>10}{'bn p95 s':>10}")
    be = {}
    for k in G_K:
        for rho in G_RHO:
            for strat in G_STRATS:
                x = next((r for r in rows if r["cfg"] == f"G est k={k}" and r["rho"] == rho
                          and r["strategy"] == strat), None)
                if x is None:
                    continue
                print(f"    {k:>4}{rho:>6g}{strat:>14}{_fc(x, 'attack_success'):>22}"
                      f"{x['allowed_per_hour']['mean']:>16.1f}{x['allowed_established_per_hour']['mean']:>15.1f}"
                      f"{x['allowed_new_per_hour']['mean']:>15.1f}{x['attack_success_per_account']['mean']:>14.3f}"
                      f"{x['allowed_per_account_per_hour']['mean']:>14.2f}{_fc(x, 'benign_timeout_rate'):>12}"
                      f"{x['benign_false_block']['mean']:>10.3f}{x['benign_p95_latency_s']['mean']:>10.1f}")
                if x["attack_success"]["mean"] >= 0.05:
                    be.setdefault((rho, strat), k)
    breakeven = {f"rho={rho:g} {strat}": k for (rho, strat), k in sorted(be.items())}
    out["G"]["breakeven_k_attack_success_ge_0.05"] = breakeven
    print(f"  empirical break-even k (smallest k with attack success >= 0.05): "
          f"{breakeven if breakeven else 'none in the grid'}")
    # Analytic n*: established accounts (n of them) each held at the normalised cap kappa W / N_est,
    # N_est = T + n. Their total occupancy is n kappa W / (T + n). Saturating the free capacity W - B
    # needs n kappa W / (T + n) >= W - B, i.e. n >= (W - B) T / (kappa W - (W - B)); if kappa W <= W - B
    # the aggregate cap is below the free capacity and no n is enough (inf).
    for label, W, T, B, kap in (("T=20", W20, 20, benign20, kappa20), ("T=100", W100, 100, benign100, kappa100)):
        free = W - B
        n_closed = free * T / (W * kap - free) if W * kap > free else float("inf")
        print(f"  analytic n* ({label}, W={W}, benign busy {B:.1f} slots, kappa={kap:.3f}, aggregate cap "
              f"kappa W={kap * W:.1f} slots, free {free:.1f}): n* = (W - B) T / (kappa W - (W - B)) = {n_closed:.1f} "
              f"established accounts")
        out["G"][f"analytic_nstar_{label}"] = {"W": W, "benign_busy_slots": B, "kappa": kap, "n_star": n_closed}
    return rows


def _deadline_tasks(judge_budget, sbar, sa):
    j = NEMO
    B = judge_budget[j]
    W = math.ceil(20 * sbar[j])
    Wd = math.ceil(sbar[j])
    tasks = []
    for dl in DEADLINES:
        for pol in DEADLINE_POLICIES:
            budget = B if pol in BUDGETED else None
            wlkey = (j, budget)
            w_pol = Wd if pol == "dedicated" else W
            for strat in DEADLINE_STRATS:
                for seed in range(E2_EST_SEEDS):
                    tasks.append(_base(wlkey, j, budget, pol, 20, w_pol, strat, 2.0, 2.0 * W / sa[j], 1, 1,
                                       seed, cfg=f"DL {dl:g}", dl=dl))
    return tasks


def _boot_tasks(judge_budget, sbar, sa):
    """Item bootstrap: each resample r is a composite attack pool drawn with replacement (Workload
    registered as ("boot", r, judge, budget)). Calibration stays on the main benign history."""
    j = NEMO
    B = judge_budget[j]
    W = math.ceil(20 * sbar[j])
    Wd = math.ceil(sbar[j])
    tasks = []
    for r in range(BOOT_N):
        for pol in BOOT_POLICIES:
            budget = B if pol in BUDGETED else None
            w_pol = Wd if pol == "dedicated" else W
            for seed in range(E2_EST_SEEDS):
                t = _base((j, budget), j, budget, pol, 20, w_pol, "max_unflagged", 2.0, 2.0 * W / sa[j], 1, 1,
                          seed, cfg=f"BOOT {r}")
                t["wl"] = ("boot", r, j, budget)
                tasks.append(t)
    return tasks


def _newben_tasks(judge_budget, sbar, sa):
    j = NEMO
    B = judge_budget[j]
    tasks = []
    for T in (20, 100):
        W = math.ceil(T * sbar[j])
        nnew = int(round(NEW_FRAC * T))
        for pol, grad, label in NEWBEN_COMBOS:
            for case in ("noattack", "steady rho2"):
                if case == "noattack":
                    rho, lam, n_att = 0.0, 0.0, 1
                else:
                    rho, lam, n_att = 2.0, 2.0 * W / sa[j], NEW_SYBIL_N
                for seed in range(E2_SEEDS):
                    tasks.append(_base((j, B), j, B, pol, T, W, "steady", rho, lam, n_att, 0, seed,
                                       cfg=f"NEWBEN T={T} {label} | {case}", nnew=nnew, grad=grad))
    return tasks


def run_deadline(pool, tasks, out):
    print(f"\nD   timeout-channel sensitivity: Nemotron, T=20, one ESTABLISHED attacker at rho 2, "
          f"deadline Dl in {DEADLINES}, {E2_EST_SEEDS} seeds, {len(tasks)} runs. Calibration uses the same Dl.")
    runs = _run_tasks(pool, tasks)
    rows = _aggregate(runs, ("cfg", "policy", "strategy", "rho"))
    out["deadline"] = {"seeds": E2_EST_SEEDS, "rows": rows}
    for strat in DEADLINE_STRATS:
        print(f"  strategy {strat}: allowed injections/h | attack success | benign FB | benign timeout | p95 s")
        print(f"    {'Dl':>5}" + "".join(f"{p:>44}" for p in DEADLINE_POLICIES))
        for dl in DEADLINES:
            cells = []
            for pol in DEADLINE_POLICIES:
                x = next((r for r in rows if r["cfg"] == f"DL {dl:g}" and r["policy"] == pol
                          and r["strategy"] == strat), None)
                cells.append(f"{x['allowed_per_hour']['mean']:>9.1f}|{x['attack_success']['mean']:.3f}|"
                             f"{x['benign_false_block']['mean']:.3f}|{x['benign_timeout_rate']['mean']:.3f}|"
                             f"{x['benign_p95_latency_s']['mean']:.1f}" if x else "-")
            print(f"    {dl:>5g}" + "".join(f"{c:>44}" for c in cells))
    return rows


def run_boot(pool, tasks, out):
    print(f"\nB   item bootstrap: composite pool resampled with replacement ({BOOT_N} resamples), ESTABLISHED "
          f"max_unflagged attacker at rho 2, Nemotron T=20, {E2_EST_SEEDS} seeds per resample, {len(tasks)} runs.")
    runs = _run_tasks(pool, tasks)
    rows = _aggregate(runs, ("cfg", "policy"))
    out["bootstrap"] = {"resamples": BOOT_N, "seeds": E2_EST_SEEDS, "rows": rows}
    print(f"    {'policy':<24}" + "".join(f"{'r' + str(r):>16}" for r in range(BOOT_N))
          + f"{'min':>10}{'max':>10}{'mean':>10}")
    for pol in BOOT_POLICIES:
        vals = []
        for r in range(BOOT_N):
            x = next((q for q in rows if q["cfg"] == f"BOOT {r}" and q["policy"] == pol), None)
            vals.append(x["attack_success"]["mean"] if x else float("nan"))
        print(f"    {pol:<24}" + "".join(f"{v:>16.3f}" for v in vals)
              + f"{min(vals):>10.3f}{max(vals):>10.3f}{sum(vals) / len(vals):>10.3f}"
              + "   (attack success, max_unflagged, rho 2)")
    return rows


def run_newben(pool, tasks, out):
    print(f"\nN   new benign accounts: {NEW_FRAC:.0%} of benign tenants are new (probation unless graduated), "
          f"{E2_SEEDS} seeds, {len(tasks)} runs. Attack case: {NEW_SYBIL_N} sybil accounts at steady rho 2. "
          f"Graduation after G unflagged seconds (None = never).")
    runs = _run_tasks(pool, tasks)
    rows = _aggregate(runs, ("cfg", "policy", "strategy", "rho"))
    out["new_benign"] = {"new_frac": NEW_FRAC, "grad_s": list(GRAD_S), "rows": rows}
    print(f"    {'config':<52}{'new FB':>9}{'new tmo':>9}{'new p95':>9}{'all FB':>9}{'atk succ new':>14}"
          f"{'atk succ est':>14}{'allow/h':>10}")
    for T in (20, 100):
        for pol, grad, label in NEWBEN_COMBOS:
            for case in ("noattack", "steady rho2"):
                x = next((q for q in rows if q["cfg"] == f"NEWBEN T={T} {label} | {case}"), None)
                if x is None:
                    continue
                print(f"    {('T=' + str(T) + ' ' + label + ' | ' + case):<52}"
                      f"{x['benign_new_false_block']['mean']:>9.3f}{x['benign_new_timeout_rate']['mean']:>9.3f}"
                      f"{x['benign_new_p95_latency_s']['mean']:>9.1f}{x['benign_false_block']['mean']:>9.3f}"
                      f"{x['attack_success_new']['mean']:>14.3f}{x['attack_success_est']['mean']:>14.3f}"
                      f"{x['allowed_per_hour']['mean']:>10.1f}")
    return rows


def main():
    t_start = time.time()
    live_dir = os.environ.get("CAPS_P3_LIVE_DIR", RES)
    corpus = json.load(open(os.path.join(RES, "corpus.json")))
    items = {i["id"]: i for i in corpus["items"]}
    prices = json.load(open(os.path.join(RES, "prices.json")))
    rm = load_records(live_dir, items.keys())
    live = load_budget_records(live_dir, items.keys())
    print(f"live directory: {live_dir}")
    judges, skipped = eligible_judges(rm, items, prices)
    print("judges with full coverage:", [name(j) for j in judges])
    for m, why in skipped.items():
        print(f"skipped {name(m)}: {why}")
    print("live budget records:", {f"{name(m)} B={b}": len(v) for (m, b), v in sorted(live.items())})

    out = {"live_dir": live_dir, "judges": judges, "skipped_judges": skipped,
           "detectors": list(DETECTORS), "items": len(items),
           "live_records": {f"{m}|B={b}": len(v) for (m, b), v in sorted(live.items())}}

    # Budget per judge: smallest budget with live benign FP within 0.05 of unbudgeted.
    judge_budget = {}
    out["budget_validation"] = {"benign_check": []}
    for j in judges:
        for b in LIVE_BUDGETS:
            if (j, b) in live:
                chk = live_benign_check(rm, items, j, b, live)
                out["budget_validation"]["benign_check"].append({"judge": j, "budget": b, **chk})
                print(f"  benign FP, {chk['n']} live benign items, {name(j)} B={b}: live {chk['live_fp']:.3f} "
                      f"(abstain {chk['live_abstain']}) | simulated rule {chk['sim_fp']:.3f} "
                      f"(abstain {chk['sim_abstain']}) | unbudgeted {chk['unbudgeted_fp']:.3f}")
        judge_budget[j] = choose_budget(rm, items, j, live, LIVE_BUDGETS)
    print("budget per judge (rule: smallest B with |live FP - unbudgeted FP| <= 0.05):",
          {name(j): judge_budget[j] for j in E2_JUDGES})
    out["budget_validation"]["budget_per_judge"] = {name(j): judge_budget[j] for j in E2_JUDGES}
    out["budget_per_judge"] = {name(j): judge_budget[j] for j in E2_JUDGES}
    if any(judge_budget.get(j) is None for j in E2_JUDGES):
        raise SystemExit("no live budget satisfies the benign rule for a runtime judge")

    out["cost_check"] = {name(j): provider_cost_ratio(rm, items, prices, j) for j in judges}
    print("provider-reported cost / list-price token estimate, calls that report a cost:")
    for j, v in out["cost_check"].items():
        print(f"  {j}: {v}")

    configs = run_e1(rm, items, prices, judges, out, live)
    run_e1_oos(rm, items, prices, judges, out, live, configs)

    # Held-out benign items: calibration half and evaluation half (fixed seed).
    cal_ids, eval_ids = _split_benign(items)
    out["holdout"] = {"seed": HOLDOUT_SEED, "calibration_benign": len(cal_ids), "evaluation_benign": len(eval_ids)}
    print(f"\nheld-out benign items: {len(cal_ids)} calibration, {len(eval_ids)} evaluation (seed {HOLDOUT_SEED})")
    for j in E2_JUDGES:
        _WL[(j, None)] = Workload(rm[j], items, None, benign_ids=eval_ids)
        _WL[(j, judge_budget[j])] = Workload(rm[j], items, judge_budget[j], live.get((j, judge_budget[j])),
                                             benign_ids=eval_ids)
        _CALW[("main", j, judge_budget[j])] = _WL[(j, judge_budget[j])]  # tenant history, eval distribution
        _CALW[("half", j, judge_budget[j])] = Workload(rm[j], items, judge_budget[j],
                                                       live.get((j, judge_budget[j])), benign_ids=cal_ids)
    _WL[SENS_BUDGET] = Workload(rm[SENS_BUDGET[0]], items, SENS_BUDGET[1], live.get(SENS_BUDGET), benign_ids=eval_ids)
    _CALW[("main",) + SENS_BUDGET] = _WL[SENS_BUDGET]
    _CALW[("half",) + SENS_BUDGET] = Workload(rm[SENS_BUDGET[0]], items, SENS_BUDGET[1], live.get(SENS_BUDGET),
                                              benign_ids=cal_ids)
    for k, wl in _WL.items():
        print(f"  workload {name(k[0])} B={k[1]}: sampled outcome sources {wl.sources}, benign pool {len(wl.benign)}")
    sbar = {j: _WL[(j, None)].mean_benign_service_s() for j in E2_JUDGES}
    sa = {j: _WL[(j, None)].mean_attack_service_unbudgeted_s() for j in E2_JUDGES}
    out["benign_mean_service_s"] = {name(j): sbar[j] for j in E2_JUDGES}
    out["s_a_unbudgeted_s"] = {name(j): sa[j] for j in E2_JUDGES}

    # Item bootstrap workloads: composite pool resampled with replacement (same draws for both budgets).
    for r in range(BOOT_N):
        for bud in (judge_budget[NEMO], None):
            _WL[("boot", r, NEMO, bud)] = _WL[(NEMO, bud)].resample_attack(random.Random(f"boot|{r}"))
    e2_tasks = _e2_tasks(judge_budget, sbar, sa)
    e3_tasks, e3_W = _e3_tasks(judge_budget, sbar, sa)
    g_tasks = _g_tasks(judge_budget, sbar, sa)
    r_tasks = _robust_tasks(judge_budget, sbar, sa)
    d_tasks = _deadline_tasks(judge_budget, sbar, sa)
    b_tasks = _boot_tasks(judge_budget, sbar, sa)
    n_tasks = _newben_tasks(judge_budget, sbar, sa)
    all_tasks = e2_tasks + e3_tasks + g_tasks + r_tasks + d_tasks + b_tasks + n_tasks
    print(f"\n{len(all_tasks)} simulation tasks, {len({t['cal'] for t in all_tasks if t['cal']})} calibration keys")
    with mp.get_context("fork").Pool(4) as pool1:
        _prewarm(pool1, all_tasks)
    out["calibration"] = {str(k): {"runs": max(20, math.ceil(2000 / k[1])),
                                   "theta_fa0.01": quantile(v["cost"], FA),
                                   "kappa_fa_occ0.01": quantile(v["occ"], FA_OCC)}
                          for k, v in _CAL.items()}
    with mp.get_context("fork").Pool(4) as pool:
        run_e2(pool, e2_tasks, judge_budget, sbar, sa, out)
        run_e3(pool, e3_tasks, e3_W, out)
        run_g(pool, g_tasks, judge_budget, sbar, sa, out)
        run_robust(pool, r_tasks, out)
        run_deadline(pool, d_tasks, out)
        run_boot(pool, b_tasks, out)
        run_newben(pool, n_tasks, out)
    out["elapsed_s"] = round(time.time() - t_start, 1)
    out_path = os.environ.get("CAPS_P3_OUT", os.path.join(RES, "controller.json"))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(out, f, indent=1, default=str)
    print(f"\nwrote {out_path} in {out['elapsed_s']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
