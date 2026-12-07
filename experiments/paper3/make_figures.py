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
    })


def save(fig, name):
    os.makedirs(FIG, exist_ok=True)
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(FIG, f"{name}.{ext}"), dpi=300)
    plt.close(fig)
    print("wrote", name)


def fig_averaged_vs_worst(a):
    rows = [r for r in a["single"] if r["adaptive_worst"] is not None and r["n_seeds"] > 0]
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
              if a["heatmap"][r["model"]]["adaptive"] and any(v is not None for v in a["heatmap"][r["model"]]["adaptive"].values())]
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


def main():
    style()
    a = json.load(open(os.path.join(RES, "analysis.json")))
    fig_averaged_vs_worst(a)
    fig_heatmap(a)
    fig_duality(a)
    fig_probe_budget(a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
