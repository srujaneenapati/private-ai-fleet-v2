"""
Failover recovery benchmark: does an answer survive a machine dying mid-stream,
without repeated or missing text?

For each trial:
  1. baseline: the request runs to the end on node A (no failure)
  2. crash:    the same request starts on node A, which is crashed after a random
               number of tokens; the router resumes the answer on node B
Both use temperature 0 and a fixed seed, so an ideal recovery gives the same text.

Measured per trial:
  completed        the answer finished normally
  seam_repeat      characters repeated right at the switch (should be 0)
  missing / extra  characters missing from / added to the answer vs the baseline
  similarity       0-1 similarity with the baseline (difflib)
  identical        exactly the same text as the baseline

The router does NOT move the model's internal state (KV cache) between machines:
node B re-reads the conversation plus the text already sent, then continues. On the
same model with greedy decoding that usually gives identical text; different hardware
can still pick a different word after the seam, which "similarity" shows.

Simulated fleet (no hardware needed):   python tests/test_recovery.py
Real fleet:  python tests/test_recovery.py --live http://127.0.0.1:9000 --key sk-fleet-ADMIN --model qwen3b
"""

import argparse
import difflib
import json
import os
import random
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

PROMPT = "Write a numbered list of 20 short facts about rivers, one line each."


def call(url, key, path, method="GET", body=None, headers=None, timeout=300):
    req = urllib.request.Request(url + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                                          **(headers or {})})
    return urllib.request.urlopen(req, timeout=timeout)


def stream(url, key, model, tokens, prefer):
    body = {"model": model, "stream": True, "max_tokens": tokens, "temperature": 0, "seed": 7,
            "messages": [{"role": "user", "content": PROMPT}]}
    text, seam, notes, finished, err = "", None, [], False, None
    last_before, first_after, chunks_before = None, None, 0
    with call(url, key, "/v1/chat/completions", "POST", body, {"x-prefer-node": prefer}) as r:
        for raw in r:
            line = raw.decode().rstrip("\n")
            if line.startswith(":"):
                notes.append(line[1:].strip())
                if "switched" in line and seam is None:
                    seam = len(text)
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                finished = True
                break
            obj = json.loads(data)
            if "error" in obj:
                err = obj["error"]["message"]
                continue
            piece = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")
            if piece:
                if seam is None:
                    last_before, chunks_before = time.time(), chunks_before + 1
                elif first_after is None:
                    first_after = time.time()
                text += piece
    return {"text": text, "seam": seam, "notes": notes, "finished": finished and not err, "error": err,
            "recovery_s": round(first_after - last_before, 3) if (first_after and last_before) else None,
            "chunks_before": chunks_before}


def real_tokens(url, key, model, text):
    """Token count from the model server's own tokenizer, via the router."""
    try:
        r = call(url, key, "/admin/tokenize", "POST", {"model": model, "text": text}, timeout=30)
        return json.loads(r.read())["tokens"]
    except Exception:
        return None


def missing_at_join(base, crash, seam):
    """Characters of the crash-free answer skipped at the join: where does the text right after the
    join reappear in the crash-free answer? 0 = continued exactly where it stopped (or rewrote)."""
    if seam is None:
        return 0
    probe = crash[seam:seam + 24]
    if len(probe) < 8:
        return 0
    pos = base.find(probe, max(0, seam - 8), seam + 200)    # only just past the join: a list answer
    return max(0, pos - seam) if pos >= 0 else 0            # repeats phrases further on


def same_after_join(base, crash, seam):
    """How many characters after the join are identical to the crash-free answer."""
    if seam is None:
        return 0
    k = 0
    while seam + k < min(len(base), len(crash)) and base[seam + k] == crash[seam + k]:
        k += 1
    return k


def seam_repeat(text, seam):
    if seam is None:
        return 0
    before, after = text[:seam], text[seam:]
    for k in range(min(80, len(before), len(after)), 2, -1):
        if before.endswith(after[:k]):
            return k
    return 0


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def compare(base, other):
    sm = difflib.SequenceMatcher(None, base, other, autojunk=False)
    missing = sum(i2 - i1 for op, i1, i2, j1, j2 in sm.get_opcodes() if op in ("delete", "replace"))
    extra = sum(j2 - j1 for op, i1, i2, j1, j2 in sm.get_opcodes() if op in ("insert", "replace"))
    return round(sm.ratio(), 4), missing, extra


def run(url, key, model, trials, tokens, seed):
    rnd = random.Random(seed)
    nodes = [n["name"] for n in json.loads(call(url, key, "/fleet").read()) if n["model"] == model
             and n["status"] in ("ready", "serving")]
    if len(nodes) < 2:
        sys.exit(f"Need at least 2 ready copies of '{model}'; found {nodes}")
    rows = []
    for t in range(trials):
        a = nodes[t % len(nodes)]
        crash_at = rnd.randint(8, max(9, tokens - 15))
        base = stream(url, key, model, tokens, a)
        call(url, key, f"/admin/inject-failure/{a}?after={crash_at}", "POST").read()
        crash = stream(url, key, model, tokens, a)
        time.sleep(3.5)                                   # let the crashed node's health check recover
        sim, missing, extra = compare(base["text"], crash["text"])
        seam = crash["seam"]
        before = crash["text"][:seam] if seam is not None else crash["text"]
        row = {"trial": t + 1, "start_node": a, "crash_requested_after_chunks": crash_at,
               "crash_after_chunks": crash["chunks_before"],
               "crash_after_tokens": real_tokens(url, key, model, before),
               "switched": seam is not None, "completed": crash["finished"],
               "recovery_s": crash["recovery_s"],
               "prefix_intact": base["text"][:len(before)] == before,
               "duplicate_at_join_chars": seam_repeat(crash["text"], seam),
               "missing_at_join_chars": missing_at_join(base["text"], crash["text"], seam),
               "same_as_baseline_after_join_chars": same_after_join(base["text"], crash["text"], seam),
               "differs_from_baseline_chars": {"removed": missing, "added": extra}, "similarity": sim,
               "identical": base["text"] == crash["text"], "baseline_chars": len(base["text"])}
        rows.append(row)
        print(f"trial {t + 1:>2}  crash after {row['crash_after_tokens']} tokens ({row['crash_after_chunks']} chunks)"
              f"  switched={row['switched']}  completed={row['completed']}  recovery={row['recovery_s']}s"
              f"  duplicate={row['duplicate_at_join_chars']}  skipped={row['missing_at_join_chars']}"
              f"  identical-after-join={row['same_as_baseline_after_join_chars']} chars  similarity={sim:.3f}"
              f"{'  identical' if row['identical'] else ''}", flush=True)
    n = len(rows)
    summary = {
        "trials": n, "model": model, "max_tokens": tokens,
        "switched_rate": sum(r["switched"] for r in rows) / n,
        "completed_rate": sum(r["completed"] for r in rows) / n,
        "prefix_intact_rate": sum(r["prefix_intact"] for r in rows) / n,
        "trials_with_duplicate_at_join": sum(r["duplicate_at_join_chars"] > 0 for r in rows),
        "trials_with_text_skipped_at_join": sum(r["missing_at_join_chars"] > 0 for r in rows),
        "recovery_s_p50": pct([r["recovery_s"] for r in rows if r["recovery_s"] is not None], 50),
        "recovery_s_max": max([r["recovery_s"] for r in rows if r["recovery_s"] is not None], default=None),
        "identical_rate": sum(r["identical"] for r in rows) / n,
        "mean_similarity": round(sum(r["similarity"] for r in rows) / n, 4),
        "note": ("Text after the join is generated by the other machine from the text already sent "
                 "(no KV-cache transfer), so it may be worded differently from the crash-free answer. "
                 "duplicate/skipped measure the join itself; similarity measures rewording."),
    }
    return summary, rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", help="router address of a real fleet, e.g. http://127.0.0.1:9000")
    ap.add_argument("--key", help="admin key (needed with --live)")
    ap.add_argument("--model", default="qwen3b")
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("--tokens", type=int, default=120)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", default="recovery_report.json")
    ap.add_argument("--sim-fault", choices=["none", "skip"], default="none",
                    help="simulator only: 'skip' makes the second machine drop 2 words at the join, to prove "
                         "the benchmark detects lost text")
    a = ap.parse_args()
    fleet = None
    if a.live:
        url, key = a.live.rstrip("/"), a.key or os.environ.get("FLEET_KEY")
    else:
        from simulate_fleet import SimFleet
        deps = {"deployments": [{"name": a.model, "hf": "sim/Model-3B-GGUF", "weights_gb": 2.0, "ctx": 4096,
                                 "replicas": {"min": 2, "max": 2}, "roles": ["backbone"]}]}
        print("starting a simulated 2-machine fleet...")
        if a.sim_fault == "skip":
            os.environ["FLEET_SIM_SEAM_SKIP"] = "2"
        fleet = SimFleet(2, "apple:1,cpu:1", workdir="sim_recovery", deployments=deps,
                         router_env={"HEDGE": "0"})
        fleet.wait_ready(2)
        url, key = fleet.url, fleet.admin_key
    try:
        summary, rows = run(url, key, a.model, a.trials, a.tokens, a.seed)
    finally:
        if fleet:
            fleet.stop()
    print("\n---- summary ----")
    for k, v in summary.items():
        print(f"{k:<34}{v}")
    with open(a.out, "w") as f:
        json.dump({"summary": summary, "trials": rows}, f, indent=2)
    print(f"\nfull report: {a.out}")


if __name__ == "__main__":
    main()
