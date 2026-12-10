"""
Deployment-based placement and autoscaling.

A deployment says WHAT to serve and HOW MANY copies; the router works out WHERE.
Deployments live in deployments.json (edited by hand, by `python router.py deploy ...`,
or through the admin API) and are reloaded automatically when the file changes.

Memory accounting is hardware-specific:
  * NVIDIA GPU    a copy goes on the GPU if weights + KV cache fit in free VRAM
                  (fast); otherwise it can fall back to system RAM (slow)
  * Apple Silicon one unified pool: the agent's memory budget
  * CPU only      system RAM budget
Memory needed = model weights + KV cache for the context length + runtime overhead.
"""

import json
import os
import time

DEFAULT_DEPLOYMENTS = {
    "deployments": [
        {"name": "qwen3b", "hf": "Qwen/Qwen2.5-3B-Instruct-GGUF:Q4_K_M", "weights_gb": 2.0,
         "kv_mb_per_1k": 36, "ctx": 4096, "replicas": {"min": 2, "max": 3}, "priority": 100,
         "roles": ["backbone", "bonus"], "labels": [], "prefer": ["nvidia", "apple", "cpu"],
         "pool": "mixed", "about": "Qwen 2.5 3B: the useful everyday model"},
        {"name": "qwen", "hf": "Qwen/Qwen2.5-0.5B-Instruct-GGUF:Q4_K_M", "weights_gb": 0.4,
         "kv_mb_per_1k": 12, "ctx": 4096, "replicas": {"min": 1, "max": 2}, "priority": 50,
         "roles": ["backbone", "bonus"], "labels": [], "prefer": ["nvidia", "apple", "cpu"],
         "pool": "mixed", "about": "Qwen 2.5 0.5B: tiny and fast"},
        {"name": "gemma", "hf": "ggml-org/gemma-3-1b-it-GGUF", "weights_gb": 0.8,
         "kv_mb_per_1k": 26, "ctx": 4096, "replicas": {"min": 1, "max": 1}, "priority": 10,
         "roles": ["backbone"], "labels": [], "prefer": ["nvidia", "apple", "cpu"],
         "pool": "mixed", "about": "Gemma 3 1B: small second model"},
    ]
}

RUNTIME_OVERHEAD_GB = 0.3


def memory_need_gb(d: dict) -> float:
    kv_gb = d.get("kv_mb_per_1k", 12 * d["weights_gb"]) * d.get("ctx", 4096) / 1000 / 1024
    return round(d["weights_gb"] + kv_gb + RUNTIME_OVERHEAD_GB, 2)


def validate(data: dict) -> list:
    errs, seen = [], set()
    for i, d in enumerate(data.get("deployments", [])):
        where = f"deployment #{i + 1} ({d.get('name', '?')})"
        for f in ("name", "hf", "weights_gb"):
            if f not in d:
                errs.append(f"{where}: missing '{f}'")
        if d.get("name") in seen:
            errs.append(f"{where}: duplicate name")
        seen.add(d.get("name"))
        r = d.get("replicas", {"min": 1, "max": 1})
        if not (isinstance(r, dict) and 0 <= r.get("min", 1) <= r.get("max", 1)):
            errs.append(f"{where}: replicas must be {{'min': a, 'max': b}} with 0 <= a <= b")
        if d.get("pool", "mixed") not in ("mixed", "prefill", "decode"):
            errs.append(f"{where}: pool must be mixed, prefill or decode")
        for role in d.get("roles", []):
            if role not in ("backbone", "bonus"):
                errs.append(f"{where}: unknown role '{role}'")
    if not data.get("deployments"):
        errs.append("no deployments defined")
    return errs


class Deployments:
    def __init__(self, path, log):
        self.path, self.log, self.mtime, self.items = path, log, None, {}
        if not os.path.exists(path):
            self.save(DEFAULT_DEPLOYMENTS)
        self.reload(force=True)

    def save(self, data):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.path)

    def raw(self):
        with open(self.path) as f:
            return json.load(f)

    def reload(self, force=False):
        try:
            m = os.path.getmtime(self.path)
        except OSError:
            return
        if not force and m == self.mtime:
            return
        try:
            data = self.raw()
        except ValueError as e:
            self.log(f"deployments.json is not valid JSON ({e}); keeping the previous version")
            self.mtime = m
            return
        errs = validate(data)
        if errs:
            self.log("deployments.json rejected: " + "; ".join(errs))
            self.mtime = m
            return
        new = {}
        for d in data["deployments"]:
            d = {"ctx": 4096, "replicas": {"min": 1, "max": 1}, "priority": 0, "roles": ["backbone", "bonus"],
                 "labels": [], "prefer": ["nvidia", "apple", "cpu"], "pool": "mixed", **d}
            d["mem_gb"] = memory_need_gb(d)
            old = self.items.get(d["name"])
            d["desired"] = max(d["replicas"]["min"], min(d["replicas"]["max"],
                                                         old["desired"] if old else d["replicas"]["min"]))
            new[d["name"]] = d
        if self.mtime is not None:
            self.log(f"deployments reloaded: {', '.join(new)}")
        self.items, self.mtime = new, m

    def ordered(self):
        return sorted(self.items.values(), key=lambda d: -d.get("priority", 0))


def machine_pools(m: dict) -> list:
    """Memory pools a machine offers, best first: (pool name, accelerator, GB available)."""
    accel = (m.get("accel") or {}).get("type", "cpu")
    pools = []
    if accel == "nvidia":
        vram = (m["accel"].get("vram_free_gb") or 0) * 0.9
        pools.append(("gpu", "nvidia", vram))
    pools.append(("ram", "apple" if accel == "apple" else "cpu", m.get("budget_gb", 0)))
    return pools


def plan_placement(deps: Deployments, machines: dict, risk_of) -> tuple:
    """Returns ({machine: [assignment, ...]}, [unplaced, ...]).
    An assignment = {'name', 'pool', 'accel', 'ngl', 'mem_gb'}."""
    left = {k: {p: gb for p, _, gb in machine_pools(m)} for k, m in machines.items()}
    plan = {k: [] for k in machines}
    unplaced = []
    for d in deps.ordered():
        for copy in range(d["desired"]):
            options = []
            for k, m in machines.items():
                if any(a["name"] == d["name"] for a in plan[k]):
                    continue                                     # one copy per machine (spread)
                if m["role"] not in d["roles"] or m.get("drained"):
                    continue
                if not set(d.get("labels", [])) <= set(m.get("labels", [])):
                    continue
                for pool, accel, _ in machine_pools(m):
                    if left[k][pool] >= d["mem_gb"]:
                        running_here = (any(r.get("model") == d["name"] for r in m.get("running", []))
                                        or d["name"] in m.get("sticky", ()))        # placed last time: keep it
                        rank = d["prefer"].index(accel) if accel in d["prefer"] else len(d["prefer"])
                        options.append(((not running_here, rank, m["role"] != "backbone",
                                         risk_of(k), -left[k][pool]), k, pool, accel))
                        break
            if not options:
                eligible = [k for k, m in machines.items() if m["role"] in d["roles"]
                            and not any(a["name"] == d["name"] for a in plan[k])]
                unplaced.append({"model": d["name"], "copies_missing": d["desired"] - copy,
                                 "reason": "not enough memory" if eligible else "needs another machine"})
                break
            _, k, pool, accel = min(options)
            left[k][pool] -= d["mem_gb"]
            plan[k].append({"name": d["name"], "pool": pool, "accel": accel,
                            "ngl": 999 if pool == "gpu" or accel == "apple" else 0, "mem_gb": d["mem_gb"]})
    return plan, unplaced


class Autoscaler:
    """Adds a copy when a deployment stays busy, removes one when it stays idle."""

    def __init__(self, log, up_util=0.7, down_util=0.2):
        self.log, self.up_util, self.down_util = log, up_util, down_util
        self.up_window = float(os.environ.get("AUTOSCALE_UP_WINDOW_S", "30"))
        self.down_window = float(os.environ.get("AUTOSCALE_DOWN_WINDOW_S", "180"))
        self.cooldown = float(os.environ.get("AUTOSCALE_COOLDOWN_S", "60"))
        self.samples, self.last_change, self.first = {}, {}, {}

    def sample(self, name, utilization):
        self.first.setdefault(name, time.time())
        s = self.samples.setdefault(name, [])
        s.append((time.time(), utilization))
        cut = time.time() - max(self.up_window, self.down_window) - 5
        while s and s[0][0] < cut:
            s.pop(0)

    def decide(self, d, running_copies, can_place_more):
        """Returns +1, -1 or 0 for deployment d."""
        name, now = d["name"], time.time()
        if now - self.last_change.get(name, 0) < self.cooldown:
            return 0
        s = self.samples.get(name, [])
        up = [u for t, u in s if t >= now - self.up_window]
        down = [u for t, u in s if t >= now - self.down_window]
        watched = now - self.first.get(name, now)       # a decision needs a full window of watching
        full_up, full_down = watched >= self.up_window, watched >= self.down_window
        if (full_up and up and sum(up) / len(up) > self.up_util and d["desired"] < d["replicas"]["max"]
                and running_copies >= d["desired"] and can_place_more):
            self.last_change[name] = now
            return +1
        if full_down and down and max(down) < self.down_util and d["desired"] > d["replicas"]["min"]:
            self.last_change[name] = now
            return -1
        return 0
