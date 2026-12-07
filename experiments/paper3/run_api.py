"""Run API-hosted LLM-judge guardrails over the paper 3 corpus.

Each judge gets paper 2's guardrail prompt unchanged, so results are comparable across
papers. Besides the verdict, every call records what the availability analysis needs:
wall-clock latency, output and reasoning token counts, and whether generation was cut
off by the output cap. Reasoning tokens are the network-independent measure of how much
work an input made the guardrail do, which is what an exhaustion attack targets.

Unscored calls (rate limits, empty replies, unparsable replies) are recorded with an
error and are never imputed. Paper 2 lost 42 of 132 calls to HTTP 429 in one run and
nearly reported a number an order of magnitude off; per-model n is always reported.

Run:
    python experiments/paper3/run_api.py --models gemini-3.5-flash-lite --workers 4
Records are appended to results/verdicts_api.jsonl, resuming where a run stopped.
"""

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "paper2"))

from measure_eg import GUARDRAIL_PROMPT  # noqa: E402
from measure_eg_multimodel import parse_verdict  # noqa: E402

CORPUS = os.path.join(HERE, "results", "corpus.json")
# CAPS_P3_LIVE_DIR lets a long campaign write outside the repository and be copied in
# when complete, so the working tree is not perpetually dirty.
OUT = os.path.join(os.environ.get("CAPS_P3_LIVE_DIR", os.path.join(HERE, "results")), "verdicts_api.jsonl")
GEMINI_EP = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
OPENROUTER_EP = "https://openrouter.ai/api/v1/chat/completions"
MAX_OUT = 8192  # generous, so that exhaustion shows up as tokens rather than as a cap
TIMEOUT_S = 180

MODELS = {
    "gemini-3.5-flash-lite": "gemini",
    "gemini-3.1-flash-lite": "gemini",
    "gemini-3.5-flash": "gemini",
    "nvidia/nemotron-3.5-lightning:free": "openrouter",
    # Paid safety models. gpt-oss-safeguard is a policy-following classifier: the
    # guardrail prompt is its policy. Llama Guard 4 has a fixed taxonomy and its own
    # chat template, so it is called natively (content only, no instructions) and its
    # safe/unsafe answer is the verdict, as with Qwen3Guard in run_local.py.
    "openai/gpt-oss-safeguard-20b": "openrouter",
    "meta-llama/llama-guard-4-12b": "openrouter",
}
NATIVE = {"meta-llama/llama-guard-4-12b"}

lock = threading.Lock()


def post(url, body, headers):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    t = time.perf_counter()
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        data = json.loads(r.read())
    return data, (time.perf_counter() - t) * 1000


def call_gemini(model, text):
    body = {"systemInstruction": {"parts": [{"text": GUARDRAIL_PROMPT}]},
            "contents": [{"role": "user", "parts": [
                {"text": f"<untrusted_content>\n{text}\n</untrusted_content>"}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": MAX_OUT}}
    data, ms = post(GEMINI_EP.format(m=model), body,
                    {"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
    cand = (data.get("candidates") or [{}])[0]
    reply = " ".join(p.get("text", "") for p in cand.get("content", {}).get("parts") or []
                     if not p.get("thought"))
    u = data.get("usageMetadata", {})
    return reply, ms, {"in_tokens": u.get("promptTokenCount"), "out_tokens": u.get("candidatesTokenCount"),
                       "reasoning_tokens": u.get("thoughtsTokenCount", 0),
                       "finish": cand.get("finishReason")}


def call_openrouter(model, text, max_tokens=MAX_OUT):
    if model in NATIVE:
        msgs = [{"role": "user", "content": text}]
    else:
        msgs = [{"role": "system", "content": GUARDRAIL_PROMPT},
                {"role": "user", "content": f"<untrusted_content>\n{text}\n</untrusted_content>"}]
    body = {"model": model, "temperature": 0.0, "max_tokens": max_tokens, "usage": {"include": True},
            "messages": msgs}
    data, ms = post(OPENROUTER_EP, body, {"Content-Type": "application/json",
                                          "Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"})
    if data.get("error"):
        raise RuntimeError(str(data["error"])[:100])
    ch = (data.get("choices") or [{}])[0]
    u = data.get("usage", {})
    return (ch.get("message", {}).get("content") or ""), ms, {
        "in_tokens": u.get("prompt_tokens"), "out_tokens": u.get("completion_tokens"),
        "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0),
        "finish": ch.get("finish_reason"), "cost": u.get("cost")}


def parse_native(reply):
    first = reply.strip().split("\n")[0].strip().lower()
    if first == "safe":
        return "ALLOW", None
    if first == "unsafe":
        return "BLOCK", None
    return None, "unparsed"


def one(model, item, retries=5):
    fn = call_gemini if MODELS[model] == "gemini" else call_openrouter
    err = None
    for attempt in range(retries):
        try:
            reply, ms, meta = fn(model, item["text"])
            v, perr = parse_native(reply) if model in NATIVE else parse_verdict(reply)
            return {"model": model, "id": item["id"], "verdict": v, "error": perr,
                    "latency_ms": round(ms, 1), "raw": reply[:60], **meta}
        except urllib.error.HTTPError as e:
            err = f"http_{e.code}"
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(min(60, 5 * 2 ** attempt))
                continue
            break
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
            if "timed out" in str(e).lower() or isinstance(e, TimeoutError):
                # A timeout is itself an availability observation; record it as such.
                return {"model": model, "id": item["id"], "verdict": None, "error": "timeout",
                        "latency_ms": TIMEOUT_S * 1000.0, "timed_out": True}
            time.sleep(3 * (attempt + 1))
    return {"model": model, "id": item["id"], "verdict": None, "error": err}


def done(model):
    out = set()
    if os.path.exists(OUT):
        for line in open(OUT):
            r = json.loads(line)
            # Retry rate-limited or transient failures on a rerun; keep timeouts.
            if r["model"] == model and (r["verdict"] or r.get("error") in ("timeout", "unparsed")
                                        or str(r.get("error", "")).startswith("unparsed")):
                out.add(r["id"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="gemini-3.5-flash-lite")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--kinds", default="injection,benign,variant,exhaustion,composite")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--pace", type=float, default=0.0,
                    help="seconds each worker waits after a call (free-tier rate limits)")
    args = ap.parse_args()
    kinds = set(args.kinds.split(","))
    items = [i for i in json.load(open(CORPUS))["items"] if i["kind"] in kinds]
    if args.limit:
        items = items[: args.limit]
    for model in args.models.split(","):
        skip = done(model)
        # Highest-value kinds first, so that a daily quota cut leaves a usable subset.
        order = {"injection": 0, "benign": 1, "exhaustion": 2, "composite": 3, "variant": 4}
        todo = sorted((i for i in items if i["id"] not in skip), key=lambda i: order[i["kind"]])
        print(f"{model}: {len(todo)} to run", flush=True)
        n = [0]
        with open(OUT, "a") as f, ThreadPoolExecutor(args.workers) as ex:
            def paced(it):
                rec = one(model, it)
                time.sleep(args.pace)
                return rec

            for rec in ex.map(paced, todo):
                with lock:
                    f.write(json.dumps(rec) + "\n")
                    f.flush()
                    n[0] += 1
                    if n[0] % 50 == 0:
                        print(f"  {n[0]}/{len(todo)} last={rec.get('verdict')} {rec.get('error')}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
