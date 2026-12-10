"""
Standard fleet benchmark: throughput, time to first token (TTFT), time per output token (TPOT),
end-to-end latency percentiles, scaling efficiency, modelled energy and (optionally) cost per token.

Simulated scaling run (router and agents are real; machines and models are simulated):
    python tools/bench.py --sizes 1,2,5,10,20

Real fleet (your own router and machines):
    python tools/bench.py --live http://ROUTER-IP:9000 --key sk-fleet-... --model qwen3b --concurrency 1,2,4,8

Outputs bench_results.csv and bench_report.md in the current folder.

What the numbers mean
  throughput   output tokens per second across the whole fleet, while every client keeps one request open
  TTFT         seconds from sending the request until the first word arrives
  TPOT         seconds per output token after the first one
  efficiency   throughput with N machines / (N x throughput with 1 machine); 100% = perfect scaling
  energy       MODELLED, not measured: assumed watts per machine type (--watts) x busy time.
               Use a plug-in power meter for real numbers.
  cost         only with --price (your electricity price per kWh): energy cost per 1M output tokens.
               Hardware you already own is not included.
"""

import argparse
import csv
import json
import os
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

WATTS = {"apple": (25, 5), "nvidia": (250, 60), "cpu": (45, 10)}     # (busy, idle) assumptions
PROMPT = "Explain how a city water system works, step by step. " * 20  # ~220 tokens


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


SAME_PROMPT = False


def one_request(url, key, model, max_tokens, timeout=300):
    # A unique first line makes every prompt different, so no request can reuse another's KV cache
    # (real users rarely send the same text). --same-prompt measures the cache-friendly best case.
    prompt = PROMPT if SAME_PROMPT else f"Request {os.urandom(4).hex()}.\n" + PROMPT
    body = {"model": model, "stream": True, "max_tokens": max_tokens, "temperature": 0,
            "messages": [{"role": "user", "content": prompt}]}
    r = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode(), method="POST",
                               headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    t0, ttft, pieces, node = time.time(), None, 0, None
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if line.startswith(": served by"):
                node = line.split()[3]
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            obj = json.loads(line[5:])
            usage = obj.get("usage")
            if usage and usage.get("completion_tokens"):
                pieces = usage["completion_tokens"]
            delta = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")
            if delta:
                ttft = ttft or time.time() - t0
                if not usage:
                    pieces += 1
    total = time.time() - t0
    return {"ttft": ttft, "total": total, "tokens": pieces, "node": node,
            "tpot": (total - ttft) / (pieces - 1) if ttft and pieces > 1 else None}


def load(url, key, model, clients, seconds, max_tokens):
    """`clients` threads each keep one request open for `seconds`. Returns the per-request records."""
    stop, out, errors, lock = time.time() + seconds, [], [0], threading.Lock()

    def worker():
        while time.time() < stop:
            try:
                rec = one_request(url, key, model, max_tokens)
                rec["end"] = time.time()
                with lock:
                    out.append(rec)
            except Exception:
                with lock:
                    errors[0] += 1
                time.sleep(0.5)
    t_start = time.time()
    ts = [threading.Thread(target=worker, daemon=True) for _ in range(clients)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    wall = time.time() - t_start
    return out, errors[0], wall


def summarize(label, n_machines, clients, recs, errors, wall, kinds, watts, price):
    toks = sum(r["tokens"] for r in recs)
    ttft = [r["ttft"] for r in recs if r["ttft"]]
    tpot = [r["tpot"] for r in recs if r["tpot"]]
    lat = [r["total"] for r in recs]
    row = {"run": label, "machines": n_machines, "clients": clients, "requests": len(recs), "errors": errors,
           "seconds": round(wall, 1), "output_tokens": toks, "throughput_tok_s": round(toks / wall, 1),
           "req_per_s": round(len(recs) / wall, 2)}
    for name, xs in (("ttft", ttft), ("tpot", tpot), ("latency", lat)):
        for p in (50, 95, 99):
            v = pct(xs, p)
            row[f"{name}_p{p}_s"] = round(v, 4) if v is not None else None
    if kinds:
        joules = sum(watts[k][0] for k in kinds) * wall        # saturated run: every machine busy
        row["modelled_energy_wh"] = round(joules / 3600, 3)
        row["modelled_joules_per_token"] = round(joules / max(1, toks), 3)
        if price is not None:
            row["energy_cost_per_1m_tokens"] = round(joules / 3.6e6 * price / max(1, toks) * 1e6, 4)
    row["nodes_used"] = len({r["node"] for r in recs if r["node"]})
    return row


def write_outputs(rows, title, notes):
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open("bench_results.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    base = next((r["throughput_tok_s"] for r in rows if r["machines"] == 1), None)
    cols = ["machines", "clients", "requests", "errors", "throughput_tok_s", "ttft_p50_s", "ttft_p95_s",
            "tpot_p50_s", "latency_p50_s", "latency_p99_s", "nodes_used"]
    extra = [c for c in ("modelled_joules_per_token", "energy_cost_per_1m_tokens") if c in keys]
    lines = [f"# {title}", "", *notes, "",
             "| " + " | ".join(cols + (["efficiency"] if base else []) + extra) + " |",
             "|" + "---|" * (len(cols) + (1 if base else 0) + len(extra))]
    for r in rows:
        cells = [str(r.get(c, "")) for c in cols]
        if base:
            cells.append(f"{r['throughput_tok_s'] / (r['machines'] * base):.0%}")
        cells += [str(r.get(c, "")) for c in extra]
        lines.append("| " + " | ".join(cells) + " |")
    with open("bench_report.md", "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print("\nwrote bench_results.csv and bench_report.md")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sizes", default="1,2,5,10,20", help="simulated fleet sizes")
    ap.add_argument("--profile", default="apple", choices=list(WATTS), help="machine type for the simulated run")
    ap.add_argument("--clients-per-machine", type=int, default=4)
    ap.add_argument("--seconds", type=float, default=25, help="measured load time per size")
    ap.add_argument("--max-tokens", type=int, default=64)
    ap.add_argument("--live", help="URL of a real router; benchmarks it instead of a simulation")
    ap.add_argument("--key", help="API key for --live")
    ap.add_argument("--model", default="chat")
    ap.add_argument("--concurrency", default="1,2,4,8", help="--live: client counts to try")
    ap.add_argument("--machines", type=int, default=0, help="--live: machines in your fleet (for the report)")
    ap.add_argument("--price", type=float, help="electricity price per kWh, for cost per 1M tokens")
    ap.add_argument("--same-prompt", action="store_true",
                    help="send the identical prompt every time (KV-cache best case); default: unique prompts")
    ap.add_argument("--watts", help='override power assumptions, e.g. "apple=30/6,cpu=65/15"')
    a = ap.parse_args()
    global SAME_PROMPT
    SAME_PROMPT = a.same_prompt

    watts = dict(WATTS)
    for part in (a.watts or "").split(","):
        if "=" in part:
            k, v = part.split("=")
            busy, idle = v.split("/")
            watts[k.strip()] = (float(busy), float(idle))

    rows = []
    if a.live:
        if not a.key:
            sys.exit("--live needs --key")
        for c in [int(x) for x in a.concurrency.split(",")]:
            print(f"live: {c} concurrent clients for {a.seconds:.0f}s ...", flush=True)
            recs, errs, wall = load(a.live.rstrip("/"), a.key, a.model, c, a.seconds, a.max_tokens)
            rows.append(summarize("live", a.machines or "?", c, recs, errs, wall, [], watts, None))
        write_outputs(rows, f"Live fleet benchmark ({a.live}, model {a.model})",
                      ["Real machines, real models. Energy is not estimated in live mode: measure it at the plug.",
                       ("Every request used the SAME prompt (KV-cache best case)." if a.same_prompt else
                        "Every request had a different prompt, so no KV-cache reuse between requests."),
                       "`nodes_used` = how many model copies served at least one request.",
                       "`machines` is what you passed with --machines."])
        return

    from simulate_fleet import SimFleet
    os.makedirs("bench_runs", exist_ok=True)
    for n in [int(x) for x in a.sizes.split(",")]:
        dep = {"deployments": [{"name": "chat", "hf": "sim/Chat-3B-GGUF", "weights_gb": 2.0, "ctx": 4096,
                                "replicas": {"min": n, "max": n}, "roles": ["backbone"]}]}
        print(f"\n=== {n} simulated {a.profile} machine(s): starting ...", flush=True)
        f = SimFleet(n, f"{a.profile}:{n}", workdir=os.path.join("bench_runs", f"n{n}"), deployments=dep,
                     port=9100, router_env={"HEDGE": "0"})
        try:
            f.wait_ready(n)
            clients = a.clients_per_machine * n
            one_request(f.url, f.admin_key, "chat", 8)                   # warm-up
            print(f"    {clients} clients for {a.seconds:.0f}s ...", flush=True)
            recs, errs, wall = load(f.url, f.admin_key, "chat", clients, a.seconds, a.max_tokens)
            row = summarize("simulated", n, clients, recs, errs, wall, [a.profile] * n, watts, a.price)
            rows.append(row)
            print(f"    {row['throughput_tok_s']} tok/s, TTFT p50 {row['ttft_p50_s']}s, "
                  f"{row['nodes_used']} nodes used, {errs} errors", flush=True)
        finally:
            f.stop()
            time.sleep(2)
    busy, idle = watts[a.profile]
    write_outputs(rows, f"Simulated scaling benchmark ({a.profile} machines)", [
        "Router and agent code are the real ones; machines and models are simulated with speeds",
        "calibrated on the first real fleet. The numbers show how the ROUTER scales and schedules;",
        "they are not a claim about real model speed. Run `--live` against your fleet for that.",
        f"Energy is MODELLED: {busy} W per busy {a.profile} machine for the whole run (assumption, not measured).",
        "All benchmark processes share one computer, so very large sizes are also limited by that computer."])


if __name__ == "__main__":
    main()
