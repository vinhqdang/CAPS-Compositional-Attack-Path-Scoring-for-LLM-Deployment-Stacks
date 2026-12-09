"""Paper 3 controller v2 evaluation (spec: controller_v2_design.md, section 4).

Blocks:
- V2-E2: budget-only, dedicated, controller, controller-cusum, lyap, lyap-cusum under the v1 E2 workload
  (both judges, one attacker, no-attack runs). The v1 policies are rerun with the same seeds and checked
  against results/controller.json.
- V2-G: sybil accounts (new and k of 32 established) at T = 20 for controller, lyap and lyap-cusum.
- V2-V: lyapunov bound sweep over kappa_V.
- V2-CUSUM: calibrated CUSUM thresholds, Lorden bounds, benign false-alarm rate and detection delay.
- V2-R: CUSUM margins on the disjoint calibration half (Nemotron, T = 20).
- V2-NB: new benign accounts (Nemotron, T in (20, 100)) for controller, controller-cusum, lyap, lyap-cusum,
  with no attack and with NEW_SYBIL_N sybil accounts at steady rho 2.

Calibration, workloads, deadline, duration, seeds and the budget per judge come from controller_eval.py
(imported as a module; its main() is not modified). Writes results/controller_v2.json (override with
CAPS_P3_OUT_V2) and prints compact tables, which are also written to controller_v2_log.txt beside the JSON
(override with CAPS_P3_LOG_V2).

CAPS_V2_QUICK=1 is a smoke run: one seed per block and T = 20 only.

Run:
    CAPS_P3_LIVE_DIR=<dir> python experiments/paper3/controller_v2_eval.py
"""

import json
import math
import multiprocessing as mp
import os
import random
import sys
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import controller_eval as ce  # noqa: E402
from caps.simulate import (BUDGETED, CUSUM_POLICIES, DEDICATED, P_PROB, Workload, quantile,  # noqa: E402
                           simulate)

QUICK = os.environ.get("CAPS_V2_QUICK") == "1"
V2_E2_POLICIES = ("budget-only", "dedicated", "controller", "controller-cusum", "lyap", "lyap-cusum")
V2_G_POLICIES = ("controller", "lyap", "lyap-cusum")
V2_KAPPA = (0.1, 0.25, 0.5, 1.0, 2.0, 4.0)
V2_V_STRATS = ("steady", "max_unflagged")
V2_R_POLICIES = ("controller-cusum", "lyap-cusum")
REF_METRICS = ("attack_success", "allowed_per_hour", "benign_false_block")
EXTRA_METRICS = ("fb_overflow", "attacker_overflow_share", "benign_overflow_share", "qw_max", "z_max", "g1_bound",
                 "attacker_first_flag_s", "attacker_never_flagged", "hc", "hr", "V", "z_new_max",
                 "share_integral_new", "share_integral_max_own", "attacker_s_consumed_s", "g1_bound_q",
                 "g1_bound_z", "g2_slack_new", "g2_slack_own", "attacker_flagged_run", "g1_violations_q",
                 "g1_violations_z", "n_graduated_benign")
MAX_KEYS = ("qw_max", "z_max", "z_new_max")  # reported as the maximum over runs
MIN_KEYS = ("g2_slack_new", "g2_slack_own")  # reported as the minimum over runs (must be >= 0)
SUM_KEYS = ("g1_violations_q", "g1_violations_z", "attacker_flagged_run")  # counted over runs
METRICS = ce.METRICS + EXTRA_METRICS
KEYS = ("judge", "budget", "n_att", "n_est", "T", "policy", "strategy", "rho")
E2_TENANTS_V2 = (20,) if QUICK else ce.E2_TENANTS
E2_SEEDS_V2 = 1 if QUICK else ce.E2_SEEDS
EST_SEEDS_V2 = 1 if QUICK else ce.E2_EST_SEEDS
G_SEEDS_V2 = 1 if QUICK else ce.G_SEEDS
E3_SEEDS_V2 = 1 if QUICK else ce.E3_SEEDS
NB_POLICIES = ("controller", "controller-cusum", "lyap", "lyap-cusum")
NB_T_V2 = (20,) if QUICK else (20, 100)
NB_SEEDS_V2 = 1 if QUICK else ce.E2_SEEDS

_V2_SETUP = {}  # judge -> per-judge budget, sbar, sa (filled by setup())


def setup():
    """The workload setup of controller_eval.main(): records, budgets, evaluation and calibration
    workloads, mean service times. Populates ce._WL and ce._CALW."""
    live_dir = os.environ.get("CAPS_P3_LIVE_DIR", ce.RES)
    corpus = json.load(open(os.path.join(ce.RES, "corpus.json")))
    items = {i["id"]: i for i in corpus["items"]}
    prices = json.load(open(os.path.join(ce.RES, "prices.json")))
    rm = ce.load_records(live_dir, items.keys())
    live = ce.load_budget_records(live_dir, items.keys())
    print(f"live directory: {live_dir}")
    judges, _ = ce.eligible_judges(rm, items, prices)
    judge_budget = {j: ce.choose_budget(rm, items, j, live, ce.LIVE_BUDGETS) for j in ce.E2_JUDGES}
    if any(judge_budget[j] is None for j in ce.E2_JUDGES):
        raise SystemExit("no live budget satisfies the benign rule for a runtime judge")
    print("budget per judge:", {ce.name(j): judge_budget[j] for j in ce.E2_JUDGES}, "| eligible judges:",
          [ce.name(j) for j in judges])
    cal_ids, eval_ids = ce._split_benign(items)
    for j in ce.E2_JUDGES:
        B = judge_budget[j]
        ce._WL[(j, None)] = Workload(rm[j], items, None, benign_ids=eval_ids)
        ce._WL[(j, B)] = Workload(rm[j], items, B, live.get((j, B)), benign_ids=eval_ids)
        ce._CALW[("main", j, B)] = ce._WL[(j, B)]  # tenant history: evaluation item distribution
        ce._CALW[("half", j, B)] = Workload(rm[j], items, B, live.get((j, B)), benign_ids=cal_ids)
    sbar = {j: ce._WL[(j, None)].mean_benign_service_s() for j in ce.E2_JUDGES}
    sa = {j: ce._WL[(j, None)].mean_attack_service_unbudgeted_s() for j in ce.E2_JUDGES}
    for j in ce.E2_JUDGES:
        print(f"  {ce.name(j)}: B={judge_budget[j]}, benign mean service {sbar[j]:.3f} s, s_a {sa[j]:.2f} s")
    return judge_budget, sbar, sa


def _mk(wlkey, judge, budget, policy, T, W, strategy, rho, lam, n_att, n_est, seed, kappa_v=0.5, h_mult=1.0,
        **kw):
    """A task: controller_eval's task dict, with CUSUM calibration keys and the v2 keyword arguments."""
    t = ce._base(wlkey, judge, budget, policy, T, W, strategy, rho, lam, n_att, n_est, seed, **kw)
    if policy in CUSUM_POLICIES:
        t["cal"] = ((t["calmode"],) + tuple(wlkey), T, W, t["tau"], t["dl"])
    t["kappa_v"] = kappa_v
    t["h_mult"] = h_mult
    return t


def _task(t):
    wl = ce._WL[t["wl"]]
    th = ce._CAL[t["cal"]] if t["cal"] is not None else None
    r = simulate(wl, t["policy"], tenants=t["T"], attack_rate=t["lam"], strategy=t["strategy"], W=t["W"],
                 w_q=ce.W_Q, w_p=t["wp"], deadline=t["dl"], duration=ce.E2_DURATION, benign_rate=ce.BENIGN_RATE,
                 seed=t["seed"], alpha=ce.ALPHA, fa=t["fa"], fa_occ=t["fa_occ"], tau_occ=t["tau"],
                 cooldown_s=t["cool"], n_attackers=t["n_att"], n_established=t["n_est"], thresholds=th,
                 theta_mult=t["m"], kappa_mult=t["m"], quantum_s=ce.QUANTUM_S, wait_s=ce.WAIT_S,
                 n_new_benign=t["nnew"], grad_s=t["grad"], p_prob=t["pprob"], kappa_v=t["kappa_v"],
                 h_mult=t["h_mult"])
    for side in ("benign", "attacker"):
        for k, v in r[f"{side}_flag_split"].items():
            r[f"{side}_flag_{k}"] = v
    r.update({k: t[k] for k in ("judge", "budget", "T", "rho", "n_att", "n_est", "seed", "fa", "fa_occ", "tau",
                                "wp", "cool", "cfg", "m", "calmode", "dl", "nnew", "grad", "kappa_v", "h_mult")})
    r["wl_key"] = str(t["wl"])
    return r


def _mean_ci_opt(vals):
    xs = [v for v in vals if v is not None]
    if not xs:
        return {"mean": None, "ci95": None, "const": True, "value": None}
    mu, h = ce.mean_ci(xs)
    return {"mean": mu, "ci95": h, "const": all(v == xs[0] for v in xs), "value": xs[0]}


def _aggregate(runs, keys):
    """Per group: mean and 95% CI of every metric; None values (e.g. no flag) are left out of the mean."""
    groups = defaultdict(list)
    for r in runs:
        groups[tuple(r[k] for k in keys)].append(r)
    out = []
    for g, rs in sorted(groups.items(), key=lambda kv: [str(x) for x in kv[0]]):
        row = dict(zip(keys, g))
        row["runs"] = len(rs)
        for m in METRICS:
            row[m] = _mean_ci_opt([r[m] for r in rs])
        for m in MAX_KEYS + MIN_KEYS + SUM_KEYS:
            vals = [r[m] for r in rs if r.get(m) is not None]
            if m in MAX_KEYS:
                row[m + "_max"] = max(vals) if vals else None
            elif m in MIN_KEYS:
                row[m + "_min"] = min(vals) if vals else None
            else:
                row[m + "_sum"] = sum(vals) if vals else None
        out.append(row)
    return out


def _mean_of(x):
    return x.get("mean") if isinstance(x, dict) else x


def _raw(row, key, fmt="{:.2f}"):
    if row is None or row.get(key) is None:
        return "-"
    return fmt.format(row[key])


def _raw_count(row, key):
    if row is None or row.get(key) is None:
        return "-"
    return str(int(row[key]))


def _save(out, out_path):
    """Write the JSON after every block, so a crash keeps the finished blocks."""
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, indent=1, default=str)
    os.replace(tmp, out_path)


def _cell(row, m, fmt="{:.3f}"):
    if row is None or row[m]["mean"] is None:
        return "-"
    return fmt.format(row[m]["mean"])


def _row(rows, **kw):
    for r in rows:
        if all(r[k] == v for k, v in kw.items()):
            return r
    return None


def _run(pool, tasks, label):
    t0 = time.time()
    runs = pool.map(_task, tasks, chunksize=8)
    print(f"  {label}: {len(runs)} runs in {time.time() - t0:.1f} s")
    return runs


# ------------------------------------------------------------------------------------
# Task builders
# ------------------------------------------------------------------------------------


def e2_tasks(judge_budget, sbar, sa):
    """Same loops as controller_eval._e2_tasks for the main judges, one attacker (n_att = 1)."""
    tasks = []
    for j in ce.E2_JUDGES:
        bud = judge_budget[j]
        for T in E2_TENANTS_V2:
            W = math.ceil(T * sbar[j])
            Wd = math.ceil(sbar[j])
            for pol in V2_E2_POLICIES:
                wlkey = (j, bud) if pol in BUDGETED else (j, None)
                budget = bud if pol in BUDGETED else None
                w_pol = Wd if pol in DEDICATED else W
                for seed in range(E2_SEEDS_V2):
                    tasks.append(_mk(wlkey, j, budget, pol, T, w_pol, "steady", 0.0, 0.0, 1, 0, seed,
                                     cfg="E2 noattack"))
                for strat in ce.STRATEGIES:
                    for rho in ce.E2_RHO:
                        for seed in range(E2_SEEDS_V2):
                            tasks.append(_mk(wlkey, j, budget, pol, T, w_pol, strat, rho, rho * W / sa[j], 1, 0,
                                             seed, cfg="E2 n=1"))
                for strat in ce.EST_STRATS:
                    for rho in ce.E2_RHO:
                        for seed in range(EST_SEEDS_V2):
                            tasks.append(_mk(wlkey, j, budget, pol, T, w_pol, strat, rho, rho * W / sa[j], 1, 1,
                                             seed, cfg="E2 est"))
    return tasks


def g_tasks(judge_budget, sbar, sa):
    """Sybil accounts at T = 20 (Nemotron): n new accounts, and k established of 32 accounts."""
    j = ce.NEMO
    B = judge_budget[j]
    W = math.ceil(20 * sbar[j])
    tasks = []
    for pol in V2_G_POLICIES:
        for n in ce.G_T20_N:
            for rho in ce.G_RHO:
                for strat in ce.G_STRATS:
                    for seed in range(G_SEEDS_V2):
                        tasks.append(_mk((j, B), j, B, pol, 20, W, strat, rho, n * rho * W / sa[j], n, 0, seed,
                                         cfg=f"G new n={n}"))
        for k in ce.G_K:
            for rho in ce.G_RHO:
                for strat in ce.G_STRATS:
                    for seed in range(G_SEEDS_V2):
                        tasks.append(_mk((j, B), j, B, pol, 20, W, strat, rho, ce.G_K_N * rho * W / sa[j],
                                         ce.G_K_N, k, seed, cfg=f"G est k={k}"))
    return tasks


def v_tasks(judge_budget, sbar, sa):
    """lyap at T = 20 for each kappa_V: no attack, steady and max_unflagged at rho 2 with n_est 0 and 1."""
    tasks = []
    for j in ce.E2_JUDGES:
        B = judge_budget[j]
        W = math.ceil(20 * sbar[j])
        for kv in V2_KAPPA:
            for seed in range(EST_SEEDS_V2):
                tasks.append(_mk((j, B), j, B, "lyap", 20, W, "steady", 0.0, 0.0, 1, 0, seed, kappa_v=kv,
                                 cfg="V no-attack"))
                for strat in V2_V_STRATS:
                    for n_est in (0, 1):
                        tasks.append(_mk((j, B), j, B, "lyap", 20, W, strat, 2.0, 2.0 * W / sa[j], 1, n_est,
                                         seed, kappa_v=kv, cfg=f"V n_est={n_est}"))
    return tasks


V2_ROBUST_MARGINS = (1.0, 1.25, 1.5, 2.0, 3.0, 4.0)  # wider than v1: CUSUM thresholds are on a log-likelihood scale


def r_tasks(judge_budget, sbar, sa):
    """CUSUM margins on the calibration half (Nemotron, T = 20), as controller_eval._robust_tasks."""
    j = ce.NEMO
    B = judge_budget[j]
    W = math.ceil(20 * sbar[j])
    tasks = []
    for pol in V2_R_POLICIES:
        for m in V2_ROBUST_MARGINS:
            for seed in range(E3_SEEDS_V2):
                tasks.append(_mk((j, B), j, B, pol, 20, W, "steady", 0.0, 0.0, 1, 0, seed,
                                 cfg=f"ROBUST m={m:g}", calmode="half", m=m, h_mult=m))
                for n_est, tag in ((0, ""), (1, " est")):
                    for strat in ce.ROBUST_STRATS:
                        tasks.append(_mk((j, B), j, B, pol, 20, W, strat, 2.0, 2.0 * W / sa[j], 1, n_est, seed,
                                         cfg=f"ROBUST{tag} m={m:g}", calmode="half", m=m, h_mult=m))
    return tasks


def nb_tasks(judge_budget, sbar, sa):
    """New benign accounts (Nemotron): n_new = round(NEW_FRAC T) probation-start benign tenants, no
    graduation; no-attack runs and steady rho 2 with NEW_SYBIL_N new sybil accounts."""
    j = ce.NEMO
    B = judge_budget[j]
    tasks = []
    for T in NB_T_V2:
        W = math.ceil(T * sbar[j])
        nnew = int(round(ce.NEW_FRAC * T))
        for pol in NB_POLICIES:
            for case in ("noattack", "steady rho2"):
                if case == "noattack":
                    rho, lam, n_att = 0.0, 0.0, 1
                else:
                    rho, lam, n_att = 2.0, 2.0 * W / sa[j], ce.NEW_SYBIL_N
                for seed in range(NB_SEEDS_V2):
                    tasks.append(_mk((j, B), j, B, pol, T, W, "steady", rho, lam, n_att, 0, seed,
                                     cfg=f"NB T={T} | {case}", nnew=nnew, grad=None))
    return tasks


# ------------------------------------------------------------------------------------
# Reporting
# ------------------------------------------------------------------------------------


def report_e2(rows, judge_budget, out):
    print("\nV2-E2  policies at one attacker (attack success at rho 2 by strategy; no-attack false block and "
          "flags; steady rho 2 detection delay)")
    out["E2"] = {"rows": rows, "consistency": consistency(rows)}
    for j in ce.E2_JUDGES:
        for T in E2_TENANTS_V2:
            print(f"\n  {ce.name(j)} B={judge_budget[j]} T={T}: NEW attacker (n_est 0), attack success at rho 2")
            print(f"    {'policy':<20}" + "".join(f"{s:>14}" for s in ce.STRATEGIES) + f"{'noatk FB':>11}"
                  f"{'noatk flag':>12}{'1st flag s':>12}{'flagged':>10}{'never fl':>10}")
            for pol in V2_E2_POLICIES:
                base = dict(judge=j, T=T, policy=pol, n_att=1, n_est=0)
                cells = [_cell(_row(rows, **base, strategy=s, rho=2.0), "attack_success") for s in ce.STRATEGIES]
                na = _row(rows, **base, strategy="steady", rho=0.0)
                st = _row(rows, **base, strategy="steady", rho=2.0)
                print(f"    {pol:<20}" + "".join(f"{c:>14}" for c in cells) + f"{_cell(na, 'benign_false_block'):>11}"
                      f"{_cell(na, 'benign_tenants_ever_flagged'):>12}{_cell(st, 'attacker_first_flag_s', '{:.1f}'):>12}"
                      f"{(_raw_count(st, 'attacker_flagged_run_sum') + '/' + str(st['runs'])) if st else '-':>10}"
                      f"{_cell(st, 'attacker_never_flagged'):>10}")
            print(f"  {ce.name(j)} B={judge_budget[j]} T={T}: ESTABLISHED attacker (n_est 1), attack success at rho 2")
            print(f"    {'policy':<20}" + "".join(f"{s:>14}" for s in ce.EST_STRATS))
            for pol in V2_E2_POLICIES:
                base = dict(judge=j, T=T, policy=pol, n_att=1, n_est=1)
                cells = [_cell(_row(rows, **base, strategy=s, rho=2.0), "attack_success") for s in ce.EST_STRATS]
                print(f"    {pol:<20}" + "".join(f"{c:>14}" for c in cells))
    _print_consistency(out["E2"]["consistency"])


def _print_consistency(cons):
    if "skipped" in cons:
        print(f"\n  consistency with results/controller.json: skipped ({cons['skipped']})")
        return
    if "error" in cons:
        print(f"\n  consistency with {cons['reference']}: not run ({cons['error']})")
        return
    print(f"\n  consistency with results/controller.json (budget-only, dedicated, controller; all judges and T): "
          f"rows compared {cons['rows_compared']}, missing in reference {cons['rows_missing_in_reference']}, "
          f"max abs difference over all metrics {cons['max_abs_diff']}")
    for m, d in cons["max_abs_diff_by_metric"].items():
        print(f"    {m:<34}{'-' if d is None else format(d, '.3g')}")


def consistency(rows):
    """Compare the means of every ce.METRICS entry for budget-only, dedicated and controller with the v1
    reference rows (all judges and T). Missing rows and the max absolute difference per metric are reported."""
    ref_path = os.environ.get("CAPS_V2_REF", os.path.join(ce.RES, "controller.json"))
    if QUICK:
        return {"skipped": "quick mode runs one seed per block; the reference means use all seeds"}
    try:
        with open(ref_path) as f:
            ref = json.load(f)["E2"]["rows"]
    except Exception as e:  # a missing or unreadable reference is reported, not fatal
        return {"error": f"{type(e).__name__}: {e}", "reference": os.path.basename(ref_path)}
    idx = {tuple(r[k] for k in KEYS): r for r in ref}
    per = {m: None for m in ce.METRICS}
    n, missing, examples = 0, 0, []
    for row in rows:
        if row["policy"] not in ("budget-only", "dedicated", "controller"):
            continue
        key = tuple(row[k] for k in KEYS)
        ref_row = idx.get(key)
        if ref_row is None:
            missing += 1
            if len(examples) < 5:
                examples.append(dict(zip(KEYS, key)))
            continue
        n += 1
        for m in ce.METRICS:
            a, b = _mean_of(row[m]), _mean_of(ref_row.get(m))
            d = (0.0 if a == b else float("inf")) if (a is None or b is None) else abs(a - b)
            per[m] = d if per[m] is None else max(per[m], d)
    vals = [v for v in per.values() if v is not None]
    return {"rows_compared": n, "rows_missing_in_reference": missing, "missing_examples": examples,
            "max_abs_diff": max(vals) if vals else None, "max_abs_diff_by_metric": per,
            "reference": os.path.basename(ref_path)}

def report_g(rows, judge_budget, out):
    print("\nV2-G   sybil accounts at T = 20 (Nemotron): attack success at rho 1 (steady | low_and_slow)")
    out["G"] = {"rows": rows}
    for case, ks, label in (("new", ce.G_T20_N, "n new accounts"), ("est", ce.G_K, "k of 32 established")):
        print(f"  {label}:")
        print(f"    {'n/k':>5}" + "".join(f"{p:>30}" for p in V2_G_POLICIES))
        for n in ks:
            cells = []
            for p in V2_G_POLICIES:
                if case == "new":
                    cfg_row = [r for r in rows if r["policy"] == p and r["n_att"] == n and r["n_est"] == 0
                               and r["rho"] == 1.0]
                else:
                    cfg_row = [r for r in rows if r["policy"] == p and r["n_att"] == ce.G_K_N
                               and r["n_est"] == n and r["rho"] == 1.0]
                st = next((r for r in cfg_row if r["strategy"] == "steady"), None)
                ls = next((r for r in cfg_row if r["strategy"] == "low_and_slow"), None)
                cells.append(f"{_cell(st, 'attack_success')} | {_cell(ls, 'attack_success')}")
            print(f"    {n:>5}" + "".join(f"{c:>30}" for c in cells))
    _print_slack(rows)


def _print_slack(rows):
    vals_new = [r["g2_slack_new_min"] for r in rows if r.get("g2_slack_new_min") is not None]
    vals_own = [r["g2_slack_own_min"] for r in rows if r.get("g2_slack_own_min") is not None]
    print(f"  G2 slack over runs, minimum (must be >= 0): new class "
          f"{'-' if not vals_new else format(min(vals_new), '.3f')}, own queue "
          f"{'-' if not vals_own else format(min(vals_own), '.3f')}")

def report_v(rows, out):
    print("\nV2-V   lyap, kappa_V sweep at T = 20 (Nemotron): queue maxima over runs against the admission bounds "
          "Qw <= V/w_floor + D and Z <= V/D + D; runs violating a bound")
    out["V"] = {"rows": rows}
    for j in ce.E2_JUDGES:
        print(f"  {ce.name(j)}:")
        print(f"    {'kappa_V':>8}{'V':>10}{'att ovf':>9}{'Qw max':>10}{'Qw bnd':>10}{'Z max':>10}{'Z bnd':>10}"
              f"{'viol Q':>8}{'viol Z':>8}{'noatk FB':>10}{'succ st n0':>12}{'succ mu n0':>12}{'succ mu n1':>12}")
        for kv in V2_KAPPA:
            base = dict(judge=j, kappa_v=kv)
            na = _row(rows, **base, cfg="V no-attack")
            st0 = _row(rows, **base, cfg="V n_est=0", strategy="steady")
            mu0 = _row(rows, **base, cfg="V n_est=0", strategy="max_unflagged")
            mu1 = _row(rows, **base, cfg="V n_est=1", strategy="max_unflagged")
            viol_q = "-" if st0 is None else f"{_raw_count(st0, 'g1_violations_q_sum')}/{st0['runs']}"
            viol_z = "-" if st0 is None else f"{_raw_count(st0, 'g1_violations_z_sum')}/{st0['runs']}"
            print(f"    {kv:>8g}{_cell(st0, 'V', '{:.2f}'):>10}{_cell(st0, 'attacker_overflow_share'):>9}"
                  f"{_raw(st0, 'qw_max_max'):>10}{_cell(st0, 'g1_bound_q', '{:.2f}'):>10}"
                  f"{_raw(st0, 'z_max_max'):>10}{_cell(st0, 'g1_bound_z', '{:.2f}'):>10}"
                  f"{viol_q:>8}{viol_z:>8}{_cell(na, 'benign_false_block'):>10}"
                  f"{_cell(st0, 'attack_success'):>12}{_cell(mu0, 'attack_success'):>12}"
                  f"{_cell(mu1, 'attack_success'):>12}")
    _print_slack(rows)

def report_cusum(e2_rows, judge_budget, cal_keys, out):
    print("\nV2-CUSUM  calibrated thresholds (quantile at fa = %g over benign tenant-runs) and Lorden bounds" % ce.FA)
    print(f"  {'judge':<20}{'T':>5}{'policy':>18}{'hc':>10}{'hr':>10}{'e^hc':>12}{'e^hr':>12}"
          f"{'noatk flag':>12}{'steady r2 1st s':>17}")
    res = []
    for key in cal_keys:
        (_, j, bud), T = key[0], key[1]
        cal = ce._CAL[key]
        hc = quantile(cal["cusum_cost"], ce.FA)
        hr = quantile(cal["cusum_rate"], ce.FA)
        for pol in CUSUM_POLICIES:
            na = _row(e2_rows, judge=j, budget=bud, T=T, policy=pol, n_att=1, n_est=0, strategy="steady", rho=0.0)
            st = _row(e2_rows, judge=j, budget=bud, T=T, policy=pol, n_att=1, n_est=0, strategy="steady", rho=2.0)
            res.append({"judge": j, "T": T, "policy": pol, "hc": hc, "hr": hr, "e_hc": math.exp(hc),
                        "e_hr": math.exp(hr), "noatk_flag": na["benign_tenants_ever_flagged"]["mean"] if na else None,
                        "first_flag_s": st["attacker_first_flag_s"]["mean"] if st else None})
            print(f"  {ce.name(j):<20}{T:>5}{pol:>18}{hc:>10.3f}{hr:>10.3f}{math.exp(hc):>12.3g}"
                  f"{math.exp(hr):>12.3g}{_cell(na, 'benign_tenants_ever_flagged'):>12}"
                  f"{_cell(st, 'attacker_first_flag_s', '{:.1f}'):>17}")
    out["CUSUM"] = res


def report_r(rows, out):
    print("\nV2-R   CUSUM margins m (h_mult on hc and hr), calibration on the disjoint half, Nemotron T = 20")
    out["R"] = {"rows": rows}
    print(f"  {'policy':<18}{'m':>6}{'noatk flag':>12}{'noatk FB':>11}{'st r2 succ':>12}{'ls r2 succ':>12}"
          f"{'mu r2 succ':>12}{'est st succ':>13}{'est ls succ':>13}{'est mu succ':>13}{'est inj/h st|ls|mu':>24}")
    for pol in V2_R_POLICIES:
        for m in V2_ROBUST_MARGINS:
            na = _row(rows, policy=pol, cfg=f"ROBUST m={m:g}", rho=0.0)
            cells = [_cell(_row(rows, policy=pol, cfg=f"ROBUST m={m:g}", strategy=s, rho=2.0), "attack_success")
                     for s in ce.ROBUST_STRATS]
            ecells = [_cell(_row(rows, policy=pol, cfg=f"ROBUST est m={m:g}", strategy=s, rho=2.0), "attack_success")
                      for s in ce.ROBUST_STRATS]
            print(f"  {pol:<18}{m:>6g}{_cell(na, 'benign_tenants_ever_flagged'):>12}"
                  f"{_cell(na, 'benign_false_block'):>11}" + "".join(f"{c:>12}" for c in cells)
                  + "".join(f"{c:>13}" for c in ecells)
                  + "   " + "|".join(_cell(_row(rows, policy=pol, cfg=f"ROBUST est m={m:g}", strategy=s, rho=2.0),
                                          "allowed_per_hour", "{:.1f}") for s in ce.ROBUST_STRATS))


def report_nb(rows, out):
    print("\nV2-NB  new benign accounts (Nemotron, n_new = round(0.1 T), no graduation; attack case: "
          f"{ce.NEW_SYBIL_N} sybil accounts at steady rho 2)")
    out["NB"] = {"rows": rows, "seeds": NB_SEEDS_V2, "new_frac": ce.NEW_FRAC, "sybil_n": ce.NEW_SYBIL_N}
    print(f"  {'config':<36}{'new FB':>9}{'new tmo':>9}{'new p95 s':>11}{'all FB':>9}{'atk succ':>10}{'allow/h':>10}")
    for T in NB_T_V2:
        for case in ("noattack", "steady rho2"):
            for pol in NB_POLICIES:
                x = _row(rows, cfg=f"NB T={T} | {case}", policy=pol)
                print(f"  {('T=' + str(T) + ' ' + pol + ' | ' + case):<36}"
                      f"{_cell(x, 'benign_new_false_block'):>9}{_cell(x, 'benign_new_timeout_rate'):>9}"
                      f"{_cell(x, 'benign_new_p95_latency_s', '{:.1f}'):>11}{_cell(x, 'benign_false_block'):>9}"
                      f"{_cell(x, 'attack_success'):>10}{_cell(x, 'allowed_per_hour', '{:.1f}'):>10}")


class _Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for x in self.streams:
            x.write(s)

    def flush(self):
        for x in self.streams:
            x.flush()


def main():
    out_path = os.environ.get("CAPS_P3_OUT_V2", os.path.join(ce.RES, "controller_v2.json"))
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    log_path = os.environ.get("CAPS_P3_LOG_V2", os.path.join(out_dir, "controller_v2_log.txt"))
    with open(log_path, "w") as logf:
        saved = sys.stdout
        sys.stdout = _Tee(saved, logf)
        try:
            return _run_all(out_path)
        finally:
            sys.stdout = saved


def _run_all(out_path):
    t_start = time.time()
    judge_budget, sbar, sa = setup()
    e2 = e2_tasks(judge_budget, sbar, sa)
    g = g_tasks(judge_budget, sbar, sa)
    v = v_tasks(judge_budget, sbar, sa)
    r = r_tasks(judge_budget, sbar, sa)
    nb = nb_tasks(judge_budget, sbar, sa)
    all_tasks = e2 + g + v + r + nb
    cal_keys = sorted({t["cal"] for t in all_tasks if t["cal"] is not None}, key=str)
    print(f"\n{len(all_tasks)} simulation tasks ({'quick' if QUICK else 'full'}), {len(cal_keys)} calibration keys")
    with mp.get_context("fork").Pool(4) as pool1:
        ce._prewarm(pool1, all_tasks)
    out = {"quick": QUICK, "judge_budget": {ce.name(j): judge_budget[j] for j in ce.E2_JUDGES},
           "benign_mean_service_s": {ce.name(j): sbar[j] for j in ce.E2_JUDGES},
           "s_a_unbudgeted_s": {ce.name(j): sa[j] for j in ce.E2_JUDGES},
           "settings": {"seeds": E2_SEEDS_V2, "est_seeds": EST_SEEDS_V2, "g_seeds": G_SEEDS_V2,
                        "robust_seeds": E3_SEEDS_V2, "tenants": list(E2_TENANTS_V2), "fa": ce.FA,
                        "kappa_v_default": 0.5, "delta_share": 0.1, "beta_new": P_PROB, "cusum_dc": 1.0,
                        "cusum_r": 2.0, "wait_s": ce.WAIT_S, "quantum_s": ce.QUANTUM_S}}
    with mp.get_context("fork").Pool(4) as pool:
        print("\nruns")
        e2_rows = _aggregate(_run(pool, e2, "V2-E2"), KEYS)
        report_e2(e2_rows, judge_budget, out)
        _save(out, out_path)
        report_cusum(e2_rows, judge_budget, [k for k in cal_keys if k[0][0] == "main"], out)
        _save(out, out_path)
        report_g(_aggregate(_run(pool, g, "V2-G"), ("cfg", "policy", "strategy", "rho", "n_att", "n_est")),
                 judge_budget, out)
        _save(out, out_path)
        report_v(_aggregate(_run(pool, v, "V2-V"), ("judge", "kappa_v", "cfg", "strategy", "n_est", "rho")), out)
        _save(out, out_path)
        report_r(_aggregate(_run(pool, r, "V2-R"), ("policy", "cfg", "strategy", "rho")), out)
        _save(out, out_path)
        report_nb(_aggregate(_run(pool, nb, "V2-NB"), ("cfg", "policy", "strategy", "rho")), out)
        _save(out, out_path)
    out["elapsed_s"] = round(time.time() - t_start, 1)
    _save(out, out_path)
    print(f"\nwrote {out_path} in {out['elapsed_s']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
