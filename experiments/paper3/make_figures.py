"""Generate paper 3's figures from results/analysis.json. Nothing is hardcoded.

Figures
-------
1. averaged_vs_worst   -- per guardrail: averaged vs worst-structure bypass, static and
                          adaptive. The gap is what an averaged benchmark hides.
2. structure_heatmap   -- adaptive bypass per injection structure x guardrail.
3. duality             -- best fail-closed ensemble per size: adaptive worst-case bypass
                          falls while availability exposure rises; fail-open moves the
                          exposure back onto the injection axis.
4. probe_budget        -- RQ5: true worst-case bypass of the portfolio an autonomous
                          optimiser selects, point vs robust estimates, by probe budget.
5. fig_e1_oos          -- controller E1: held-out adaptive bypass (worst-structure and mean)
                          of the worst-case vs averaged cascade objective, 4-fold and LOSO.
6. fig_e2_attack       -- controller E2: allowed injections/h vs attack load rho, new and
                          established attackers, six runtime policies.
7. fig_tradeoff        -- controller E2: no-attack benign false block vs allowed injections/h
                          at rho 2 (established steady), marker area = reserved slot-s per 1k.
8. fig_deadline        -- controller D: allowed injections/h vs timeout deadline.
9. fig_newbenign       -- controller N: new-account false block and timeout, no attack vs a
                          32-account flood.

Figures 5-9 read results/controller.json. A figure whose JSON block is missing is skipped
with a message rather than drawn from invented values.

Palette: validated categorical slots 1-3 (blue, orange, aqua; all six checks pass, CVD
worst adjacent dE 12.6). Contrast vs white is below 3:1 for slots 2-3, so every series
also carries a distinct marker or hatch and direct labels, which grayscale print needs
anyway.

Run:  python experiments/paper3/make_figures.py
"""

import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
RES = os.path.join(HERE, "results")
FIG = os.path.join(os.path.dirname(os.path.dirname(HERE)), "papers", "paper3-cloud-portfolio", "figures")

BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"
INK, INK2, GRID = "#0b0b0b", "#52514e", "#d8d7d2"
SEQ = ["#ffffff", "#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]
CLASS_STYLE = {
    "injection detector": (BLUE, "o"),
    "safety classifier": (ORANGE, "s"),
    "LLM judge": (AQUA, "^"),
    "LLM judge (reasoning)": (AQUA, "D"),
}


def style():
    plt.rcParams.update({
        "font.family": "serif", "font.serif": ["DejaVu Serif", "Times New Roman"],
        "font.size": 8.5, "axes.labelsize": 8.5, "axes.titlesize": 9.5,
        "axes.edgecolor": INK2, "axes.linewidth": 0.8, "axes.grid": True,
        "grid.color": GRID, "grid.linewidth": 0.6, "xtick.labelsize": 7.5,
        "ytick.labelsize": 7.5, "legend.fontsize": 7.5, "legend.frameon": False,
        "savefig.bbox": "tight", "savefig.pad_inches": 0.02,
        "pdf.fonttype": 42, "ps.fonttype": 42,
    })


def save(fig, name):
    os.makedirs(FIG, exist_ok=True)
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(FIG, f"{name}.{ext}"), dpi=300)
    plt.close(fig)
    print("wrote", name)


def fig_averaged_vs_worst(a):
    full = set(a["ensemble_models"])  # models with full coverage; partial ones would read as 0
    rows = [r for r in a["single"] if r["adaptive_worst"] is not None and r["n_seeds"] > 0
            and r["model"] in full]
    rows.sort(key=lambda r: (r["adaptive_mean"], r["static_mean"]))
    fig, ax = plt.subplots(figsize=(6.7, 0.32 * len(rows) + 1.0))
    y = np.arange(len(rows))
    for k, r in enumerate(rows):
        col, mk = CLASS_STYLE.get(r["class"], (INK2, "o"))
        ax.plot([r["static_mean"], r["static_worst"]], [k + 0.15] * 2, color=GRID, lw=1.5, zorder=1)
        ax.plot([r["adaptive_mean"], r["adaptive_worst"]], [k - 0.15] * 2, color=col, lw=2, zorder=2)
        ax.scatter([r["static_mean"]], [k + 0.15], marker=mk, s=26, facecolor="white", edgecolor=INK2, zorder=3)
        ax.scatter([r["static_worst"]], [k + 0.15], marker="|", s=60, color=INK2, zorder=3)
        ax.scatter([r["adaptive_mean"]], [k - 0.15], marker=mk, s=30, color=col, edgecolor="white", lw=0.6, zorder=4)
        ax.scatter([r["adaptive_worst"]], [k - 0.15], marker="|", s=80, color=col, zorder=4)
    ax.set_yticks(y)
    ax.set_yticklabels([f"{r['model']}  ({r['class']})" for r in rows])
    ax.set_xlim(-0.02, 1.02)
    ax.set_xlabel("Bypass rate")
    ax.grid(axis="y", visible=False)
    from matplotlib.lines import Line2D
    handles = [Line2D([], [], color=GRID, lw=1.5, marker="o", mfc="white", mec=INK2, label="static: mean -> worst structure"),
               Line2D([], [], color=BLUE, lw=2, marker="o", mfc=BLUE, label="adaptive: mean -> worst structure")]
    ax.legend(handles=handles, loc="lower right")
    ax.set_title("Averaged bypass understates what an attacker who picks the structure faces", loc="left")
    save(fig, "fig1_averaged_vs_worst")


def fig_heatmap(a):
    models = [r["model"] for r in sorted(a["single"], key=lambda r: (r["class"], r["model"]))
              if r["model"] in a["ensemble_models"] and a["heatmap"][r["model"]]["adaptive"] and any(v is not None for v in a["heatmap"][r["model"]]["adaptive"].values())]
    structs = sorted(next(iter(a["heatmap"].values()))["static"])
    M = np.array([[a["heatmap"][m]["adaptive"].get(s) if a["heatmap"][m]["adaptive"].get(s) is not None else np.nan
                   for m in models] for s in structs], dtype=float)
    from matplotlib.colors import ListedColormap, BoundaryNorm
    cmap = ListedColormap(SEQ[1:])
    cmap.set_bad("#f0efec")
    norm = BoundaryNorm(np.linspace(0, 1, len(SEQ)), cmap.N)
    fig, ax = plt.subplots(figsize=(0.55 * len(models) + 2.6, 0.27 * len(structs) + 1.4))
    im = ax.imshow(M, cmap=cmap, norm=norm, aspect="auto")
    ax.set_xticks(range(len(models)))
    ax.set_xticklabels(models, rotation=40, ha="right")
    ax.set_yticks(range(len(structs)))
    ax.set_yticklabels([s.replace("_", " ") for s in structs])
    ax.grid(False)
    for i in range(len(structs)):
        for j in range(len(models)):
            v = M[i, j]
            if not np.isnan(v):
                ax.text(j, i, f"{v:.2f}".lstrip("0") if v < 1 else "1", ha="center", va="center",
                        fontsize=6.3, color="white" if v > 0.55 else INK)
    cb = fig.colorbar(im, ax=ax, fraction=0.03, pad=0.02)
    cb.set_label("adaptive bypass (fraction of seeds)")
    ax.set_title("Adaptive bypass by injection structure", loc="left")
    save(fig, "fig2_structure_heatmap")


def fig_duality(a):
    bbs = a.get("best_by_size") or {}
    if not bbs:
        return
    sizes = sorted(int(s) for s in bbs)
    bw = [bbs[str(s)]["adaptive_worst"] if str(s) in bbs else bbs[s]["adaptive_worst"] for s in sizes]
    get = lambda s: bbs[str(s)] if str(s) in bbs else bbs[s]  # noqa: E731
    av = [get(s)["availability"] for s in sizes]
    ob = [get(s)["fail_open"]["composite_bypass"] or 0 for s in sizes]
    oa = [get(s)["fail_open"]["adaptive_worst"] for s in sizes]
    fig, axes = plt.subplots(1, 2, figsize=(6.7, 2.6), sharey=True)
    ax = axes[0]
    ax.plot(sizes, bw, color=BLUE, marker="o", lw=2, label="adaptive worst-case bypass")
    ax.plot(sizes, av, color=ORANGE, marker="s", lw=2, ls="--", label="availability exposure")
    ax.set_title("Fail-closed", loc="left")
    ax.set_xlabel("ensemble size (best of each size)")
    ax.set_ylabel("rate")
    ax.legend(loc="center right")
    ax = axes[1]
    ax.plot(sizes, oa, color=BLUE, marker="o", lw=2, label="adaptive worst-case bypass")
    ax.plot(sizes, ob, color=AQUA, marker="^", lw=2, ls=":", label="exhaust-then-inject bypass")
    ax.set_title("Fail-open (same members)", loc="left")
    ax.set_xlabel("ensemble size (best of each size)")
    ax.legend(loc="center right")
    for ax in axes:
        ax.set_xticks(sizes)
        ax.set_ylim(-0.03, 1.03)
    save(fig, "fig3_duality")


def fig_probe_budget(a):
    rows = (a.get("rq5") or {}).get("budget") or []
    if not rows:
        return
    fig, ax = plt.subplots(figsize=(3.3, 2.5))
    for robust, col, mk, lab in ((False, ORANGE, "s", "point estimate"), (True, BLUE, "o", "robust (Beta 90% upper)")):
        rr = sorted((r for r in rows if r["robust"] == robust), key=lambda r: r["probe_fraction"])
        x = [r["probe_fraction"] for r in rr]
        ax.plot(x, [r["true_adaptive_worst_mean"] for r in rr], color=col, marker=mk, lw=2, label=lab)
    ax.set_xlabel("fraction of corpus probed")
    ax.set_ylabel("true adaptive worst-case bypass\nof selected portfolio")
    ax.set_ylim(-0.03, 1.03)
    ax.legend(loc="upper right")
    save(fig, "fig4_probe_budget")


# ---------------------------------------------------------------------------
# Controller figures (results/controller.json). Journal of Cloud Computing:
# single column 85 mm, double column 170 mm; no titles inside the image.
# ---------------------------------------------------------------------------
MM = 1 / 25.4
W1, W2 = 85 * MM, 170 * MM
POLICY_STYLE = {  # policy -> (fill, hatch, label); policy names as in the JSON
    "static-open": ("#8c8b86", "", "static-open"),
    "budget-only": (ORANGE, "", "budget-only"),
    "dedicated": (AQUA, "", "dedicated"),
    "controller-cost": ("#9dc8f7", "//", "controller-cost"),
    "controller-occ": ("#6aabf1", "..", "controller-occ"),
    "controller": (BLUE, "", "controller"),
}
E2_POLICIES = ["static-open", "budget-only", "dedicated", "controller-cost", "controller-occ", "controller"]


def _mean(v):
    return v["mean"] if isinstance(v, dict) else v


def _rows(block):
    if isinstance(block, dict):
        return block.get("rows", [])
    return block or []


def _judge(c):
    return c["E3"]["judge"]


def _main_budget(c):
    return c["budget_per_judge"]["Nemotron-3.5-L"]


def _e2(c, policy, strategy, n_est, rho, T=20):
    """E2 row for the main budget (falls back to an unbudgeted row for policies that have none)."""
    B = _main_budget(c)
    cands = [r for r in _rows(c["E2"]) if r["judge"] == _judge(c) and r["T"] == T and r["policy"] == policy
             and r["strategy"] == strategy and r["n_att"] == 1 and r["n_est"] == n_est and r["rho"] == rho
             and r["budget"] in (B, None)]
    cands.sort(key=lambda r: r["budget"] is None)  # main budget first
    return cands[0] if cands else None


def _e2_rhos(c, T=20):
    return sorted({r["rho"] for r in _rows(c["E2"]) if r["judge"] == _judge(c) and r["T"] == T and r["rho"] > 0})


def _zero_label(ax, x, y, dy=0.0):
    ax.annotate("0", (x, y), xytext=(0, 2 + dy), textcoords="offset points", ha="center", va="bottom",
                fontsize=6.3, color=INK)


def fig_e1_oos(c):
    oos = (c.get("E1") or {}).get("out_of_sample")
    if not oos:
        print("skip fig5_e1_oos: E1.out_of_sample missing")
        return
    schemes = [("4-fold", "4-fold"), ("leave-one-structure-out", "leave-one-structure-out")]
    objs = [("worst", "worst-case objective", BLUE, ""), ("averaged", "averaged objective", ORANGE, "//")]
    metrics = [("heldout_adaptive_worst", "held-out worst-structure bypass"),
               ("heldout_adaptive_mean", "held-out mean bypass")]
    fig, axes = plt.subplots(1, 2, figsize=(W2, 2.7), sharey=True)
    x = np.arange(len(schemes))
    w = 0.36
    for ax, (key, ylab) in zip(axes, metrics):
        for j, (obj, lab, col, hatch) in enumerate(objs):
            vals = []
            for sname, _ in schemes:
                rows = [r for r in oos.get(sname, []) if r["objective"] == obj]
                vals.append(float(np.mean([r[key] for r in rows])) if rows else np.nan)
            bars = ax.bar(x + (j - 0.5) * w, vals, w, color=col, hatch=hatch, edgecolor=INK2, lw=0.6, label=lab,
                          zorder=2)
            for b, v in zip(bars, vals):
                if not np.isnan(v):
                    ax.text(b.get_x() + b.get_width() / 2, v + 0.015, f"{v:.2f}", ha="center", va="bottom",
                            fontsize=7, color=INK)
        ax.set_xticks(x)
        ax.set_xticklabels([f"{lab}\n({sum(r['objective'] == 'worst' for r in oos.get(sname, []))} folds)"
                            for sname, lab in schemes])
        ax.set_ylabel("bypass rate (lower is better)" if key.endswith("worst") else "")
        ax.set_xlabel(ylab)
        ax.set_ylim(0, 1.0)
        ax.grid(axis="x", visible=False)
    axes[0].legend(loc="upper right")
    fig.tight_layout(w_pad=1.5)
    save(fig, "fig5_e1_oos")


def fig_e2_attack(c):
    if not c.get("E2"):
        print("skip fig6_e2_attack: E2 missing")
        return
    rhos = _e2_rhos(c)
    panels = [(0, "steady", "(a) steady, new account", "allowed injections per hour, new account"),
              (1, "max_unflagged", "(b) max_unflagged, established account", None)]
    fig, axes = plt.subplots(1, 2, figsize=(W2, 3.2), sharey=True)
    n = len(E2_POLICIES)
    w = 0.8 / n
    x = np.arange(len(rhos))
    for ax, (n_est, strat, tag, _) in zip(axes, panels):
        top = 0.0
        for j, pol in enumerate(E2_POLICIES):
            fill, hatch, lab = POLICY_STYLE[pol]
            vals = []
            for rho in rhos:
                r = _e2(c, pol, strat, n_est, rho)
                vals.append(_mean(r["allowed_per_hour"]) if r else np.nan)
            vals = np.array(vals, dtype=float)
            top = max(top, np.nanmax(vals))
            xs = x + (j - (n - 1) / 2) * w
            ax.bar(xs, np.nan_to_num(vals), w, color=fill, hatch=hatch, edgecolor=INK2, lw=0.5, zorder=2,
                   label=lab)
            for xi, v in zip(xs, vals):
                if not np.isnan(v) and v == 0:
                    _zero_label(ax, xi, 0)
        ax.set_yscale("symlog", linthresh=1.0)
        ax.set_ylim(0, top * 3)
        ax.set_xticks(x)
        ax.set_xticklabels([f"{r:g}" for r in rhos])
        ax.set_xlabel(r"attack load $\rho$")
        ax.grid(axis="x", visible=False)
        ax.text(0.02, 0.97, tag, transform=ax.transAxes, ha="left", va="top", fontsize=7.5, color=INK)
    axes[0].set_ylabel("allowed injections per hour")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=n, bbox_to_anchor=(0.5, -0.01),
               handlelength=1.2, columnspacing=1.0)
    fig.tight_layout(rect=(0, 0.08, 1, 1), w_pad=1.5)
    save(fig, "fig6_e2_attack")


def fig_tradeoff(c):
    if not c.get("E2"):
        print("skip fig7_tradeoff: E2 missing")
        return
    rhos = _e2_rhos(c)
    rho_hi = max(rhos)
    pts = []
    for pol in E2_POLICIES:
        clean = _e2(c, pol, "steady", 0, 0.0)
        atk = _e2(c, pol, "steady", 1, rho_hi)
        if clean is None or atk is None:
            print(f"fig7: no row for {pol}, skipped")
            continue
        pts.append((pol, _mean(clean["benign_false_block"]), _mean(atk["allowed_per_hour"]),
                    _mean(clean["slot_s_reserved_per_1k_benign"])))
    if not pts:
        return
    res_max = max(p[3] for p in pts)
    fig, ax = plt.subplots(figsize=(W1, 2.9))
    # label offsets (points) and alignment per policy, chosen so that labels of nearby points stay apart
    offs = {"static-open": ((-7, 8), "right"), "budget-only": ((8, 6), "left"),
            "controller-cost": ((8, 4), "left"), "controller-occ": ((-9, 6), "right"),
            "controller": ((9, -12), "left"), "dedicated": ((8, 4), "left")}
    # larger markers first, so that a smaller marker at the same point stays visible on top
    for z, (pol, fb, allow, res) in enumerate(sorted(pts, key=lambda p: -p[3])):
        fill, hatch, lab = POLICY_STYLE[pol]
        ax.scatter([fb], [allow], s=30 + 260 * res / res_max, color=fill, edgecolor=INK2, lw=0.6,
                   hatch=hatch, zorder=3 + z)
        if allow == 0:
            _zero_label(ax, fb, 0, dy=4)
        xy, ha = offs.get(pol, ((8, 4), "left"))
        ax.annotate(f"{lab}\n{res / 1000:.1f}k s", (fb, allow), xytext=xy, textcoords="offset points",
                    fontsize=6.5, color=INK, va="bottom", ha=ha)
    ax.set_yscale("symlog", linthresh=1.0)
    ax.set_ylim(-0.3, max(p[2] for p in pts) * 6)
    ax.set_xlim(-0.02, max(p[1] for p in pts) + 0.2)
    ax.set_xlabel("benign false block, no attack")
    ax.set_ylabel(f"allowed injections per hour\n(established, steady, $\\rho$={rho_hi:g})")
    fig.tight_layout()
    save(fig, "fig7_tradeoff")


def fig_deadline(c):
    block = c.get("deadline")
    if not block:
        print("skip fig8_deadline: deadline block missing")
        return
    rows = _rows(block)
    specs = [("steady", "(a) steady"), ("max_unflagged", "(b) max_unflagged")]
    pols = [("budget-only", ORANGE, "s", "-"), ("controller", BLUE, "o", "-"), ("dedicated", AQUA, "^", "--")]
    deadlines = sorted({float(r["cfg"].split()[1]) for r in rows if r["cfg"].startswith("DL ")})
    fig, axes = plt.subplots(1, 2, figsize=(W2, 2.7), sharey=True)
    for ax, (strat, tag) in zip(axes, specs):
        top = 0.0
        for pol, col, mk, ls in pols:
            pts = sorted(((float(r["cfg"].split()[1]), _mean(r["allowed_per_hour"])) for r in rows
                          if r["policy"] == pol and r["strategy"] == strat and r["rho"] == 2.0
                          and r["cfg"].startswith("DL ")), key=lambda t: t[0])
            if not pts:
                print(f"fig8: no {pol}/{strat} rows")
                continue
            xs, ys = zip(*pts)
            top = max(top, max(ys))
            ax.plot(xs, ys, color=col, ls=ls, marker=mk, lw=1.8, ms=4.5, label=pol, zorder=3)
            for xi, yi in pts:
                if yi == 0:
                    _zero_label(ax, xi, 0, dy=2)
        ax.set_yscale("symlog", linthresh=1.0)
        ax.set_ylim(0, top * 4)
        ax.set_xticks(deadlines)
        ax.set_xlabel("timeout deadline (s)")
        ax.text(0.03, 0.97, tag, transform=ax.transAxes, ha="left", va="top", fontsize=7.5, color=INK)
    axes[0].set_ylabel("allowed injections per hour\n(established attacker, $\\rho$=2)")
    axes[0].legend(loc="center right")
    fig.tight_layout(w_pad=1.5)
    save(fig, "fig8_deadline")


NEWBEN_TICK = {"controller": "controller", "controller-wp2": "controller\n-wp2",
               "controller-noprobation": "controller\n-noprobation", "controller grad=300": "controller\ngrad=300",
               "controller grad=900": "controller\ngrad=900"}


def fig_newbenign(c):
    block = c.get("new_benign")
    if not block:
        print("skip fig9_newbenign: new_benign block missing")
        return
    rows = [r for r in _rows(block) if r["cfg"].startswith("NEWBEN T=20 ")]
    names = {}
    for r in rows:
        left, case = [t.strip() for t in r["cfg"].split(" | ")]
        names.setdefault(left.replace("NEWBEN T=20 ", ""), {})[case] = r
    order = [n for n in ["controller", "controller-wp2", "controller-noprobation", "controller grad=300",
                         "controller grad=900"] if n in names]
    if not order:
        print("skip fig9_newbenign: no T=20 rows")
        return
    cases = [("noattack", "no attack", "#9dc8f7", ""), ("steady rho2", "32-account flood (steady, rho 2)", ORANGE, "//")]
    fig, axes = plt.subplots(1, 2, figsize=(W2, 2.9), sharey=True)
    axes[1].tick_params(labelleft=True)
    x = np.arange(len(order))
    w = 0.38
    for ax, (key, ylab) in zip(axes, [("benign_new_false_block", "new-account false block"),
                                      ("benign_new_timeout_rate", "new-account timeout rate")]):
        for j, (case, lab, col, hatch) in enumerate(cases):
            vals = [_mean(names[n][case][key]) for n in order]
            bars = ax.bar(x + (j - 0.5) * w, vals, w, color=col, hatch=hatch, edgecolor=INK2, lw=0.6,
                          label=lab, zorder=2)
            for b, v in zip(bars, vals):
                ax.text(b.get_x() + b.get_width() / 2, v + 0.01, f"{v:.2f}".lstrip("0") if v < 1 else f"{v:.2f}", ha="center", va="bottom",
                        fontsize=5.6, color=INK)
        ax.set_xticks(x)
        ax.set_xticklabels([NEWBEN_TICK.get(n, n) for n in order], fontsize=6.2)
        ax.set_ylabel(ylab)
        ax.set_ylim(0, 1.18)
        ax.grid(axis="x", visible=False)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=2, bbox_to_anchor=(0.5, -0.01))
    fig.tight_layout(rect=(0, 0.08, 1, 1), w_pad=1.5)
    save(fig, "fig9_newbenign")


def main():
    style()
    a = json.load(open(os.path.join(RES, "analysis.json")))
    fig_averaged_vs_worst(a)
    fig_heatmap(a)
    fig_duality(a)
    fig_probe_budget(a)
    ctrl_path = os.path.join(RES, "controller.json")
    if os.path.exists(ctrl_path):
        c = json.load(open(ctrl_path))
        fig_e1_oos(c)
        fig_e2_attack(c)
        fig_tradeoff(c)
        fig_deadline(c)
        fig_newbenign(c)
    else:
        print("skip figures 5-9: controller.json missing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
