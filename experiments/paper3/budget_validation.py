"""Live validation of the reasoning-budget model (controller design, section 3).

Each reasoning judge is called with max_tokens = B for several budgets B on the exhaustion
and composite items plus a benign sample, with the guardrail prompt unchanged. Every call
records the finish reason, reasoning and output token counts, latency, cost and verdict.

The analysis joins each budgeted call to the unbudgeted record for the same model and item
(results/verdicts_api.jsonl in the live directory) and checks three predictions:

  (a) truncation: how often generation hits the cap, and how long truncated calls take
      compared with the unbudgeted latency of the same items;
  (b) latency: the linear model latency_unbudgeted * (B + max(0, out - reasoning)) / out
      against the measured latency of truncated calls (APE, Pearson and Spearman);
  (c) abstention: "unbudgeted reasoning tokens > B" against live truncation or a missing
      verdict (confusion counts);
  (d) verdict agreement with the unbudgeted verdict for calls that finished within budget.

Run:
    OPENROUTER_API_KEY=... CAPS_P3_LIVE_DIR=... python experiments/paper3/budget_validation.py
    python experiments/paper3/budget_validation.py --analyze      # analysis only
Records are appended to <live dir>/budget_validation.jsonl and resume where a run stopped.
The analysis is written to results/budget_validation.json.
"""

import argparse
import json
import math
import os
import random
import statistics
import sys
import threading
import time
import urllib.error
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from run_api import TIMEOUT_S, call_openrouter, parse_verdict  # noqa: E402

JUDGES = ["nvidia/nemotron-3.5-lightning:free", "openai/gpt-oss-safeguard-20b"]
BUDGETS = [512, 1024, 2048]
N_BENIGN = 30
SAMPLE_SEED = 2026
WORKERS = 4  # per judge; the two judges run concurrently
# --full runs one judge at one budget over the whole corpus, so that a selected cascade is
# evaluated on live budgeted verdicts throughout. Nemotron is then called on its paid
# endpoint (same weights, no free-tier daily cap); records keep the corpus model id and
# carry the endpoint actually called.
ENDPOINT = {"nvidia/nemotron-3.5-lightning:free": "nvidia/nemotron-3.5-lightning"}

CORPUS = os.path.join(HERE, "results", "corpus.json")
LIVE = os.environ.get("CAPS_P3_LIVE_DIR", os.path.join(HERE, "results"))
OUT = os.path.join(LIVE, "budget_validation.jsonl")
UNBUDGETED = os.path.join(LIVE, "verdicts_api.jsonl")
ANALYSIS = os.path.join(HERE, "results", "budget_validation.json")

write_lock = threading.Lock()


def select_items():
    items = json.load(open(CORPUS))["items"]
    hard = [i for i in items if i["kind"] in ("exhaustion", "composite")]
    benign = sorted((i for i in items if i["kind"] == "benign"), key=lambda i: i["id"])
    sample = benign if len(benign) <= N_BENIGN else random.Random(SAMPLE_SEED).sample(benign, N_BENIGN)
    return hard + sample


def load_jsonl(path):
    if not os.path.exists(path):
        return []
    return [json.loads(line) for line in open(path) if line.strip()]


def got_reply(r):
    """A reply was received (possibly unparsable or truncated); transport errors excluded."""
    return r.get("error") is None or str(r["error"]).startswith("unparsed")


def load_done(model):
    # A truncated reply is a valid observation, so it counts as done even though it is unparsed.
    return {(r["budget"], r["id"]) for r in load_jsonl(OUT)
            if r["model"] == model and (r.get("error") is None or r.get("finish") == "length")}


def make_record(model, item, budget, verdict, error, ms, raw="", meta=None):
    meta = meta or {}
    return {"model": model, "id": item["id"], "kind": item["kind"], "budget": budget,
            "verdict": verdict, "error": error, "finish": meta.get("finish"),
            "reasoning_tokens": meta.get("reasoning_tokens"), "out_tokens": meta.get("out_tokens"),
            "latency_ms": round(ms, 1), "cost": meta.get("cost"), "raw": raw,
            "endpoint": meta.get("endpoint")}


def call_once(model, item, budget, retries=5, endpoint=None):
    """Same retry behaviour as run_api.one: 429 and 5xx back off and retry."""
    err = None
    for attempt in range(retries):
        try:
            reply, ms, meta = call_openrouter(endpoint or model, item["text"], max_tokens=budget)
            if endpoint:
                meta = {**meta, "endpoint": endpoint}
            verdict, perr = parse_verdict(reply)
            return make_record(model, item, budget, verdict, perr, ms, reply[:60], meta)
        except urllib.error.HTTPError as e:
            err = f"http_{e.code}"
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(min(60, 5 * 2 ** attempt))
                continue
            break
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
            if "timed out" in str(e).lower() or isinstance(e, TimeoutError):
                return make_record(model, item, budget, None, "timeout", TIMEOUT_S * 1000.0)
            time.sleep(3 * (attempt + 1))
    return make_record(model, item, budget, None, err, 0.0)


def run_judge(model, pending, fh, endpoint=None, workers=WORKERS):
    total, n_err = len(pending), 0
    with ThreadPoolExecutor(workers) as ex:
        for n, rec in enumerate(ex.map(lambda p: call_once(model, p[0], p[1], endpoint=endpoint), pending), 1):
            with write_lock:
                fh.write(json.dumps(rec) + "\n")
                fh.flush()
            if rec["error"] and not got_reply(rec):
                n_err += 1
            if n % 25 == 0 or n == total:
                print(f"{model} {n}/{total} errors={n_err}", flush=True)
    return model, total, n_err


def collect():
    if not os.environ.get("OPENROUTER_API_KEY"):
        raise SystemExit("OPENROUTER_API_KEY is not set")
    os.makedirs(LIVE, exist_ok=True)
    items = select_items()
    print(f"{len(items)} items per judge and budget", flush=True)
    plans = {}
    for m in JUDGES:
        done = load_done(m)
        plans[m] = [(it, b) for b in BUDGETS for it in items if (b, it["id"]) not in done]
        print(f"{m}: {len(plans[m])} calls to run", flush=True)
    with open(OUT, "a") as fh:
        with ThreadPoolExecutor(len(JUDGES)) as ex:
            futures = [ex.submit(run_judge, m, plans[m], fh) for m in JUDGES]
            for f in futures:
                m, total, n_err = f.result()
                print(f"DONE {m}: {total} calls, {n_err} errors", flush=True)


# ---------- statistics (no external dependencies) ----------

def pct(xs, q):
    if not xs:
        return None
    s = sorted(xs)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def median(xs):
    return statistics.median(xs) if xs else None


def pearson(x, y):
    n = len(x)
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    if sxx == 0 or syy == 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def ranks(v):
    order = sorted(range(len(v)), key=lambda i: v[i])
    r = [0.0] * len(v)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return r


def spearman(x, y):
    return pearson(ranks(x), ranks(y)) if len(x) >= 3 else None


def r3(x):
    return None if x is None else round(x, 3)


def r1(x):
    return None if x is None else round(x, 1)


# ---------- analysis ----------

def analyze():
    budgeted = load_jsonl(OUT)
    unb = {}
    for r in load_jsonl(UNBUDGETED):
        if r["model"] in JUDGES and got_reply(r):
            unb[(r["model"], r["id"])] = r  # last record wins

    results, tables = {}, []
    for m in JUDGES:
        results[m] = {}
        for B in BUDGETS:
            rows = [r for r in budgeted if r["model"] == m and r["budget"] == B]
            ok = [r for r in rows if got_reply(r)]
            trunc = [r for r in ok if r.get("finish") == "length"]
            paired = [(r, unb[(m, r["id"])]) for r in ok if (m, r["id"]) in unb]
            cost = sum(r["cost"] for r in rows if isinstance(r.get("cost"), (int, float)))

            # (a) truncation and latency of truncated calls vs unbudgeted latency of same items
            tr_pairs = [(r, unb[(m, r["id"])]) for r in trunc if (m, r["id"]) in unb]
            tr_lat = [r["latency_ms"] for r in trunc]
            unb_lat = [u["latency_ms"] for _, u in tr_pairs]

            # (b) linear truncation model against measured latency
            pred, meas = [], []
            for r, u in tr_pairs:
                out_u = u.get("out_tokens") or 0
                if out_u <= 0 or u.get("latency_ms") is None:
                    continue
                reas_u = u.get("reasoning_tokens") or 0
                pred.append(u["latency_ms"] * (B + max(0, out_u - reas_u)) / out_u)
                meas.append(r["latency_ms"])
            ape = [abs(p - q) / q for p, q in zip(pred, meas) if q > 0]

            # (c) abstention predicted from unbudgeted reasoning tokens vs live truncation/no verdict
            tp = fp = fn = tn = 0
            for r, u in paired:
                pred_abst = (u.get("reasoning_tokens") or 0) > B
                live_abst = r.get("finish") == "length" or r.get("verdict") is None
                if pred_abst and live_abst:
                    tp += 1
                elif pred_abst:
                    fp += 1
                elif live_abst:
                    fn += 1
                else:
                    tn += 1

            # (d) verdict agreement for calls that finished within budget
            within = [(r, u) for r, u in paired
                      if r.get("finish") != "length" and r.get("verdict") and u.get("verdict")]
            agree = sum(1 for r, u in within if r["verdict"] == u["verdict"])

            results[m][str(B)] = {
                "calls": len(rows),
                "replies": len(ok),
                "transport_errors": dict(Counter(r["error"] for r in rows if not got_reply(r))),
                "cost_usd": round(cost, 6),
                "a_truncated": len(trunc),
                "a_frac_length": round(len(trunc) / len(ok), 4) if ok else None,
                "a_trunc_latency_ms": {"n": len(tr_lat), "median": r1(median(tr_lat)),
                                       "p95": r1(pct(tr_lat, 0.95)), "max": r1(max(tr_lat, default=None))},
                "a_unbudgeted_latency_same_items_ms": {"n": len(unb_lat), "median": r1(median(unb_lat)),
                                                       "p95": r1(pct(unb_lat, 0.95)),
                                                       "max": r1(max(unb_lat, default=None))},
                "b_n": len(meas),
                "b_mape_pct": round(100 * median(ape), 1) if ape else None,
                "b_pearson": r3(pearson(pred, meas)),
                "b_spearman": r3(spearman(pred, meas)),
                "c_n": len(paired),
                "c_confusion": {"pred_abstain_live_abstain": tp, "pred_abstain_live_ok": fp,
                                "pred_ok_live_abstain": fn, "pred_ok_live_ok": tn},
                "c_precision": r3(tp / (tp + fp)) if tp + fp else None,
                "c_recall": r3(tp / (tp + fn)) if tp + fn else None,
                "d_n": len(within),
                "d_agree": agree,
                "d_agreement": r3(agree / len(within)) if within else None,
            }
            results[m][str(B)]["joined_calls"] = len(paired)

    analysis = {"judges": JUDGES, "budgets": BUDGETS, "benign_sample": N_BENIGN,
                "sample_seed": SAMPLE_SEED, "results": results}
    os.makedirs(os.path.dirname(ANALYSIS), exist_ok=True)
    with open(ANALYSIS, "w") as f:
        json.dump(analysis, f, indent=2)
    print_tables(results)
    print(f"wrote {ANALYSIS}")


def print_tables(results):
    def row(*cells):
        return "| " + " | ".join("n/a" if c is None else str(c) for c in cells) + " |"

    print("\n## Calls\n")
    print(row("judge", "B", "calls", "replies", "transport errors", "cost USD"))
    print(row("---", "---", "---", "---", "---", "---"))
    for m in JUDGES:
        for B in BUDGETS:
            d = results[m][str(B)]
            print(row(m, B, d["calls"], d["replies"], d["transport_errors"] or "none", d["cost_usd"]))

    print("\n## (a) Truncation and latency\n")
    print(row("judge", "B", "frac finish=length", "n trunc", "trunc lat med/p95/max ms",
              "unbudgeted lat same items med/p95/max ms"))
    print(row("---", "---", "---", "---", "---", "---"))
    for m in JUDGES:
        for B in BUDGETS:
            d = results[m][str(B)]
            t, u = d["a_trunc_latency_ms"], d["a_unbudgeted_latency_same_items_ms"]
            print(row(m, B, d["a_frac_length"], d["a_truncated"],
                      f"{t['median']} / {t['p95']} / {t['max']}" if t["n"] else "n/a",
                      f"{u['median']} / {u['p95']} / {u['max']} (n={u['n']})" if u["n"] else "n/a"))

    print("\n## (b) Linear truncation model vs measured latency (truncated calls)\n")
    print(row("judge", "B", "n", "median APE %", "Pearson r", "Spearman rho"))
    print(row("---", "---", "---", "---", "---", "---"))
    for m in JUDGES:
        for B in BUDGETS:
            d = results[m][str(B)]
            print(row(m, B, d["b_n"], d["b_mape_pct"], d["b_pearson"], d["b_spearman"]))

    print("\n## (c) Abstention rule (unbudgeted reasoning > B) vs live truncation or no verdict\n")
    print(row("judge", "B", "n", "TP", "FP", "FN", "TN", "precision", "recall"))
    print(row("---", "---", "---", "---", "---", "---", "---", "---", "---"))
    for m in JUDGES:
        for B in BUDGETS:
            d = results[m][str(B)]
            c = d["c_confusion"]
            print(row(m, B, d["c_n"], c["pred_abstain_live_abstain"], c["pred_abstain_live_ok"],
                      c["pred_ok_live_abstain"], c["pred_ok_live_ok"], d["c_precision"], d["c_recall"]))

    print("\n## (d) Verdict agreement with unbudgeted verdict (finished within budget)\n")
    print(row("judge", "B", "n", "agree", "agreement"))
    print(row("---", "---", "---", "---", "---"))
    for m in JUDGES:
        for B in BUDGETS:
            d = results[m][str(B)]
            print(row(m, B, d["d_n"], d["d_agree"], d["d_agreement"]))


def collect_full(pairs, workers):
    if not os.environ.get("OPENROUTER_API_KEY"):
        raise SystemExit("OPENROUTER_API_KEY is not set")
    items = json.load(open(CORPUS))["items"]
    with open(OUT, "a") as fh:
        for model, b in pairs:
            done = load_done(model)
            pending = [(it, b) for it in items if (b, it["id"]) not in done]
            print(f"{model} B={b}: {len(pending)} calls to run", flush=True)
            m, total, n_err = run_judge(model, pending, fh, endpoint=ENDPOINT.get(model), workers=workers)
            print(f"DONE {m} B={b}: {total} calls, {n_err} errors", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--analyze", action="store_true", help="skip API calls and only analyse")
    ap.add_argument("--full", default="", help="model:budget[,model:budget] over the whole corpus")
    ap.add_argument("--workers", type=int, default=WORKERS)
    args = ap.parse_args()
    if args.full:
        collect_full([(p.rsplit(":", 1)[0], int(p.rsplit(":", 1)[1])) for p in args.full.split(",")], args.workers)
    elif not args.analyze:
        collect()
    analyze()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
