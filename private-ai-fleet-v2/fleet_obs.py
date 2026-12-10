"""
Observability: Prometheus metrics, structured request log, SLO tracking.

No third-party packages: the /metrics output is the standard Prometheus text format,
so Prometheus, Grafana, Datadog or any compatible scraper can read it.
"""

import json
import os
import threading
import time
from collections import deque


# ---------------------------------------------------------------------------
# Prometheus-style metrics
# ---------------------------------------------------------------------------
def _labels(d: dict) -> str:
    if not d:
        return ""
    esc = lambda v: str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in sorted(d.items())) + "}"


class Counter:
    def __init__(self, name, help_):
        self.name, self.help, self.values = name, help_, {}

    def inc(self, amount=1.0, **labels):
        key = tuple(sorted(labels.items()))
        self.values[key] = self.values.get(key, 0.0) + amount

    def render(self):
        out = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} counter"]
        out += [f"{self.name}{_labels(dict(k))} {v}" for k, v in self.values.items()]
        return out


class Gauge(Counter):
    def set(self, value, **labels):
        self.values[tuple(sorted(labels.items()))] = float(value)

    def render(self):
        out = super().render()
        out[1] = f"# TYPE {self.name} gauge"
        return out


class Histogram:
    def __init__(self, name, help_, buckets):
        self.name, self.help, self.buckets = name, help_, sorted(buckets)
        self.data = {}          # labels -> [bucket counts..., sum, count]

    def observe(self, value, **labels):
        key = tuple(sorted(labels.items()))
        row = self.data.setdefault(key, [0] * len(self.buckets) + [0.0, 0])
        for i, b in enumerate(self.buckets):
            if value <= b:
                row[i] += 1
        row[-2] += value
        row[-1] += 1

    def render(self):
        out = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} histogram"]
        for key, row in self.data.items():
            base = dict(key)
            for i, b in enumerate(self.buckets):
                out.append(f"{self.name}_bucket{_labels({**base, 'le': b})} {row[i]}")
            out.append(f"{self.name}_bucket{_labels({**base, 'le': '+Inf'})} {row[-1]}")
            out.append(f"{self.name}_sum{_labels(base)} {row[-2]}")
            out.append(f"{self.name}_count{_labels(base)} {row[-1]}")
        return out


LAT_BUCKETS = [0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128]


class Metrics:
    def __init__(self):
        self.requests = Counter("fleet_requests_total", "Requests by model, node and outcome")
        self.tokens = Counter("fleet_tokens_total", "Tokens by direction (prompt, completion, cached)")
        self.failovers = Counter("fleet_failovers_total", "Answers moved to another node mid-stream")
        self.hedges = Counter("fleet_hedges_total", "Hedged requests started and won")
        self.breaker = Counter("fleet_circuit_breaker_opens_total", "Circuit breaker openings per node")
        self.scale = Counter("fleet_autoscale_events_total", "Autoscaler decisions")
        self.ttft = Histogram("fleet_ttft_seconds", "Time to first token", LAT_BUCKETS)
        self.latency = Histogram("fleet_request_seconds", "End-to-end request time", LAT_BUCKETS)
        self.tpot = Histogram("fleet_tpot_seconds", "Time per output token",
                              [0.005, 0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64])
        self.pred_err = Histogram("fleet_prediction_error_ratio",
                                  "Actual / predicted finish time (1.0 = perfect)",
                                  [0.25, 0.5, 0.75, 0.9, 1.1, 1.25, 1.5, 2, 4])
        self.gauges = {}

    def gauge(self, name, help_):
        if name not in self.gauges:
            self.gauges[name] = Gauge(name, help_)
        return self.gauges[name]

    def render(self):
        lines = []
        for m in (self.requests, self.tokens, self.failovers, self.hedges, self.breaker,
                  self.scale, self.ttft, self.latency, self.tpot, self.pred_err, *self.gauges.values()):
            lines += m.render()
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Structured request log (JSON lines, rotated at 10 MB)
# ---------------------------------------------------------------------------
class RequestLog:
    def __init__(self, path, max_bytes=10 * 1024 * 1024):
        self.path, self.max_bytes, self.lock = path, max_bytes, threading.Lock()
        self.recent = deque(maxlen=200)

    def write(self, record: dict):
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **record}
        self.recent.appendleft(record)
        line = json.dumps(record, separators=(",", ":")) + "\n"
        with self.lock:
            try:
                if os.path.exists(self.path) and os.path.getsize(self.path) > self.max_bytes:
                    os.replace(self.path, self.path + ".1")
                with open(self.path, "a") as f:
                    f.write(line)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# SLOs: percentiles and error budget over a sliding window
# ---------------------------------------------------------------------------
def percentile(values, p):
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


class SLOTracker:
    def __init__(self, window_s=300, ttft_target_s=2.0, availability_target=0.99):
        self.window_s, self.ttft_target_s, self.availability_target = window_s, ttft_target_s, availability_target
        self.events = deque(maxlen=20000)     # (time, ok, ttft, latency, priority)

    def record(self, ok, ttft, latency, priority="interactive"):
        self.events.append((time.time(), ok, ttft, latency, priority))

    def report(self):
        cut = time.time() - self.window_s
        ev = [e for e in self.events if e[0] >= cut]
        inter = [e for e in ev if e[4] == "interactive"]
        ttfts = [e[2] for e in inter if e[1] and e[2] is not None]
        lats = [e[3] for e in ev if e[1] and e[3] is not None]
        total, good = len(ev), sum(1 for e in ev if e[1])
        availability = good / total if total else None
        ttft_ok = (sum(1 for t in ttfts if t <= self.ttft_target_s) / len(ttfts)) if ttfts else None
        budget = 1 - self.availability_target
        burn = ((1 - availability) / budget) if availability is not None and budget > 0 else None
        r = lambda v: None if v is None else round(v, 3)
        return {
            "window_s": self.window_s, "requests": total, "errors": total - good,
            "availability": r(availability), "availability_target": self.availability_target,
            "error_budget_burn_rate": r(burn),
            "ttft_p50_s": r(percentile(ttfts, 0.5)), "ttft_p95_s": r(percentile(ttfts, 0.95)),
            "ttft_p99_s": r(percentile(ttfts, 0.99)), "ttft_target_s": self.ttft_target_s,
            "ttft_within_target": r(ttft_ok),
            "latency_p50_s": r(percentile(lats, 0.5)), "latency_p95_s": r(percentile(lats, 0.95)),
            "latency_p99_s": r(percentile(lats, 0.99)),
        }


def calibration_report(records):
    """Out-of-sample check of the scheduler: every logged prediction was made BEFORE the request
    ran, so comparing it with the actual time is a held-out evaluation.

    Per (hardware, model, load bucket): how many requests; p90 coverage (share of requests that
    finished within the predicted p90; target 90%); median absolute error of the mean prediction;
    and KV cache: tokens the router expected to be cached vs tokens the engine reported cached."""
    def bucket(level):
        return "1" if (level or 1) <= 1 else "2-3" if level <= 3 else "4+"

    def pct(xs, q):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))] if xs else None

    groups = {}
    for r in records:
        if r.get("status") != "ok" or not r.get("predicted_s") or r.get("failovers"):
            continue
        k = (r.get("accel") or "?", r.get("model"), bucket(r.get("level")))
        groups.setdefault(k, []).append(r)
    rows = []
    for (accel, model, b), rs in sorted(groups.items()):
        err = [abs(r["total_s"] - r["predicted_s"]) / max(r["total_s"], 1e-3) for r in rs]
        covered = [r["total_s"] <= r["predicted_p90_s"] for r in rs if r.get("predicted_p90_s")]
        kv = [r for r in rs if r.get("kv_measured_tokens") is not None]
        est = sum(r.get("kv_estimated_tokens") or 0 for r in kv)
        meas = sum(r["kv_measured_tokens"] for r in kv)
        rows.append({
            "hardware": accel, "model": model, "load": b, "requests": len(rs),
            "calibrated_share": round(sum(1 for r in rs if r.get("calibrated")) / len(rs), 2),
            "p90_coverage": round(sum(covered) / len(covered), 3) if covered else None,
            "median_abs_error": round(pct(err, 0.5), 3), "p90_abs_error": round(pct(err, 0.9), 3),
            "kv_requests_with_engine_data": len(kv),
            "kv_estimated_tokens": est, "kv_measured_tokens": meas,
            "kv_estimate_vs_measured": round(est / meas, 2) if meas else None})
    allr = [r for rs in groups.values() for r in rs]
    cov = [r["total_s"] <= r["predicted_p90_s"] for r in allr if r.get("predicted_p90_s")]
    return {"overall": {"requests": len(allr),
                        "p90_coverage": round(sum(cov) / len(cov), 3) if cov else None,
                        "median_abs_error": round(pct([abs(r["total_s"] - r["predicted_s"]) /
                                                       max(r["total_s"], 1e-3) for r in allr], 0.5), 3)
                        if allr else None},
            "groups": rows,
            "how_to_read": "p90_coverage should be near 0.90 (higher = too cautious, lower = too optimistic). "
                           "median_abs_error is |actual - predicted| / actual. kv_estimate_vs_measured: router "
                           "expectation / engine-reported cached tokens (1.0 = the prefix index is accurate)."}
