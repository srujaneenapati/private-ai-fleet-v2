"""
Private AI Fleet - router (v2).

One OpenAI-compatible address for every machine in the fleet.

  Scheduling      predicts each request's finish time per node (mean and p90) from
                  learned prefill speed, decode speed per machine-wide concurrency,
                  queue depth, heat, memory pressure and owner-return risk;
                  priorities (interactive / batch); prefill- vs decode-heavy routing
  KV-cache aware  follow-up turns go back to the node already holding the
                  conversation in its prompt cache; hit rate measured from llama.cpp
  Deployments     deployments.json: what to serve, min/max copies, role/label rules;
                  placement accounts for GPU VRAM, unified memory, RAM and KV cache
  Autoscaling     copies added under load, removed when idle
  Fault tolerance hedged first tokens, circuit breakers, stall detection, failover
                  that resumes from the text already sent (no repeats at the seam),
                  draining, state saved across restarts, optional standby router
  Security        API keys with roles (user, viewer, operator, admin), key and token
                  rotation, machine approval, private keys for every model, optional HTTPS
  Observability   /metrics (Prometheus), request IDs, JSON request log, SLOs

Run:   python router.py            (or double-click Start Router.command on a Mac)
Help:  python router.py --help
"""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import traceback
from collections import deque
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse

from fleet_ha import Elector, Voter, RENEW_EVERY_S
from fleet_wal import WATCH_S
from fleet_deploy import Autoscaler, Deployments, plan_placement
from fleet_obs import Metrics, RequestLog, SLOTracker, calibration_report
from fleet_pages import CHAT_PAGE, DASHBOARD
from fleet_sched import NodeModel, OwnerModel, PrefixIndex, message_chain_hashes

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(os.environ.get("FLEET_DIR", HERE))          # all state files live next to the router

# ---------------------------------------------------------------------------
# 1. Settings
# ---------------------------------------------------------------------------
PORT = int(os.environ.get("ROUTER_PORT", "9000"))
DISCOVERY_PORT = int(os.environ.get("DISCOVERY_PORT", "9099"))
KEYS_FILE = os.environ.get("KEYS_FILE", "keys.json")
USAGE_FILE = os.environ.get("USAGE_FILE", "usage.json")
STATE_FILE = os.environ.get("STATE_FILE", "router_state.json")
DEPLOY_FILE = os.environ.get("DEPLOY_FILE", "deployments.json")
REQUEST_LOG = os.environ.get("REQUEST_LOG", "requests.jsonl")
DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", "qwen3b")
SLOTS_PER_NODE = 4
BATCH_RESERVE = int(os.environ.get("BATCH_RESERVE", "1"))   # slots per node kept free from batch work
HEALTH_EVERY_S = 2
AGENT_STALE_S = 5.0
REBENCH_IDLE_S, REBENCH_EVERY_S = 60, 120
DEFAULT_OUT_TOKENS = 256
STALL_S = float(os.environ.get("STALL_S", "20"))          # no new token for this long = node failed
HEDGE = os.environ.get("HEDGE", "1") != "0"
HEDGE_MIN_S, HEDGE_MAX_S = 0.4, 8.0
BREAKER_FAILS, BREAKER_WINDOW_S, BREAKER_OPEN_S = 3, 60, 30
KEY_GRACE_S = float(os.environ.get("KEY_GRACE_S", str(24 * 3600)))
TLS_CERT = os.environ.get("TLS_CERT") or ("tls/cert.pem" if os.path.exists("tls/cert.pem") else "")
TLS_KEY = os.environ.get("TLS_KEY") or ("tls/key.pem" if os.path.exists("tls/key.pem") else "")
SCHEME = "https" if TLS_CERT and TLS_KEY else "http"
METRICS_TOKEN = os.environ.get("METRICS_TOKEN", "")
HA_PEER = os.environ.get("HA_PEER", "").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
HA_PRIMARY = os.environ.get("HA_PRIMARY", "0") == "1"      # the router that should normally be active
HA_WITNESS = os.environ.get("HA_WITNESS", "").rstrip("/")  # third voter: python router.py witness
HA_TEST_HOOKS = os.environ.get("HA_TEST_HOOKS") == "1"     # lets tests simulate a network cut
ROLE_RANK = {"user": 0, "viewer": 1, "operator": 2, "admin": 3}

NODES = []                    # one entry per model running on one machine
MACHINES = {}                 # machine name -> its agent's last report
OWNERS = {}                   # machine name -> OwnerModel
PLACEMENT = {"plan": {}, "unplaced": []}
PENDING = {}                  # join requests waiting for approval
EVENTS = deque(maxlen=80)
INJECT_FAIL = {}               # node name -> crash after this many tokens (tests)
ROUTER_VERSION = os.environ.get("FLEET_VERSION_OVERRIDE") or "2.4.0"   # override only for upgrade tests
HA = {"peer_seen": 0.0}
ELECTOR = None                                               # set at startup when HA_PEER is set
OWN_VOTER = Voter("ha_voter_state.json")                     # this router's own vote (epoch kept on disk)


def is_active() -> bool:
    """Single router: always. HA pair: only while this router holds a majority lease."""
    return ELECTOR is None or ELECTOR.active()


def ha_epoch() -> int:
    return ELECTOR.epoch if ELECTOR else 0
_background = set()

METRICS = Metrics()
REQLOG = RequestLog(REQUEST_LOG)
SLO = SLOTracker(ttft_target_s=float(os.environ.get("SLO_TTFT_S", "2.0")),
                 availability_target=float(os.environ.get("SLO_AVAILABILITY", "0.99")))
PREFIX = PrefixIndex()
client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=2.0))


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    EVENTS.appendleft(line)
    print(line, flush=True)


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _background.add(t)
    t.add_done_callback(_background.discard)


from fleet_wal import StateLog, _fsync_write   # noqa: E402

WAL = StateLog([KEYS_FILE, USAGE_FILE, DEPLOY_FILE, STATE_FILE])


def write_json(path: str, data) -> None:
    if WAL.enabled and path in WAL.files and ELECTOR is not None and not ELECTOR.active():
        return                                     # a standby never writes replicated state itself
    if WAL.enabled and path in WAL.files:          # durable state: log first (fsync), then the file
        text = json.dumps(data, indent=2)
        WAL.record(path, text, ha_epoch())
        _fsync_write(path, text)
        return
    tmp = path + ".tmp"
    # Owner-only (0600) from the start: these files hold key hashes, usage and learned state.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def read_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


DEPLOY = Deployments(DEPLOY_FILE, log)
AUTOSCALER = Autoscaler(log)
SAVED = read_json(STATE_FILE, {})             # learned models from the last run
for name, n in (SAVED.get("desired") or {}).items():
    if name in DEPLOY.items:
        d = DEPLOY.items[name]
        d["desired"] = max(d["replicas"]["min"], min(d["replicas"]["max"], n))
for mname, sessions in (SAVED.get("owners") or {}).items():
    OWNERS.setdefault(mname, OwnerModel()).load(sessions)


# ---------------------------------------------------------------------------
# 2. Keys, roles, rotation
#    keys.json stores only SHA-256 hashes. Roles: user < viewer < operator < admin.
# ---------------------------------------------------------------------------
def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def read_keys_file() -> dict:
    data = read_json(KEYS_FILE, {"keys": []})
    data.setdefault("keys", [])
    return data


_keys_cache = {"mtime": None, "by_hash": {}}


def key_role(k: dict) -> str:
    return k.get("role") or ("admin" if k.get("admin") else "user")


def active_keys() -> dict:
    if not os.path.exists(KEYS_FILE):
        return {}
    mtime = os.path.getmtime(KEYS_FILE)
    if mtime != _keys_cache["mtime"]:
        by = {}
        for k in read_keys_file()["keys"]:
            if k.get("revoked"):
                continue
            by[k["hash"]] = k
            if k.get("prev_hash") and time.time() < k.get("prev_until", 0):
                by[k["prev_hash"]] = k            # old key still valid during the grace period
        _keys_cache.update(mtime=mtime, by_hash=by)
    return _keys_cache["by_hash"]


def create_key(name, team, limit, role="user", models=None, key=None) -> str:
    data = read_keys_file()
    if any(k["name"] == name and not k.get("revoked") for k in data["keys"]):
        sys.exit(f"A key named '{name}' already exists. Revoke it first or pick another name.")
    key = key or "sk-fleet-" + secrets.token_urlsafe(24)
    data["keys"].append({"name": name, "team": team, "hash": key_hash(key), "prefix": key[:13] + "...",
                         "daily_limit": limit, "models": models, "role": role,
                         "admin": role == "admin", "created": time.strftime("%Y-%m-%d %H:%M")})
    write_json(KEYS_FILE, data)
    return key


def rotate_key(name) -> str:
    data = read_keys_file()
    k = next((k for k in data["keys"] if k["name"] == name and not k.get("revoked")), None)
    if not k:
        sys.exit(f"No active key named '{name}'.")
    key = "sk-fleet-" + secrets.token_urlsafe(24)
    k.update(prev_hash=k["hash"], prev_until=time.time() + KEY_GRACE_S, hash=key_hash(key),
             prefix=key[:13] + "...", rotated=time.strftime("%Y-%m-%d %H:%M"))
    write_json(KEYS_FILE, data)
    return key


def caller(request: Request):
    auth = request.headers.get("authorization", "")
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return active_keys().get(key_hash(key)) if key else None


def api_error(status: int, message: str, code: str, headers=None):
    return JSONResponse({"error": {"message": message, "type": code, "code": code}},
                        status_code=status, headers=headers)


AUTH_FAILS = {}                  # client IP -> recent failed attempts (times)
AUTH_FAIL_LIMIT, AUTH_FAIL_WINDOW_S = int(os.environ.get("AUTH_FAIL_LIMIT", "20")), 60.0


def auth_blocked(request) -> bool:
    ip = request.client.host if request.client else "?"
    if ip in ("127.0.0.1", "::1") and not os.environ.get("AUTH_LOCKOUT_LOCAL"):
        return False                                 # never lock the router machine out of itself
    q = [t for t in AUTH_FAILS.get(ip, []) if time.time() - t < AUTH_FAIL_WINDOW_S]
    AUTH_FAILS[ip] = q
    return len(q) >= AUTH_FAIL_LIMIT


def auth_failed(request):
    ip = request.client.host if request.client else "?"
    AUTH_FAILS.setdefault(ip, []).append(time.time())
    if len(AUTH_FAILS) > 5000:                       # bound memory under a flood of addresses
        AUTH_FAILS.pop(next(iter(AUTH_FAILS)))
    if len(AUTH_FAILS[ip]) == AUTH_FAIL_LIMIT:
        log(f"SECURITY: {AUTH_FAIL_LIMIT} failed logins from {ip} in a minute: blocked for "
            f"{AUTH_FAIL_WINDOW_S:.0f} s")


def require(request: Request, role: str):
    """(account, None) if allowed, else (None, error response)."""
    if auth_blocked(request):
        return None, api_error(429, "Too many failed attempts from this address. Wait a minute.", "rate_limited")
    acct = caller(request)
    if not acct:
        if request.headers.get("authorization"):
            auth_failed(request)
        return None, api_error(401, "Missing or invalid API key.", "invalid_api_key")
    if ROLE_RANK[key_role(acct)] < ROLE_RANK[role]:
        return None, api_error(403, f"This needs the '{role}' role or higher.", "forbidden")
    return acct, None


def ensure_agent_token():
    data = read_keys_file()
    if data.get("agent_token_hash"):
        return None
    preset = os.environ.get("FLEET_AGENT_TOKEN")          # containers: token comes from a Secret
    if preset:
        data["agent_token_hash"] = key_hash(preset)
        write_json(KEYS_FILE, data)
        return None
    token = "agt-" + secrets.token_urlsafe(24)
    data["agent_token_hash"] = key_hash(token)
    write_json(KEYS_FILE, data)
    return token


def agent_allowed(request: Request, machine: str):
    """(allowed, record or None). Shared agent token, or the machine's own (current or previous) token."""
    token = request.headers.get("x-agent-token", "")
    if not token or auth_blocked(request):
        return False, None
    data, h = read_keys_file(), key_hash(token)
    if data.get("agent_token_hash") and secrets.compare_digest(h, data["agent_token_hash"]):
        return True, None
    rec = data.get("machines", {}).get(machine or "")
    if rec and (secrets.compare_digest(h, rec["hash"]) or
                (rec.get("prev_hash") and time.time() < rec.get("prev_until", 0)
                 and secrets.compare_digest(h, rec["prev_hash"]))):
        return True, rec
    auth_failed(request)
    return False, None


_drain_cache = {"mtime": None, "set": set()}


def drained() -> set:
    try:
        m = os.path.getmtime(KEYS_FILE)
    except OSError:
        return set()
    if m != _drain_cache["mtime"]:
        _drain_cache.update(mtime=m, set=set(read_keys_file().get("drained", [])))
    return _drain_cache["set"]


# usage ---------------------------------------------------------------------
USAGE = read_json(USAGE_FILE, {})


def today():
    return time.strftime("%Y-%m-%d")


def used_today(name):
    return USAGE.get(today(), {}).get(name, {}).get("tokens", 0)


def add_usage(name, tokens):
    row = USAGE.setdefault(today(), {}).setdefault(name, {"tokens": 0, "requests": 0})
    row["tokens"] += int(tokens)
    row["requests"] += 1
    for old in sorted(USAGE)[:-31]:
        del USAGE[old]
    write_json(USAGE_FILE, USAGE)


def prompt_tokens_of(messages) -> int:
    chars = sum(len(m.get("content") or "") for m in messages if isinstance(m.get("content"), str))
    return chars // 4 + 4 * len(messages)


# ---------------------------------------------------------------------------
# 3. Nodes and machines
# ---------------------------------------------------------------------------
def init_node(n: dict) -> dict:
    n.setdefault("managed", False)
    n.setdefault("secret", None)
    n.setdefault("accel", "cpu")
    dep = DEPLOY.items.get(n["model"], {})
    n["perf"] = NodeModel(n["accel"], dep.get("weights_gb", 2.0))
    saved = (SAVED.get("nodes") or {}).get(n["name"])
    if saved:
        n["perf"].load(saved)
    n.update(healthy=False, inflight=0, served=0, failures=0, last_active=0.0, last_bench=0.0,
             owner_active=False, agent_seen=None, agent_reason=None, thermal=None,
             fail_times=deque(maxlen=10), breaker_until=0.0, probing=False)
    return n


if os.environ.get("NODES_JSON"):                     # fixed nodes for testing without agents
    for spec in json.loads(os.environ["NODES_JSON"]):
        NODES.append(init_node(spec))


def node_headers(n):
    return {"Authorization": f"Bearer {n['secret']}"} if n.get("secret") else {}


def node_by_name(name):
    return next((n for n in NODES if n["name"] == name), None)


def machine_inflight(machine):
    return sum(x["inflight"] for x in NODES if x["machine"] == machine)


def available(n) -> bool:
    if n["agent_seen"] is not None and time.time() - n["agent_seen"] > AGENT_STALE_S:
        return False
    if n["machine"] in drained():
        return False
    m = MACHINES.get(n["machine"])
    if m and (m.get("mem_pressure") or 0) > 0.97:
        return False                                 # about to swap: protect the machine
    return not n["owner_active"]


def breaker_ok(n) -> bool:
    if time.time() < n["breaker_until"]:
        return False
    if n["breaker_until"] and not n["probing"]:      # half-open: let one request test it
        return True
    return not n["breaker_until"]


def breaker_fail(n, why):
    n["failures"] += 1
    n["fail_times"].append(time.time())
    n["healthy"] = False
    recent = [t for t in n["fail_times"] if time.time() - t < BREAKER_WINDOW_S]
    if len(recent) >= BREAKER_FAILS or n["probing"]:
        n["breaker_until"] = time.time() + BREAKER_OPEN_S
        METRICS.breaker.inc(node=n["name"])
        log(f"{n['name']:<14} circuit breaker OPEN for {BREAKER_OPEN_S}s ({why})")
    n["probing"] = False


def breaker_success(n):
    if n["breaker_until"]:
        log(f"{n['name']:<14} circuit breaker closed again")
    n["breaker_until"], n["probing"] = 0.0, False


def slow_factor(n) -> float:
    m = MACHINES.get(n["machine"]) or {}
    f = 1.0
    if n.get("thermal") or m.get("thermal"):
        f *= 1.25
    mp = m.get("mem_pressure") or 0
    if mp > 0.9:
        f *= 1.0 + (mp - 0.9) * 5                     # 90% -> 1.0, 97% -> 1.35
    return f


def owner_risk(machine, horizon_s) -> float:
    m = MACHINES.get(machine)
    if not m or m["role"] != "bonus":
        return 0.0
    return OWNERS.setdefault(machine, OwnerModel()).p_return_within(m.get("idle_s") or 0, horizon_s)


def rank(ctx, skip=()):
    """Candidate nodes for this request, best first, with their predictions."""
    pool = []
    for n in NODES:
        if n["model"] != ctx["model"] or n["name"] in skip:
            continue
        if not (n["healthy"] and available(n) and breaker_ok(n)):
            continue
        if ctx["priority"] == "batch" and not ctx.get("batch_overdue") \
                and n["inflight"] >= SLOTS_PER_NODE - BATCH_RESERVE:
            continue                                  # last free slots stay for people (see admit())
        cached = PREFIX.cached_tokens(n["name"], ctx["chain"])
        args = dict(prompt_tokens=ctx["prompt_tokens"], cached_tokens=cached, out_tokens=ctx["out_tokens"],
                    queue_ahead=max(0, n["inflight"] - SLOTS_PER_NODE + 1), slots=SLOTS_PER_NODE,
                    machine_level=machine_inflight(n["machine"]) + 1, slow_factor=slow_factor(n))
        first = n["perf"].predict(**args)
        pred = n["perf"].predict(**args, risk_p=owner_risk(n["machine"], first["mean"]))
        score = pred["p90"]
        labels = (MACHINES.get(n["machine"]) or {}).get("labels", [])
        heavy_prefill = pred["uncached_tokens"] > max(512, 4 * ctx["out_tokens"])
        heavy_decode = ctx["out_tokens"] > 4 * max(pred["uncached_tokens"], 1)
        if (heavy_prefill and "prefill" in labels) or (heavy_decode and "decode" in labels):
            score *= 0.85                             # phase-aware pools
        pool.append((score, n, pred, cached))
    pool.sort(key=lambda x: x[0])
    if ctx.get("prefer"):
        pool.sort(key=lambda x: x[1]["name"] != ctx["prefer"])
    return pool


# ---------------------------------------------------------------------------
# 4. Placement and autoscaling
# ---------------------------------------------------------------------------
def live_machines() -> dict:
    now, dr = time.time(), drained()
    out = {}
    for k, m in MACHINES.items():
        if now - m["last_seen"] < AGENT_STALE_S and m["llama_found"]:
            out[k] = {**m, "drained": k in dr}
    return out


START_TIME = time.time()
PLACEMENT_WARMUP_S = float(os.environ.get("PLACEMENT_WARMUP_S", "8"))   # let all agents report first


def make_placement() -> dict:
    machines = live_machines()
    settled = time.time() - START_TIME >= PLACEMENT_WARMUP_S
    for k, m in machines.items():          # after warm-up, copies stay where they were placed
        m["sticky"] = [a["name"] for a in PLACEMENT["plan"].get(k, [])] if settled and PLACEMENT.get("settled") else []
    PLACEMENT["settled"] = settled
    plan, unplaced = plan_placement(DEPLOY, machines, lambda k: owner_risk(k, 600))
    PLACEMENT.update(plan=plan, unplaced=unplaced)
    return plan


def autoscale_tick():
    make_placement()
    for d in DEPLOY.ordered():
        copies = [n for n in NODES if n["model"] == d["name"] and n["healthy"]]
        util = (sum(n["inflight"] for n in copies) / (len(copies) * SLOTS_PER_NODE)) if copies else 0.0
        AUTOSCALER.sample(d["name"], util)
        trial = d["desired"]
        d["desired"] = trial + 1
        _, unplaced = plan_placement(DEPLOY, live_machines(), lambda k: owner_risk(k, 600))
        can_more = not any(u["model"] == d["name"] for u in unplaced)
        d["desired"] = trial
        step = AUTOSCALER.decide(d, len(copies), can_more)
        if step:
            d["desired"] += step
            METRICS.scale.inc(deployment=d["name"], direction="up" if step > 0 else "down")
            log(f"autoscaler: {d['name']} {'UP' if step > 0 else 'DOWN'} to {d['desired']} copies "
                f"(utilisation {util:.0%})")


def sync_nodes(m: dict) -> None:
    running = {r["model"]: r["port"] for r in m["running"] if r.get("model") in DEPLOY.items}
    assigned = {a["name"]: a for a in PLACEMENT["plan"].get(m["name"], [])}
    for n in [n for n in NODES if n["machine"] == m["name"] and n["managed"]]:
        url = f"http://{m['ip']}:{running.get(n['model'])}"
        if n["model"] not in running or n["url"] != url:
            NODES.remove(n)
            SAVED.setdefault("nodes", {})[n["name"]] = n["perf"].to()   # keep what it learned for its return
            PREFIX.forget(n["name"])
            log(f"{n['name']:<14} removed (model stopped on {m['name']})")
    for model, port in running.items():
        name = f"{m['name']}-{model}"
        if not any(n["name"] == name for n in NODES):
            accel = (assigned.get(model) or {}).get("accel") or (m.get("accel") or {}).get("type", "cpu")
            NODES.append(init_node({"name": name, "machine": m["name"], "model": model, "accel": accel,
                                    "url": f"http://{m['ip']}:{port}", "managed": True,
                                    "secret": m.get("secret")}))
            log(f"{name:<14} added: {model} on {m['name']} ({accel}) port {port}")


# ---------------------------------------------------------------------------
# 5. Health checks, benchmarks, state saving, discovery beacon, standby router
# ---------------------------------------------------------------------------
def extract_timings(obj):
    t = obj.get("timings") or {}
    return {"prompt_n": t.get("prompt_n"), "prompt_ms": t.get("prompt_ms"), "predicted_n": t.get("predicted_n"),
            "predicted_ms": t.get("predicted_ms"), "cache_n": t.get("cache_n")} if t else None


def learn(n, *, timings, prompt_tokens, cached_est, out_tokens, ttft_s, total_s, level):
    if timings and timings.get("predicted_ms"):
        processed = timings.get("prompt_n") or 0
        cached = timings.get("cache_n")
        if cached is None:
            cached = max(0, prompt_tokens - processed)
        n["perf"].observe(prompt_tokens_processed=processed, prompt_s=(timings.get("prompt_ms") or 0) / 1000,
                          out_tokens=timings.get("predicted_n") or out_tokens,
                          decode_s=timings["predicted_ms"] / 1000, level=level, service_s=total_s,
                          cached_tokens=cached, prompt_tokens_total=processed + cached)
        METRICS.tokens.inc(cached, kind="cached", model=n["model"])              # measured by the engine
        METRICS.tokens.inc(cached_est or 0, kind="cached_estimated", model=n["model"])   # router's guess
    else:
        n["perf"].observe(prompt_tokens_processed=0, prompt_s=0, out_tokens=max(0, out_tokens - 1),
                          decode_s=max(1e-3, total_s - (ttft_s or 0)), level=level, service_s=total_s)
        if ttft_s:
            n["perf"].observe_ttft(ttft_s, max(0, prompt_tokens - cached_est))
    if out_tokens > 1 and ttft_s is not None:
        METRICS.tpot.observe(max(0.0, total_s - ttft_s) / (out_tokens - 1), model=n["model"])


async def benchmark(n):
    if not available(n):
        return
    n["last_bench"] = time.time()
    body = {"model": n["model"], "max_tokens": 48, "temperature": 0, "cache_prompt": False,
            "messages": [{"role": "user", "content": "Count from 1 to 30, separated by commas."}]}
    n["inflight"] += 1
    level = machine_inflight(n["machine"])
    t0 = time.time()
    try:
        r = await client.post(n["url"] + "/v1/chat/completions", json=body, headers=node_headers(n))
        r.raise_for_status()
        data = r.json()
        secs = time.time() - t0
        toks = (data.get("usage") or {}).get("completion_tokens") or 0
        learn(n, timings=extract_timings(data), prompt_tokens=30, cached_est=0, out_tokens=toks,
              ttft_s=None, total_s=secs, level=level)
        tp, _ = n["perf"].tpot_at(1)
        log(f"{n['name']:<14} benchmarked: {1 / tp:.1f} tokens/s decode, "
            f"{n['perf'].prefill_tps():.0f} tokens/s prefill")
    except Exception as e:
        log(f"{n['name']:<14} benchmark failed: {e}")
    finally:
        n["inflight"] -= 1


async def check(n):
    was = n["healthy"]
    try:
        r = await client.get(n["url"] + "/health", timeout=2.0)
        n["healthy"] = r.status_code == 200
    except Exception:
        n["healthy"] = False
    if was != n["healthy"]:
        log(f"{n['name']:<14} is now {'UP' if n['healthy'] else 'DOWN'}")
        if n["healthy"]:
            spawn(benchmark(n))
    elif (n["healthy"] and available(n) and n["inflight"] == 0 and machine_inflight(n["machine"]) == 0
          and time.time() - n["last_active"] > REBENCH_IDLE_S and time.time() - n["last_bench"] > REBENCH_EVERY_S):
        spawn(benchmark(n))


def save_state():
    write_json(STATE_FILE, {"saved": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "nodes": {**(SAVED.get("nodes") or {}), **{n["name"]: n["perf"].to() for n in NODES}},
                            "owners": {k: o.to() for k, o in OWNERS.items()},
                            "desired": {k: d["desired"] for k, d in DEPLOY.items.items()}})


async def health_loop():
    tick = 0
    while True:
        if is_active():
            try:                                      # one bad tick must never stop the loop
                await asyncio.gather(*(check(n) for n in list(NODES)))
                DEPLOY.reload()
                if tick % 5 == 0:
                    autoscale_tick()
                if tick % 15 == 0:
                    save_state()
            except Exception as e:
                log(f"health loop error (continuing): {type(e).__name__}: {e}\n{traceback.format_exc(limit=4)}")
        tick += 1
        await asyncio.sleep(HEALTH_EVERY_S)


async def beacon_loop():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setblocking(False)
    while True:
        if is_active():
            msg = json.dumps({"fleet": "private-ai-fleet", "port": PORT, "scheme": SCHEME,
                              "epoch": ha_epoch()}).encode()
            try:
                sock.sendto(msg, ("255.255.255.255", DISCOVERY_PORT))
            except OSError:
                pass
        await asyncio.sleep(2)


HA_CLIENTS = {}
HA_WARNED = set()


def ha_client(url):
    """One client per HA peer/witness. HTTPS: mutual TLS against the fleet CA (our certificate is
    presented as the client certificate; theirs must be signed by the same CA). No trust-on-first-use."""
    if url in HA_CLIENTS:
        return HA_CLIENTS[url]
    if url.startswith("https://"):
        from fleet_tls import CA_CERT, client_context
        HA_CLIENTS[url] = httpx.AsyncClient(timeout=2.0, verify=client_context(CA_CERT, TLS_CERT, TLS_KEY))
    else:
        if url not in HA_WARNED:
            HA_WARNED.add(url)
            log(f"HA WARNING: {url} is plain HTTP (HA_ALLOW_PLAINTEXT=1): votes and state cross the network "
                "unencrypted. Use the fleet CA (tls-setup / tls-issue) in production.")
        HA_CLIENTS[url] = httpx.AsyncClient(timeout=2.0)
    return HA_CLIENTS[url]


async def ha_ask(url, body):
    try:
        r = await ha_client(url).post(url + "/ha/vote", json=body, headers={"x-ha-token": HA_TOKEN})
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


async def ha_loop():
    """Lease rounds (see fleet_ha.py). The standby also copies the active router's files."""
    if not ELECTOR:
        return
    last_sync, was = 0.0, False
    while True:
        try:
            await ELECTOR.round()
            now_active = is_active()
            if now_active and not was:
                take_over_state()
            was = now_active
        except Exception:
            pass
        await asyncio.sleep(RENEW_EVERY_S)


def take_over_state():
    """Becoming the leader: everything in memory must come from the replicated files."""
    USAGE.clear()
    USAGE.update(read_json(USAGE_FILE, {}))
    SAVED.clear()
    SAVED.update(read_json(STATE_FILE, {}))
    DEPLOY.reload(force=True)
    WAL.watch(ha_epoch())
    log(f"HA: took over the replicated state at log position {WAL.seq}")


async def wal_loop():
    """Leader: log changes other processes made to the state files (the CLI).
    Standby: follow the leader's log continuously (long-poll), applying records in order."""
    while True:
        try:
            if is_active():
                WAL.watch(ha_epoch())
                await asyncio.sleep(WATCH_S)
                continue
            if not ELECTOR or ELECTOR.isolated or HA_PEER in ELECTOR.blocked:
                await asyncio.sleep(0.5)
                continue
            seq, sha = WAL.position()
            r = await ha_client(HA_PEER).get(HA_PEER + "/ha/wal", headers={"x-ha-token": HA_TOKEN},
                                             params={"since": seq, "sha": sha}, timeout=4.0)
            if r.status_code != 200:
                await asyncio.sleep(0.5)
                continue
            body = r.json()
            HA["peer_seen"] = time.time()
            if body.get("snapshot"):
                WAL.install_snapshot(body["snapshot"])
                log(f"HA: copied a full state snapshot from the leader (position {WAL.seq})")
            elif body.get("records"):
                WAL.apply(body["records"])
        except Exception:
            await asyncio.sleep(0.5)


async def replicated(seq, timeout=2.0):
    """Wait until the standby has applied the log up to `seq` (an acknowledgement). True at once
    without HA. False on timeout: the change is durable here but not yet on the standby."""
    if not ELECTOR:
        return True
    t0 = time.time()
    while time.time() - t0 < timeout:
        if WAL.standby_acked >= seq:
            return True
        await asyncio.sleep(0.05)
    return False


HA_PORT = int(os.environ.get("HA_PORT", str(PORT + 2)))


async def serve_mtls(asgi, port):
    """A second HTTPS listener that refuses any client without a certificate from the fleet CA."""
    import contextlib
    import ssl as _ssl
    from fleet_tls import CA_CERT
    cfg = uvicorn.Config(asgi, host="0.0.0.0", port=port, log_level="warning", ssl_certfile=TLS_CERT,
                         ssl_keyfile=TLS_KEY, ssl_ca_certs=CA_CERT, ssl_cert_reqs=_ssl.CERT_REQUIRED)
    server = uvicorn.Server(cfg)
    server.capture_signals = lambda: contextlib.nullcontext()     # the main server owns the signals
    await server.serve()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global ELECTOR
    if HA_PEER:
        ELECTOR = Elector(os.environ.get("HA_ID") or f"{lan_ip()}:{PORT}", OWN_VOTER, [HA_PEER, HA_WITNESS],
                          ha_ask, log, primary=HA_PRIMARY)
        log(f"HA: starting as STANDBY; becomes active only with a majority lease "
            f"(voters: this router, {HA_PEER}, witness {HA_WITNESS})")
    tasks = [asyncio.create_task(x()) for x in (health_loop, beacon_loop, ha_loop, wal_loop)]
    if HA_MTLS:
        tasks.append(asyncio.create_task(serve_mtls(ha_app, HA_PORT)))
        log(f"HA: votes and state on port {HA_PORT}, mutual TLS (client certificate from the fleet CA required)")
    yield
    for t in tasks:
        t.cancel()
    save_state()
    await client.aclose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)   # no public API map


def standby_block():
    if not is_active():
        return api_error(503, "This router is the standby; the active router serves requests.", "standby")
    return None


# ---------------------------------------------------------------------------
# 6. Serving: hedged first token, failover that resumes from sent text,
#    stall detection, overlap removal, learning from every answer
# ---------------------------------------------------------------------------
class Attempt:
    """One streamed request to one node, read in the background into a queue."""

    def __init__(self, n, req, first_timeout):
        self.n, self.q, self.t0 = n, asyncio.Queue(), time.time()
        self.first_token_t, self.tokens, self.timings, self.level = None, 0, None, 0
        self.task = asyncio.create_task(self._read(req, first_timeout))
        self.watch = asyncio.create_task(self._watch())

    async def _watch(self):
        """If the machine's agent goes silent (Wi-Fi off, sleep, crash), give up on this attempt
        at once instead of waiting STALL_S for the next token."""
        while not self.task.done():
            await asyncio.sleep(1.0)
            seen = self.n.get("agent_seen")
            if seen is not None and time.time() - seen > AGENT_STALE_S + 1 and not self.task.done():
                self.task.cancel()
                await self.q.put(("error", RuntimeError(f"{self.n['machine']} went offline")))
                return

    async def _read(self, req, first_timeout):
        try:
            timeout = httpx.Timeout(max(STALL_S, first_timeout), connect=2.0)
            async with client.stream("POST", self.n["url"] + "/v1/chat/completions", json=req,
                                     headers=node_headers(self.n), timeout=timeout) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                async for line in resp.aiter_lines():
                    if line.startswith("data:"):
                        data = line[5:].strip()
                        if data == "[DONE]":
                            await self.q.put(("done", None))
                            return
                        await self.q.put(("chunk", json.loads(data)))
            await self.q.put(("error", RuntimeError("stream ended early")))
        except asyncio.CancelledError:
            raise
        except httpx.ReadTimeout:
            await self.q.put(("error", RuntimeError(f"stalled: no token for {STALL_S:.0f}s")))
        except Exception as e:
            await self.q.put(("error", e))

    def cancel(self):
        self.task.cancel()
        self.watch.cancel()


def piece_of(obj):
    return ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")


async def first_content(att, timeout=None):
    """Wait until the attempt produces its first text token. Returns (kind, buffered events)."""
    buf, deadline = [], (time.time() + timeout) if timeout else None
    while True:
        wait = None if deadline is None else max(0.0, deadline - time.time())
        try:
            kind, obj = await asyncio.wait_for(att.q.get(), timeout=wait)
        except asyncio.TimeoutError:
            att.pending = buf
            return "timeout", buf
        buf.append((kind, obj))
        if kind != "chunk" or piece_of(obj):
            return kind, buf


def build_request(ctx, generated, tokens_out):
    req = dict(ctx["body"], stream=True, cache_prompt=True, model=ctx["model"])
    if generated:
        req["messages"] = list(ctx["body"]["messages"]) + [{"role": "assistant", "content": generated}]
        if ctx["body"].get("max_tokens"):
            req["max_tokens"] = max(1, ctx["body"]["max_tokens"] - tokens_out)
    return req


def start_attempt(n, req, pred):
    n["inflight"] += 1
    if n["breaker_until"]:
        n["probing"] = True
    att = Attempt(n, req, first_timeout=3 * pred["p90"] + 10)
    att.level = machine_inflight(n["machine"])
    return att


def finish_attempt(att, ok, ctx, cached):
    n = att.n
    n["inflight"] -= 1
    n["last_active"] = time.time()
    total = time.time() - att.t0
    ttft = (att.first_token_t - att.t0) if att.first_token_t else None
    if ok:
        breaker_success(n)
        ctx.setdefault("first_timings", att.timings)
        if att.tokens >= 2:
            learn(n, timings=att.timings, prompt_tokens=ctx["prompt_tokens"], cached_est=cached,
                  out_tokens=att.tokens, ttft_s=ttft, total_s=total, level=max(1, att.level))
    return ttft, total


BATCH_WAIT_S = float(os.environ.get("BATCH_WAIT_S", "120"))
BATCH_WAITING = {"n": 0}


async def admit(ctx):
    """Router-side priority queue. Interactive requests go straight through. A batch request waits
    here while every node for its model has fewer than BATCH_RESERVE free slots, so a person who
    arrives during a batch job does not queue behind it. After BATCH_WAIT_S it goes anyway."""
    if ctx["priority"] != "batch":
        return 0.0
    t0 = time.time()
    BATCH_WAITING["n"] += 1
    try:
        while not rank(ctx):
            if not rank(dict(ctx, batch_overdue=True)):
                break                                 # nothing serves this model at all: fail normally
            if time.time() - t0 > BATCH_WAIT_S:
                ctx["batch_overdue"] = True           # waited long enough: compete like everyone else
                break
            await asyncio.sleep(0.05)
    finally:
        BATCH_WAITING["n"] -= 1
    return time.time() - t0


def pred_fields(pred, n, ctx, cached_est, out_tokens, timings=None):
    """What the scheduler predicted for this request, for later calibration checks."""
    if not pred:
        return {}
    t = timings or {}
    return {"predicted_s": round(pred["mean"], 3), "predicted_p90_s": round(pred["p90"], 3),
            "predicted_raw_s": round(pred["model_mean"], 3), "calibrated": pred["calibrated"],
            "level": pred["level"], "accel": n["accel"] if n else None, "max_tokens": ctx["out_tokens"],
            "kv_estimated_tokens": cached_est, "kv_measured_tokens": t.get("cache_n")}


async def stream_answer(ctx):
    generated, tokens_out, stream_id, tried = "", 0, None, set()
    nodes_used, overlap_total, hedged, status = [], 0, False, "ok"
    t_start, ttft_first, pred_first, cached_first = time.time(), None, None, 0
    await admit(ctx)
    try:
        while True:
            ranked = rank(ctx, skip=tried) or rank(dict(ctx, batch_overdue=True), skip=tried)
            if not ranked:
                status = "no_node"
                yield f"data: {json.dumps({'error': {'message': 'no node available to continue this answer'}})}\n\n"
                yield "data: [DONE]\n\n"
                return
            _, n, pred, cached = ranked[0]
            if pred_first is None:
                pred_first, cached_first = pred, cached
            tried.add(n["name"])
            req = build_request(ctx, generated, tokens_out)
            att = start_attempt(n, req, pred)
            if generated:
                METRICS.failovers.inc(model=ctx["model"])
                log(f"{n['name']:<14} RESUMING the answer after {tokens_out} tokens")
                yield f": switched to {n['name']}\n\n"

            # --- hedge: if the first token is late, ask a second node and keep the faster ------
            kind, buf = "timeout", []
            if not generated and HEDGE and ctx["priority"] == "interactive" and len(ranked) > 1:
                delay = min(HEDGE_MAX_S, max(HEDGE_MIN_S, 1.5 * pred["ttft"] + 0.3))
                kind, buf = await first_content(att, delay)
                if kind == "timeout":
                    _, n2, pred2, cached2 = ranked[1]
                    tried.add(n2["name"])
                    att2 = start_attempt(n2, req, pred2)
                    hedged = True
                    METRICS.hedges.inc(result="started", model=ctx["model"])
                    log(f"{n['name']:<14} slow first token: HEDGING on {n2['name']}")
                    w1 = asyncio.create_task(first_content(att))
                    w2 = asyncio.create_task(first_content(att2))
                    done, _ = await asyncio.wait({w1, w2}, return_when=asyncio.FIRST_COMPLETED)
                    win = w1 if w1 in done else w2
                    k, b = win.result()
                    if k != "chunk":                      # the first to answer failed: take the other
                        other = w2 if win is w1 else w1
                        k2, b2 = await other
                        if k2 == "chunk":
                            win, k, b = other, k2, b2
                    lose = w2 if win is w1 else w1
                    lose.cancel()
                    (att2 if win is w1 else att).cancel()
                    finish_attempt(att2 if win is w1 else att, False, ctx, 0)
                    if win is w2:
                        METRICS.hedges.inc(result="hedge_won", model=ctx["model"])
                        att, n, pred, cached, buf = att2, n2, pred2, cached2, b
                    else:
                        buf = buf + b
                    kind = k
            if kind == "timeout":
                k3, b3 = await first_content(att)
                buf, kind = buf + b3, k3
            if not generated:
                yield f": served by {n['name']}{' (hedged)' if hedged else ''}\n\n"
            nodes_used.append(n["name"])

            # --- relay tokens; remove text repeated at a failover seam -------------------------
            finished, holding = False, (bool(generated) and len(generated) >= 4)
            hold_buf, hold_objs = "", []

            def emit(obj, text=None):
                nonlocal stream_id
                stream_id = stream_id or obj.get("id")
                obj["id"] = stream_id
                if text is not None:
                    obj["choices"][0]["delta"]["content"] = text
                return f"data: {json.dumps(obj)}\n\n"

            async def events():
                for e in buf:
                    yield e
                while True:
                    yield await att.q.get()

            try:
                async for kind, obj in events():
                    if kind == "done":
                        finished = True
                        break
                    if kind == "error":
                        raise obj
                    piece = piece_of(obj)
                    if obj.get("timings"):
                        att.timings = extract_timings(obj)
                    if piece:
                        if n["name"] in INJECT_FAIL and att.tokens >= INJECT_FAIL[n["name"]]:
                            INJECT_FAIL.pop(n["name"])
                            raise RuntimeError("injected failure (test)")
                        if att.first_token_t is None:
                            att.first_token_t = time.time()
                            ttft_first = ttft_first or (att.first_token_t - t_start)
                        att.tokens += 1
                        if holding:                       # collect a few characters, then trim overlap
                            hold_buf += piece
                            hold_objs.append(obj)
                            if len(hold_buf) < 24 and len(hold_objs) < 8:
                                continue
                            ov = 0
                            for k in range(min(60, len(hold_buf), len(generated)), 3, -1):
                                if generated.endswith(hold_buf[:k]):
                                    ov = k
                                    break
                            text, holding = hold_buf[ov:], False
                            overlap_total += ov
                            if text:
                                generated += text
                                tokens_out += 1
                                yield emit(hold_objs[-1], text)
                            continue
                        generated += piece
                        tokens_out += 1
                        yield emit(obj)
                    elif not holding:
                        yield emit(obj)
                    if (obj.get("choices") or [{}])[0].get("finish_reason"):
                        finished = True
                if holding and hold_buf:                  # very short continuation
                    generated += hold_buf
                    yield emit(hold_objs[-1], hold_buf)
                if not finished:
                    raise RuntimeError("stream ended early")
            except Exception as e:
                finish_attempt(att, False, ctx, cached)
                breaker_fail(n, f"mid-stream after {tokens_out} tokens: {e}")
                continue
            finish_attempt(att, True, ctx, cached)
            n["served"] += 1
            PREFIX.remember(n["name"], ctx["chain"])
            PREFIX.remember(n["name"], message_chain_hashes(
                list(ctx["body"]["messages"]) + [{"role": "assistant", "content": generated}]))
            yield "data: [DONE]\n\n"
            return
    finally:
        total = time.time() - t_start
        add_usage(ctx["account"]["name"], ctx["prompt_tokens"] + tokens_out)
        ok = status == "ok" and tokens_out > 0
        METRICS.requests.inc(model=ctx["model"], node=nodes_used[-1] if nodes_used else "none",
                             status="ok" if ok else status)
        METRICS.tokens.inc(tokens_out, kind="completion", model=ctx["model"])
        METRICS.tokens.inc(ctx["prompt_tokens"], kind="prompt", model=ctx["model"])
        if ttft_first is not None:
            METRICS.ttft.observe(ttft_first, model=ctx["model"], priority=ctx["priority"])
        METRICS.latency.observe(total, model=ctx["model"], priority=ctx["priority"])
        first_node = node_by_name(nodes_used[0]) if nodes_used else None
        if pred_first and ok and len(nodes_used) == 1:
            METRICS.pred_err.observe(total / max(pred_first["mean"], 1e-3), model=ctx["model"])
            if first_node:
                first_node["perf"].record_outcome(pred_first["model_mean"], total, pred_first["level"])
        SLO.record(ok, ttft_first, total, ctx["priority"])
        REQLOG.write({"id": ctx["rid"], "key": ctx["account"]["name"], "model": ctx["model"],
                      "priority": ctx["priority"], "stream": True, "nodes": nodes_used,
                      "failovers": max(0, len(nodes_used) - 1), "hedged": hedged,
                      "overlap_removed_chars": overlap_total, "status": "ok" if ok else status,
                      "ttft_s": round(ttft_first, 3) if ttft_first else None, "total_s": round(total, 3),
                      "prompt_tokens": ctx["prompt_tokens"], "completion_tokens": tokens_out,
                      **pred_fields(pred_first, first_node, ctx, cached_first, tokens_out,
                                    timings=ctx.get("first_timings") if len(nodes_used) == 1 else None)})


async def answer_json(ctx):
    t_start, tried, nodes_used = time.time(), set(), []
    await admit(ctx)
    while True:
        ranked = rank(ctx, skip=tried) or rank(dict(ctx, batch_overdue=True), skip=tried)
        if not ranked:
            SLO.record(False, None, time.time() - t_start, ctx["priority"])
            METRICS.requests.inc(model=ctx["model"], node="none", status="no_node")
            return api_error(503, f"No available machine for '{ctx['model']}' right now.", "no_capacity",
                             {"x-request-id": ctx["rid"]})
        _, n, pred, cached = ranked[0]
        tried.add(n["name"])
        nodes_used.append(n["name"])
        n["inflight"] += 1
        level = machine_inflight(n["machine"])
        if n["breaker_until"]:
            n["probing"] = True
        t0 = time.time()
        try:
            req = dict(ctx["body"], stream=False, cache_prompt=True, model=ctx["model"])
            r = await client.post(n["url"] + "/v1/chat/completions", json=req, headers=node_headers(n),
                                  timeout=httpx.Timeout(max(STALL_S, 3 * pred["p90"] + 10), connect=2.0))
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            n["inflight"] -= 1
            breaker_fail(n, f"{type(e).__name__}: {e}")
            continue
        n["inflight"] -= 1
        n["last_active"] = time.time()
        breaker_success(n)
        total = time.time() - t0
        usage = data.get("usage") or {}
        toks = usage.get("completion_tokens") or 0
        learn(n, timings=extract_timings(data), prompt_tokens=ctx["prompt_tokens"], cached_est=cached,
              out_tokens=toks, ttft_s=None, total_s=total, level=level)
        n["served"] += 1
        PREFIX.remember(n["name"], ctx["chain"])
        reply = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        PREFIX.remember(n["name"], message_chain_hashes(
            list(ctx["body"]["messages"]) + [{"role": "assistant", "content": reply}]))
        add_usage(ctx["account"]["name"], (usage.get("prompt_tokens") or ctx["prompt_tokens"]) + toks)
        e2e = time.time() - t_start
        METRICS.requests.inc(model=ctx["model"], node=n["name"], status="ok")
        METRICS.tokens.inc(toks, kind="completion", model=ctx["model"])
        METRICS.latency.observe(e2e, model=ctx["model"], priority=ctx["priority"])
        if len(nodes_used) == 1:
            METRICS.pred_err.observe(total / max(pred["mean"], 1e-3), model=ctx["model"])
            n["perf"].record_outcome(pred["model_mean"], total, pred["level"])
        SLO.record(True, None, e2e, ctx["priority"])
        REQLOG.write({"id": ctx["rid"], "key": ctx["account"]["name"], "model": ctx["model"],
                      "priority": ctx["priority"], "stream": False, "nodes": nodes_used,
                      "failovers": len(nodes_used) - 1, "status": "ok", "total_s": round(e2e, 3),
                      "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": toks,
                      **pred_fields(pred, n, ctx, cached, toks, timings=extract_timings(data))})
        headers = {"x-served-by": n["name"], "x-request-id": ctx["rid"],
                   "x-predicted-seconds": f"{pred['mean']:.2f}", "x-predicted-p90-seconds": f"{pred['p90']:.2f}"}
        acct = ctx["account"]
        if acct.get("daily_limit"):
            headers["x-tokens-left-today"] = str(max(0, acct["daily_limit"] - used_today(acct["name"])))
        return JSONResponse(data, headers=headers)


@app.post("/v1/chat/completions")
async def chat(request: Request):
    blocked = standby_block()
    if blocked:
        return blocked
    account = caller(request)
    if not account:
        return api_error(401, "Missing or invalid API key. Send 'Authorization: Bearer sk-fleet-...'.",
                         "invalid_api_key")
    body = await request.json()
    model = body.get("model") or DEFAULT_MODEL
    if model not in DEPLOY.items:
        model = DEFAULT_MODEL
    if account.get("models") and model not in account["models"]:
        return api_error(403, f"Key '{account['name']}' may not use model '{model}'.", "model_not_allowed")
    limit = account.get("daily_limit")
    if limit and used_today(account["name"]) >= limit:
        return api_error(429, f"Daily limit of {limit} tokens reached for '{account['name']}'. "
                              "It resets at midnight.", "rate_limit_exceeded")
    priority = (request.headers.get("x-priority") or body.pop("priority", None) or "interactive").lower()
    ctx = {"body": body, "model": model, "account": account,
           "out_tokens": min(int(body.get("max_tokens") or DEFAULT_OUT_TOKENS), 4096),
           "prompt_tokens": prompt_tokens_of(body.get("messages", [])),
           "chain": message_chain_hashes(body.get("messages", [])),
           "priority": "batch" if priority == "batch" else "interactive",
           "prefer": request.headers.get("x-prefer-node"),
           "rid": request.headers.get("x-request-id") or secrets.token_hex(8)}
    if not rank(dict(ctx, batch_overdue=True)):
        return api_error(503, f"No available machine for '{model}' right now.", "no_capacity",
                         {"x-request-id": ctx["rid"]})
    if body.get("stream"):
        return StreamingResponse(stream_answer(ctx), media_type="text/event-stream",
                                 headers={"x-request-id": ctx["rid"]})
    return await answer_json(ctx)


@app.get("/v1/models")
async def models(request: Request):
    blocked = standby_block()
    if blocked:
        return blocked
    acct, err = require(request, "user")
    if err:
        return err
    names = [d["name"] for d in DEPLOY.ordered()]
    if acct.get("models"):
        names = [m for m in names if m in acct["models"]]
    return {"object": "list", "data": [{"id": m, "object": "model"} for m in names]}


@app.post("/v1/predict")
async def predict(request: Request):
    """What would the scheduler do with this request? (no model is run)"""
    acct, err = require(request, "user")
    if err:
        return err
    body = await request.json()
    model = body.get("model") or DEFAULT_MODEL
    ctx = {"model": model if model in DEPLOY.items else DEFAULT_MODEL,
           "out_tokens": int(body.get("max_tokens") or DEFAULT_OUT_TOKENS),
           "prompt_tokens": prompt_tokens_of(body.get("messages", [])),
           "chain": message_chain_hashes(body.get("messages", [])), "priority": body.get("priority", "interactive"),
           "prefer": None}
    return {"candidates": [{"node": n["name"], "score": round(s, 3), "cached_tokens": c,
                            **{k: round(v, 3) for k, v in p.items()}} for s, n, p, c in rank(ctx)]}


# ---------------------------------------------------------------------------
# 7. Agents: heartbeat, pairing, discovery info
# ---------------------------------------------------------------------------
def clean_name(name):
    keep = "".join(c if c.isalnum() or c in "-_" else "-" for c in (name or "").lower())
    return keep.strip("-")[:32] or "machine"


def expire_pending():
    for rid in [r for r, p in PENDING.items() if time.time() - p["created"] > 600]:
        PENDING.pop(rid)


def approve_machine(name, role):
    token = "mt-" + secrets.token_urlsafe(24)
    data = read_keys_file()
    data.setdefault("machines", {})[name] = {"hash": key_hash(token), "role": role,
                                            "approved": time.strftime("%Y-%m-%d %H:%M")}
    write_json(KEYS_FILE, data)
    return token


@app.post("/agent/heartbeat")
async def heartbeat(request: Request):
    blocked = standby_block()
    if blocked:
        return blocked
    hb = await request.json()
    machine = hb.get("machine")
    if not machine:
        return api_error(400, "machine name missing", "bad_request")
    allowed, rec = agent_allowed(request, machine)
    if not allowed:
        return api_error(401, "This machine is not (or no longer) approved, or the agent token is wrong.",
                         "invalid_agent_token")
    reply_extra = {}
    if rec:
        hb["role"] = rec.get("role", hb.get("role", "bonus"))
        if rec.get("rotate"):                         # admin asked to rotate this machine's token
            data = read_keys_file()
            r = data["machines"][machine]
            new = "mt-" + secrets.token_urlsafe(24)
            r.update(prev_hash=r["hash"], prev_until=time.time() + 600, hash=key_hash(new), rotate=False,
                     rotated=time.strftime("%Y-%m-%d %H:%M"))
            write_json(KEYS_FILE, data)
            reply_extra["new_token"] = new
            log(f"[{machine}] machine token rotated")
    owner_active = not bool(hb.get("available"))
    old = MACHINES.get(machine)
    first = old is None
    if old and not old["owner_active"] and owner_active and old["role"] == "bonus":
        OWNERS.setdefault(machine, OwnerModel()).add_session(old.get("idle_s") or 0)
    MACHINES[machine] = m = {
        "name": machine, "ip": request.client.host, "role": hb.get("role", "bonus"),
        "ram_total_gb": hb.get("ram_total_gb"), "ram_free_gb": hb.get("ram_free_gb"),
        "mem_pressure": hb.get("mem_pressure"), "budget_gb": float(hb.get("budget_gb") or 0),
        "accel": hb.get("accel") or {"type": "cpu"}, "cpu_cores": hb.get("cpu_cores"),
        "labels": hb.get("labels") or [], "idle_s": hb.get("idle_s"),
        "llama_found": bool(hb.get("llama_found", True)), "running": hb.get("running") or [],
        "secret": hb.get("secret"), "owner_active": owner_active, "reason": hb.get("reason"),
        "thermal": hb.get("thermal"), "last_seen": time.time(), "version": str(hb.get("version", "?"))[:20],
    }
    if old and old.get("version") != m["version"]:
        log(f"[{machine}] agent version {old.get('version')} -> {m['version']}")
    if first:
        a = m["accel"]
        log(f"[{machine}] agent joined ({m['role']}, {a.get('type')} {a.get('name', '')}, "
            f"{m['ram_total_gb']} GB RAM, {m['budget_gb']} GB for models) from {m['ip']}")
    make_placement()
    sync_nodes(m)
    for n in NODES:
        if n["machine"] == machine:
            n.update(owner_active=owner_active, agent_seen=time.time(), agent_reason=hb.get("reason"),
                     thermal=hb.get("thermal"))
    if old and old["owner_active"] != owner_active:
        log(f"[{machine}] {'owner is BACK' if owner_active else 'owner away'} ({hb.get('reason')})")
    if time.time() - START_TIME < PLACEMENT_WARMUP_S:     # just started: keep what runs, change nothing
        desired = [{"model": r["model"], "hf": DEPLOY.items[r["model"]]["hf"], "ctx": DEPLOY.items[r["model"]]["ctx"],
                    "ngl": r.get("ngl", 0)} for r in m["running"] if r.get("model") in DEPLOY.items]
    else:
        desired = [{"model": a["name"], "hf": DEPLOY.items[a["name"]]["hf"],
                    "ctx": DEPLOY.items[a["name"]]["ctx"], "ngl": a["ngl"]}
                   for a in PLACEMENT["plan"].get(machine, [])]
    return {"ok": True, "desired": desired, "role": m["role"], "epoch": ha_epoch(), **reply_extra}


@app.get("/fleet-info")
async def fleet_info():
    return {"fleet": "private-ai-fleet", "port": PORT, "scheme": SCHEME, "active": is_active(), "epoch": ha_epoch()}


@app.post("/agent/pair-request")
async def pair_request(request: Request):
    blocked = standby_block()
    if blocked:
        return blocked
    expire_pending()
    if len(PENDING) >= 20:
        return api_error(429, "Too many machines waiting for approval.", "too_many_pending")
    hb = await request.json()
    name, rid, code = clean_name(hb.get("machine")), secrets.token_urlsafe(24), f"{secrets.randbelow(10000):04d}"
    PENDING[rid] = {"id": secrets.token_hex(4), "machine": name, "ip": request.client.host,
                    "os": str(hb.get("os", "?"))[:40], "ram_total_gb": hb.get("ram_total_gb"),
                    "accel": (hb.get("accel") or {}).get("type"), "llama_found": bool(hb.get("llama_found")),
                    "code": code, "created": time.time(), "status": "pending", "token": None, "role": None}
    log(f"[{name}] asks to JOIN from {request.client.host} (code {code}): approve it on the dashboard")
    return {"request_id": rid, "code": code, "machine": name}


@app.get("/agent/pair-status/{rid}")
async def pair_status(rid: str):
    expire_pending()
    p = PENDING.get(rid)
    if not p:
        return JSONResponse({"status": "unknown"}, status_code=404)
    if p["status"] == "approved":
        PENDING.pop(rid)
        return {"status": "approved", "token": p["token"], "machine": p["machine"], "role": p["role"]}
    if p["status"] == "rejected":
        PENDING.pop(rid)
    return {"status": p["status"]}


# ---------------------------------------------------------------------------
# 7b. Fleet Helper: machines announce themselves; the admin invites; the user says yes
# ---------------------------------------------------------------------------
DEVICES = {}                  # helper id -> what the helper reported, plus any invite
INVITE_TTL_S = 600
ARP = {"at": 0.0, "rows": []}


def device_view(d):
    known = read_keys_file().get("machines", {})
    online = time.time() - d["last_seen"] < 15
    inv = d.get("invite") or {}
    if inv.get("status") == "sent" and time.time() - inv["at"] > INVITE_TTL_S:
        inv["status"] = "expired"
    joined = d["machine"] in known and inv.get("status") == "accepted"   # a helper that still announces is not paired
    if not joined and inv.get("status") == "accepted":   # removed by the admin since: invite again
        d["invite"], inv = None, {}
    state = "joined" if joined else (inv.get("status") or "available")
    if joined:                                     # a joined machine reports as an agent instead
        m = MACHINES.get(d["machine"])
        online = bool(m and time.time() - m["last_seen"] < AGENT_STALE_S)
    return {"id": d["id"], "machine": d["machine"], "user": d["user"], "ip": d["ip"], "os": d["os"],
            "ram_total_gb": d["ram_total_gb"], "accel": d["accel"], "llama_found": d["llama_found"],
            "online": online, "state": state, "invited_role": inv.get("role"),
            "seen_s_ago": round(time.time() - d["last_seen"])}


def arp_neighbours():
    """Other devices this computer has talked to on the network (no helper installed)."""
    if time.time() - ARP["at"] < 60:
        return ARP["rows"]
    ARP["at"] = time.time()                        # one scan at a time; others reuse the last list
    rows = []
    try:
        # Nudge every address on this /24 network with one tiny UDP packet. The operating system
        # must look up each device's hardware address first, which fills the ARP table with every
        # device that is switched on (phones included), even ones that ignore ping.
        base = lan_ip().rsplit(".", 1)[0]
        if not base.startswith("127."):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for i in range(1, 255):
                try:
                    s.sendto(b"", (f"{base}.{i}", 9))
                except OSError:
                    pass
            s.close()
            time.sleep(1.5)
        out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.replace("(", " ").replace(")", " ").split()
            ip = next((p for p in parts if p.count(".") == 3 and all(x.isdigit() for x in p.split("."))), None)
            if not ip or ip.endswith(".255") or ip.startswith(("224.", "239.", "255.")) or ip == lan_ip():
                continue
            if "incomplete" in line or "(incomplete)" in line or "ff:ff:ff:ff:ff:ff" in line.lower():
                continue                               # nobody answered at that address
            name = parts[0] if parts and parts[0] not in ("?", ip) and not parts[0][0].isdigit() else ""
            rows.append({"ip": ip, "name": name})
    except Exception:
        pass
    ARP.update(at=time.time(), rows=rows)
    return rows


def helper_auth(body):
    """(device or None, error). A helper proves it is the same helper with the secret it chose
    the first time it announced itself (trust on first use)."""
    hid, sec = str(body.get("helper_id", ""))[:64], str(body.get("secret", ""))
    if len(hid) < 8 or len(sec) < 16:
        return None, api_error(400, "helper_id and secret are required", "bad_request")
    d = DEVICES.get(hid)
    if d and not secrets.compare_digest(d["secret_hash"], key_hash(sec)):
        return None, api_error(403, "This helper id belongs to another device.", "forbidden")
    return d, None


@app.post("/helper/announce")
async def helper_announce(request: Request):
    blocked = standby_block()
    if blocked:
        return blocked
    body = await request.json()
    d, err = helper_auth(body)
    if err:
        return err
    if d is None:
        if len(DEVICES) >= 500:                    # forget the device silent for longest
            DEVICES.pop(min(DEVICES.values(), key=lambda x: x["last_seen"])["id"])
        d = DEVICES[body["helper_id"]] = {"id": body["helper_id"], "secret_hash": key_hash(body["secret"]),
                                          "invite": None, "first_seen": time.time()}
        log(f"[{clean_name(body.get('machine'))}] Fleet Helper is on the network ({request.client.host}); "
            f"invite it from the dashboard")
    d.update(machine=clean_name(body.get("machine")), user=str(body.get("user", ""))[:40],
             ip=request.client.host, os=str(body.get("os", "?"))[:40], ram_total_gb=body.get("ram_total_gb"),
             accel=(body.get("accel") or {}).get("type", "cpu"), llama_found=bool(body.get("llama_found")),
             last_seen=time.time())
    inv = d.get("invite")
    if inv and inv["status"] == "sent" and time.time() - inv["at"] < INVITE_TTL_S:
        return {"invite": {"id": inv["id"], "from": inv["from"], "role": inv["role"], "message": inv["message"]}}
    return {}


@app.post("/helper/answer")
async def helper_answer(request: Request):
    blocked = standby_block()
    if blocked:
        return blocked
    body = await request.json()
    d, err = helper_auth(body)
    if err:
        return err
    inv = (d or {}).get("invite")
    if not inv or inv["id"] != body.get("invite_id") or inv["status"] != "sent":
        return api_error(404, "That invitation is no longer open.", "not_found")
    if body.get("answer") == "allow":
        token = approve_machine(d["machine"], inv["role"])
        inv.update(status="accepted", answered=time.time())
        rep = await replicated(WAL.seq)          # the approval must survive a failover
        log(f"[{d['machine']}] the user ACCEPTED the invitation: joined as {inv['role']}")
        return {"status": "approved", "machine": d["machine"], "token": token, "role": inv["role"],
                "replicated": rep}
    inv.update(status="declined", answered=time.time())
    log(f"[{d['machine']}] the user said NOT NOW to the invitation")
    return {"status": "declined"}


@app.get("/admin/devices")
async def admin_devices(request: Request):
    _, err = require(request, "viewer")
    if err:
        return err
    devs = sorted((device_view(d) for d in DEVICES.values()), key=lambda x: (not x["online"], x["machine"]))
    helper_ips = {d["ip"] for d in DEVICES.values()} | {m.get("ip") for m in MACHINES.values()}
    others = [r for r in await asyncio.to_thread(arp_neighbours) if r["ip"] not in helper_ips]
    return {"devices": devs, "other_devices": others}


@app.post("/admin/devices/{hid}/{action}")
async def admin_device_action(hid: str, action: str, request: Request):
    acct, err = require(request, "admin")
    if err:
        return err
    d = DEVICES.get(hid)
    if not d:
        return api_error(404, "No such device.", "not_found")
    if action == "invite":
        body = await request.json() if (await request.body()) else {}
        role = body.get("role", "bonus")
        if role not in ("bonus", "backbone"):
            return api_error(400, "role must be bonus or backbone", "bad_request")
        who = str(body.get("from") or os.environ.get("FLEET_ORG_NAME") or "Your IT team")[:40]
        if role == "bonus":
            msg = (f"{who} would like to add this computer to the company's private AI service. "
                   "It only runs AI while you are away from the computer and stops the moment you return. "
                   "Nothing leaves the office network.")
        else:
            msg = (f"{who} would like to add this computer to the company's private AI service. "
                   "It will run AI models all the time (a dedicated machine). Nothing leaves the office network.")
        d["invite"] = {"id": secrets.token_urlsafe(12), "role": role, "from": who, "message": msg,
                       "status": "sent", "at": time.time()}
        log(f"[{d['machine']}] invitation sent ({role}); waiting for the user to answer on that computer")
    elif action == "cancel":
        if d.get("invite") and d["invite"]["status"] == "sent":
            d["invite"]["status"] = "cancelled"
    else:
        return api_error(400, "action must be invite or cancel", "bad_request")
    return {"ok": True, "device": device_view(d)}


# ---------------------------------------------------------------------------
# 7c. People and keys from the portal; access requests from devices on the Wi-Fi
# ---------------------------------------------------------------------------
ACCESS = {}                   # request secret -> access request from a phone or laptop browser
ROLES = ("user", "viewer", "operator", "admin")


def live_key(data, name):
    return next((k for k in data["keys"] if k["name"] == name and not k.get("revoked")), None)


def admins_left(data, without=None):
    return sum(1 for k in data["keys"] if not k.get("revoked") and key_role(k) == "admin" and k["name"] != without)


def unique_key_name(base):
    data, base = read_keys_file(), clean_name(base)
    name, i = base, 2
    while live_key(data, name):
        name, i = f"{base}-{i}", i + 1
    return name


def limit_of(body):
    v = body.get("daily_limit")
    try:
        v = int(v) if v not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        v = None
    return v if v and v > 0 else None


@app.get("/admin/keys")
async def admin_keys(request: Request):
    _, err = require(request, "admin")
    if err:
        return err
    out = []
    for k in read_keys_file()["keys"]:
        if k.get("revoked"):
            continue
        u = USAGE.get(today(), {}).get(k["name"], {"tokens": 0, "requests": 0})
        out.append({"name": k["name"], "team": k.get("team"), "role": key_role(k), "prefix": k.get("prefix"),
                    "daily_limit": k.get("daily_limit"), "created": k.get("created"), "rotated": k.get("rotated"),
                    "via": k.get("via"), "tokens_today": u["tokens"], "requests_today": u["requests"]})
    return out


@app.post("/admin/keys")
async def admin_create_key(request: Request):
    _, err = require(request, "admin")
    if err:
        return err
    body = await request.json()
    role = body.get("role", "user")
    if role not in ROLES:
        return api_error(400, f"role must be one of {', '.join(ROLES)}", "bad_request")
    if not clean_name(body.get("name")) or not body.get("name"):
        return api_error(400, "give the key a name (a person or an app)", "bad_request")
    name = unique_key_name(body["name"])
    key = create_key(name, str(body.get("team") or name)[:40], limit_of(body), role)
    log(f"key '{name}' created from the portal ({role})")
    return key_card(name, role, key)


@app.post("/admin/keys/{name}/{action}")
async def admin_key_action(name: str, action: str, request: Request):
    acct, err = require(request, "admin")
    if err:
        return err
    body = await request.json() if (await request.body()) else {}
    data = read_keys_file()
    k = live_key(data, name)
    if not k:
        return api_error(404, f"No active key named '{name}'.", "not_found")
    if action in ("revoke", "role") and key_role(k) == "admin" and admins_left(data, name) == 0 \
            and (action == "revoke" or body.get("role") != "admin"):
        return api_error(400, "This is the last admin key: make another admin first.", "last_admin")
    if action == "revoke":
        k["revoked"] = time.strftime("%Y-%m-%d %H:%M")
        write_json(KEYS_FILE, data)
        log(f"key '{name}' revoked from the portal")
        return {"ok": True}
    if action == "role":
        role = body.get("role")
        if role not in ROLES:
            return api_error(400, f"role must be one of {', '.join(ROLES)}", "bad_request")
        k.update(role=role, admin=role == "admin")
        write_json(KEYS_FILE, data)
        log(f"key '{name}' is now {role}")
        return {"ok": True}
    if action == "limit":
        k["daily_limit"] = limit_of(body)
        write_json(KEYS_FILE, data)
        return {"ok": True}
    if action == "rotate":
        return {**key_card(name, key_role(k), rotate_key(name)), "grace_hours": KEY_GRACE_S / 3600}
    return api_error(400, "action must be revoke, role, limit or rotate", "bad_request")


def expire_access():
    for rid in [r for r, a in ACCESS.items() if time.time() - a["created"] > 900]:
        ACCESS.pop(rid)


def device_label(ua):
    ua = ua or ""
    kind = next((n for t, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android phone"),
                                ("Macintosh", "Mac"), ("Windows", "Windows PC"), ("Linux", "Linux")) if t in ua), "device")
    app_ = next((n for t, n in (("Edg/", "Edge"), ("Chrome/", "Chrome"), ("Firefox/", "Firefox"),
                                ("Safari/", "Safari")) if t in ua), "browser")
    return f"{kind}, {app_}"


@app.post("/access/request")
async def access_request(request: Request):
    blocked = standby_block()
    if blocked:
        return blocked
    expire_access()
    if sum(1 for a in ACCESS.values() if a["status"] == "pending") >= 30:
        return api_error(429, "Too many access requests waiting. Try again later.", "too_many_pending")
    body = await request.json()
    person = " ".join(str(body.get("name", "")).split())[:40]
    if not person:
        return api_error(400, "Please type your name.", "bad_request")
    rid, code = secrets.token_urlsafe(24), f"{secrets.randbelow(10000):04d}"
    ACCESS[rid] = {"id": secrets.token_hex(4), "person": person, "ip": request.client.host,
                   "device": device_label(request.headers.get("user-agent")), "code": code,
                   "created": time.time(), "status": "pending", "key": None, "role": None}
    log(f"{person} asks for ACCESS from a {ACCESS[rid]['device']} ({request.client.host}), code {code}")
    return {"request_id": rid, "code": code}


@app.get("/access/status/{rid}")
async def access_status(rid: str):
    expire_access()
    a = ACCESS.get(rid)
    if not a:
        return JSONResponse({"status": "unknown"}, status_code=404)
    if a["status"] == "approved":
        ACCESS.pop(rid)                            # the key is handed over exactly once
        return {"status": "approved", "key": a["key"], "role": a["role"], "name": a["name"]}
    if a["status"] == "rejected":
        ACCESS.pop(rid)
    return {"status": a["status"]}


@app.get("/admin/access-requests")
async def admin_access_requests(request: Request):
    _, err = require(request, "admin")
    if err:
        return err
    expire_access()
    return [{k: a[k] for k in ("id", "person", "ip", "device", "code")}
            for a in ACCESS.values() if a["status"] == "pending"]


@app.post("/admin/access/{aid}/{action}")
async def admin_access(aid: str, action: str, request: Request):
    _, err = require(request, "admin")
    if err:
        return err
    a = next((a for a in ACCESS.values() if a["id"] == aid and a["status"] == "pending"), None)
    if not a:
        return api_error(404, "That request expired or was already handled.", "not_found")
    if action == "approve":
        body = await request.json() if (await request.body()) else {}
        role = body.get("role", "user")
        if role not in ROLES:
            return api_error(400, f"role must be one of {', '.join(ROLES)}", "bad_request")
        name = unique_key_name(a["person"])
        key = create_key(name, a["person"], limit_of(body), role)
        data = read_keys_file()
        live_key(data, name)["via"] = a["device"]
        write_json(KEYS_FILE, data)
        a.update(status="approved", key=key, role=role, name=name)
        log(f"ACCESS approved for {a['person']} ({role}); the key went straight to their {a['device']}")
    elif action == "reject":
        a["status"] = "rejected"
        log(f"access request from {a['person']} rejected")
    else:
        return api_error(400, "action must be approve or reject", "bad_request")
    return {"ok": True, "replicated": await replicated(WAL.seq)}


# ---------------------------------------------------------------------------
# 7d. The Wi-Fi network, the join page, helper downloads, first-run setup in the browser
# ---------------------------------------------------------------------------
SETUP = {}                    # one-time link that shows the first admin key in the browser
SETUP_LINK_FILE = "setup_link.txt"
# Secrets are printed only to a real terminal window, never into a service's log file.
SHOW_SECRETS = bool(os.environ.get("FLEET_PRINT_SECRETS")) or bool(sys.stdout and sys.stdout.isatty())


def public_url():
    return f"{SCHEME}://{lan_ip()}:{PORT}"


def chat_link(key):
    return f"{public_url()}/chat#k={key}"


def key_card(name, role, key):
    from fleet_qr import qr_svg
    url = chat_link(key)
    return {"name": name, "role": role, "key": key, "chat_url": url, "qr_svg": qr_svg(url, scale=5)}


@app.get("/admin/network")
async def admin_network(request: Request):
    _, err = require(request, "viewer")
    if err:
        return err
    import fleet_net
    st = fleet_net.STATE
    # A scan knocks on ports of every address in the subnet, which company networks may treat as an
    # attack. So: never automatic, only when an ADMIN asks (refresh=1), and FLEET_NETWORK_SCAN=0 turns
    # it off. Viewers see the last result.
    if request.query_params.get("refresh") and not st["running"]:
        if os.environ.get("FLEET_NETWORK_SCAN", "1") == "0":
            return api_error(403, "Network scanning is turned off on this router (FLEET_NETWORK_SCAN=0).", "disabled")
        acct, err2 = require(request, "admin")
        if err2:
            return err2
        log(f"network scan of the local subnet started by '{acct['name']}'")
        asyncio.create_task(fleet_net.scan_in_background())
    helper_ip = {d["ip"]: d for d in DEVICES.values()}
    fleet_ip = {m.get("ip"): k for k, m in MACHINES.items() if time.time() - m["last_seen"] < AGENT_STALE_S}
    hosts = []
    for h in st["hosts"]:
        h = dict(h)
        if h["ip"] in fleet_ip:
            h.update(kind=f"In the fleet: {fleet_ip[h['ip']]}", can_join="in", action=None,
                     reason="Already serving AI models for the fleet.")
        elif h["ip"] in helper_ip:
            h.update(kind=f"Fleet Helper: {helper_ip[h['ip']]['machine']}", can_join="invite", action=None,
                     reason="Fleet Helper is installed: invite it from the list above.")
        hosts.append(h)
    return {"scanning": st["running"], "scanned_s_ago": round(time.time() - st["at"]) if st["at"] else None,
            "subnet": st["subnet"], "took_s": st["took_s"], "hosts": hosts, "join_url": public_url() + "/join"}


@app.get("/join")
async def join_page():
    from fleet_pages import JOIN_PAGE
    return HTMLResponse(JOIN_PAGE)


@app.get("/join/helper-{kind}.zip")
async def helper_zip(kind: str):
    """Fleet Helper for a Mac or a Windows PC, already pointing at this router."""
    import io
    import zipfile
    if kind not in ("mac", "windows"):
        return api_error(404, "Use helper-mac.zip or helper-windows.zip.", "not_found")
    files = ["agent.py"] + (["Join Fleet.command", "Install Fleet Helper.command", "Uninstall Fleet Helper.command"]
                            if kind == "mac" else ["Join Fleet.bat", "Install Fleet Helper.bat", "Uninstall Fleet Helper.bat"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            info = zipfile.ZipInfo(f"Fleet Helper/{f}", date_time=time.localtime()[:6])
            info.external_attr = (0o755 if f.endswith(".command") else 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            with open(os.path.join(HERE, f), "rb") as src:
                z.writestr(info, src.read())
        z.writestr("Fleet Helper/router.txt", public_url() + "\n")
        from fleet_tls import CA_CERT
        if os.path.exists(CA_CERT):     # trusted only as far as this download was: see README "trust"
            z.writestr("Fleet Helper/fleet_ca.pem", open(CA_CERT).read())
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="Fleet-Helper-{kind}.zip"'})


def local_only(request: Request):
    return request.client.host in ("127.0.0.1", "::1", "localhost")


@app.get("/setup")
async def setup_page(request: Request):
    from fleet_pages import SETUP_PAGE
    return HTMLResponse(SETUP_PAGE)


@app.post("/setup/claim")
async def setup_claim(request: Request):
    body = await request.json()
    if not local_only(request):
        return api_error(403, "Open the setup link on the router computer itself.", "forbidden")
    if not SETUP or not secrets.compare_digest(str(body.get("token", "")), SETUP["token"]):
        return api_error(404, "This setup link was already used. The admin key is shown only once.", "used")
    key = SETUP.pop("key")
    SETUP.clear()
    try:
        os.remove(SETUP_LINK_FILE)
    except OSError:
        pass
    log("first-run setup: the admin key was shown in the browser")
    return {"key": key, "public_url": public_url()}


# ---------------------------------------------------------------------------
# 8. Admin and operator API
# ---------------------------------------------------------------------------
@app.get("/admin/pending")
async def admin_pending(request: Request):
    _, err = require(request, "admin")
    if err:
        return err
    expire_pending()
    known = set(read_keys_file().get("machines", {})) | set(MACHINES)
    return [{k: p[k] for k in ("id", "machine", "ip", "os", "ram_total_gb", "llama_found", "code", "accel")}
            | {"replaces": p["machine"] in known} for p in PENDING.values() if p["status"] == "pending"]


@app.post("/admin/pair/{pid}/{action}")
async def admin_pair(pid: str, action: str, request: Request):
    _, err = require(request, "admin")
    if err:
        return err
    p = next((p for p in PENDING.values() if p["id"] == pid and p["status"] == "pending"), None)
    if not p:
        return api_error(404, "That request expired or was already handled.", "not_found")
    if action == "approve":
        body = await request.json() if (await request.body()) else {}
        role = body.get("role", "bonus")
        if role not in ("bonus", "backbone"):
            return api_error(400, "role must be bonus or backbone", "bad_request")
        p.update(status="approved", role=role, token=approve_machine(p["machine"], role))
        rep = await replicated(WAL.seq)
        log(f"[{p['machine']}] APPROVED as {role}{'' if rep else ' (standby has not confirmed it yet)'}")
        return {"ok": True, "replicated": rep}
    elif action == "reject":
        p["status"] = "rejected"
        log(f"[{p['machine']}] join request rejected")
    else:
        return api_error(400, "action must be approve or reject", "bad_request")
    return {"ok": True}


@app.post("/admin/machine/{name}/{action}")
async def admin_machine(name: str, action: str, request: Request):
    _, err = require(request, "operator")
    if err:
        return err
    data = read_keys_file()
    dr = set(data.get("drained", []))
    if action == "drain":
        dr.add(name)
        log(f"[{name}] DRAINING: no new requests; its models move elsewhere")
    elif action == "undrain":
        dr.discard(name)
        log(f"[{name}] back in service")
    elif action == "remove":
        if ROLE_RANK[key_role(caller(request))] < ROLE_RANK["admin"]:
            return api_error(403, "Removing a machine needs the admin role.", "forbidden")
        data.get("machines", {}).pop(name, None)
        dr.discard(name)
        log(f"[{name}] REMOVED from the fleet: it stops its models and offers itself for an invitation again")
    elif action in ("bonus", "backbone"):
        if name not in data.get("machines", {}):
            return api_error(404, "Only approved machines have a role set by the router.", "not_found")
        data["machines"][name]["role"] = action
    else:
        return api_error(400, "action must be drain, undrain, bonus or backbone", "bad_request")
    data["drained"] = sorted(dr)
    write_json(KEYS_FILE, data)
    return {"ok": True}


@app.post("/admin/inject-failure/{name}")
async def inject_failure(name: str, request: Request):
    _, err = require(request, "admin")
    if err:
        return err
    if not node_by_name(name):
        return api_error(404, f"unknown node '{name}'", "not_found")
    after = int(request.query_params.get("after", "15"))
    INJECT_FAIL[name] = after
    log(f"{name:<14} will CRASH after {after} streamed chunks of its next answer (test; a chunk is "
        f"usually one token; tests/test_recovery.py reports the real token position)")
    return {"ok": True}


@app.post("/admin/tokenize")
async def tokenize(request: Request):
    """Count real tokens with the model server's own tokenizer (llama-server /tokenize)."""
    _, err = require(request, "operator")
    if err:
        return err
    b = await request.json()
    n = next((n for n in NODES if n["model"] == b.get("model") and n["healthy"]), None)
    if not n:
        return api_error(503, "no healthy copy of that model to tokenize with", "no_capacity")
    r = await client.post(n["url"] + "/tokenize", json={"content": b.get("text", "")}, headers=node_headers(n),
                          timeout=10)
    if r.status_code != 200:
        return api_error(502, f"tokenizer on {n['name']} answered HTTP {r.status_code}", "upstream")
    return {"tokens": len(r.json().get("tokens", [])), "node": n["name"]}


@app.get("/admin/calibration")
async def admin_calibration(request: Request):
    """How accurate the scheduler's predictions were on the logged traffic (held-out by construction)."""
    _, err = require(request, "viewer")
    if err:
        return err
    recs = []
    try:
        with open(REQUEST_LOG) as f:
            for line in f.readlines()[-20000:]:
                try:
                    recs.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return calibration_report(recs)


@app.get("/admin/deployments")
async def get_deployments(request: Request):
    _, err = require(request, "viewer")
    if err:
        return err
    out = []
    for d in DEPLOY.ordered():
        copies = [n for n in NODES if n["model"] == d["name"]]
        out.append({"name": d["name"], "min": d["replicas"]["min"], "max": d["replicas"]["max"],
                    "desired": d["desired"], "running": sum(1 for n in copies if n["healthy"]),
                    "mem_gb": d["mem_gb"], "roles": d["roles"], "labels": d["labels"], "priority": d["priority"],
                    "about": d.get("about", "")})
    return out


@app.put("/admin/deployments")
async def put_deployments(request: Request):
    _, err = require(request, "admin")
    if err:
        return err
    from fleet_deploy import validate
    data = await request.json()
    errs = validate(data)
    if errs:
        return api_error(400, "; ".join(errs), "invalid_deployments")
    DEPLOY.save(data)
    DEPLOY.reload(force=True)
    return {"ok": True}


@app.get("/admin/slo")
async def admin_slo(request: Request):
    _, err = require(request, "viewer")
    if err:
        return err
    return SLO.report()


@app.get("/admin/requests")
async def admin_requests(request: Request):
    _, err = require(request, "viewer")
    if err:
        return err
    return list(REQLOG.recent)[:100]


# ---------------------------------------------------------------------------
# 9. Status, metrics, probes, standby pair
# ---------------------------------------------------------------------------
def status(n):
    if n["agent_seen"] is not None and time.time() - n["agent_seen"] > AGENT_STALE_S:
        return "agent silent"
    if n["machine"] in drained():
        return "draining"
    if not n["healthy"]:
        return "breaker open" if time.time() < n["breaker_until"] else (
            "starting" if n["managed"] and n["failures"] == 0 else "down")
    if not available(n):
        return "owner active"
    return "serving" if n["inflight"] > 0 else "ready"


@app.get("/fleet")
async def fleet(request: Request):
    _, err = require(request, "viewer")
    if err:
        return err
    out = []
    for n in NODES:
        p = n["perf"]
        curve = {str(k): round(1 / v.mean, 1) for k, v in sorted(p.tpot.items()) if v.mean}
        pred = p.predict(prompt_tokens=200, cached_tokens=0, out_tokens=100, queue_ahead=0, slots=SLOTS_PER_NODE,
                         machine_level=machine_inflight(n["machine"]) + 1, slow_factor=slow_factor(n))
        out.append({"name": n["name"], "machine": n["machine"], "model": n["model"], "accel": n["accel"],
                    "status": status(n), "inflight": n["inflight"], "slots": SLOTS_PER_NODE,
                    "speed_curve": curve, "prefill_tps": round(p.prefill_tps()),
                    "prefill_measured": p.prefill.n > 0, "health": p.health(),
                    "throttled": (p.health() or 1) < 0.7, "cache_hit": round(p.cache_hits.mean or 0, 2),
                    "est_100_tokens_s": round(pred["mean"], 1), "est_100_tokens_p90_s": round(pred["p90"], 1),
                    "served": n["served"], "failures": n["failures"],
                    "breaker": "open" if time.time() < n["breaker_until"] else "closed",
                    "agent": n["agent_reason"], "thermal": n["thermal"]})
    return out


@app.get("/events")
async def events(request: Request):
    _, err = require(request, "viewer")
    if err:
        return err
    return list(EVENTS)


@app.get("/machines")
async def machines(request: Request):
    _, err = require(request, "viewer")
    if err:
        return err
    make_placement()
    now, dr = time.time(), drained()
    out = []
    for k, m in sorted(MACHINES.items()):
        plan = PLACEMENT["plan"].get(k, [])
        out.append({"name": k, "role": m["role"], "ip": m["ip"], "accel": m["accel"], "version": m.get("version"),
                    "ram_total_gb": m["ram_total_gb"], "ram_free_gb": m["ram_free_gb"],
                    "mem_pressure": m["mem_pressure"], "budget_gb": m["budget_gb"],
                    "planned_gb": round(sum(a["mem_gb"] for a in plan), 1),
                    "planned": [a["name"] for a in plan], "pools": {a["name"]: a["pool"] for a in plan},
                    "running": [r["model"] for r in m["running"]], "labels": m["labels"],
                    "online": now - m["last_seen"] < AGENT_STALE_S, "llama_found": m["llama_found"],
                    "drained": k in dr, "owner": m["reason"],
                    "owner_return_10min": round(owner_risk(k, 600), 2) if m["role"] == "bonus" else None})
    return {"machines": out, "unplaced": PLACEMENT["unplaced"]}


@app.get("/usage")
async def usage(request: Request):
    acct, err = require(request, "user")
    if err:
        return err
    admin = ROLE_RANK[key_role(acct)] >= ROLE_RANK["admin"]
    rows = []
    for k in {k["name"]: k for k in active_keys().values()}.values():
        if not admin and k["name"] != acct["name"]:
            continue
        u = USAGE.get(today(), {}).get(k["name"], {"tokens": 0, "requests": 0})
        rows.append({"name": k["name"], "team": k["team"], "requests": u["requests"], "tokens": u["tokens"],
                     "daily_limit": k.get("daily_limit"), "role": key_role(k), "admin": key_role(k) == "admin"})
    return {"date": today(), "you": acct["name"], "role": key_role(acct), "admin": admin,
            "rows": sorted(rows, key=lambda r: -r["tokens"])}


@app.get("/metrics")
async def metrics(request: Request):
    # Authenticated by default: Prometheus sends METRICS_TOKEN as a bearer token, or a person uses a
    # key with the viewer role. METRICS_PUBLIC=1 opts out (only on an isolated monitoring network).
    if os.environ.get("METRICS_PUBLIC") != "1":
        sent = request.headers.get("authorization", "")
        token_ok = bool(METRICS_TOKEN) and secrets.compare_digest(sent.encode(), f"Bearer {METRICS_TOKEN}".encode())
        if not token_ok:
            _, err = require(request, "viewer")
            if err:
                return err
    g = METRICS.gauge
    for n in NODES:
        lb = {"node": n["name"], "machine": n["machine"], "model": n["model"], "accel": n["accel"]}
        g("fleet_node_up", "1 if the node answers its health check").set(1 if n["healthy"] else 0, **lb)
        g("fleet_node_available", "1 if the node may take work").set(1 if available(n) else 0, **lb)
        g("fleet_node_inflight", "Requests running on the node").set(n["inflight"], **lb)
        g("fleet_node_cache_hit_ratio", "Share of prompt tokens served from KV cache").set(
            n["perf"].cache_hits.mean or 0, **lb)
        tp, _ = n["perf"].tpot_at(1)
        g("fleet_node_decode_tokens_per_second", "Learned decode speed at 1 request").set(1 / tp, **lb)
        g("fleet_node_prefill_tokens_per_second", "Learned prefill speed").set(n["perf"].prefill_tps(), **lb)
        g("fleet_node_health_ratio", "Recent speed / best speed").set(n["perf"].health() or 1, **lb)
        g("fleet_node_breaker_open", "1 if the circuit breaker is open").set(
            1 if time.time() < n["breaker_until"] else 0, **lb)
    for k, m in MACHINES.items():
        lb = {"machine": k, "role": m["role"], "accel": (m["accel"] or {}).get("type", "cpu")}
        g("fleet_machine_online", "1 if the agent reported in the last 5 s").set(
            1 if time.time() - m["last_seen"] < AGENT_STALE_S else 0, **lb)
        g("fleet_machine_owner_active", "1 while the owner is using the machine").set(
            1 if m["owner_active"] else 0, **lb)
        g("fleet_machine_memory_pressure", "Used memory / total").set(m.get("mem_pressure") or 0, **lb)
    g("fleet_batch_waiting", "Batch requests held in the router queue").set(BATCH_WAITING["n"])
    for d in DEPLOY.ordered():
        lb = {"deployment": d["name"]}
        g("fleet_deployment_desired_copies", "Copies the autoscaler wants").set(d["desired"], **lb)
        g("fleet_deployment_running_copies", "Healthy copies").set(
            sum(1 for n in NODES if n["model"] == d["name"] and n["healthy"]), **lb)
    rep = SLO.report()
    for key in ("availability", "error_budget_burn_rate", "ttft_p50_s", "ttft_p95_s", "ttft_p99_s",
                "latency_p95_s"):
        if rep.get(key) is not None:
            g(f"fleet_slo_{key}", f"SLO window value: {key}").set(rep[key])
    g("fleet_router_active", "1 if this router is active (not standby)").set(1 if is_active() else 0)
    g("fleet_pending_joins", "Machines waiting for approval").set(
        sum(1 for p in PENDING.values() if p["status"] == "pending"))
    for name, row in USAGE.get(today(), {}).items():
        g("fleet_usage_tokens_today", "Tokens used today per key").set(row["tokens"], key=name)
    return PlainTextResponse(METRICS.render(), media_type="text/plain; version=0.0.4")


@app.get("/healthz")
async def healthz():
    return {"ok": True, "version": ROUTER_VERSION}


@app.get("/readyz")
async def readyz():
    """Control-plane readiness: this router is the active one and can take enrollments, heartbeats
    and admin calls. Deliberately NOT tied to models being up: in Kubernetes the agents enroll
    through this Service, so requiring a running model would deadlock the very first start."""
    ok = is_active()
    return JSONResponse({"ready": ok, "active": ok, "role": "control-plane"}, status_code=200 if ok else 503)


@app.get("/readyz/inference")
async def readyz_inference():
    """Inference readiness: at least one model copy can answer now. Use it for alerts or for a
    separate inference-only Service, not for the router Service's readiness probe."""
    up = sorted({n["model"] for n in NODES if n["healthy"] and available(n)})
    ok = is_active() and bool(up)
    return JSONResponse({"ready": ok, "active": is_active(), "models_ready": up}, status_code=200 if ok else 503)


ha_routes = APIRouter()     # served on the HA port with mutual TLS, or on the main port in plain mode


def ha_ok(request):
    return HA_TOKEN and secrets.compare_digest(request.headers.get("x-ha-token", ""), HA_TOKEN)


@ha_routes.get("/ha/status")
async def ha_status(request: Request):
    if not ha_ok(request):
        return api_error(403, "bad HA token", "forbidden")
    return {"active": is_active(), "epoch": ha_epoch(), "vote_holder": OWN_VOTER.holder,
            "lease_left_s": round(max(0.0, ELECTOR.lease_until - time.time()), 2) if ELECTOR else None}


@ha_routes.post("/ha/vote")
async def ha_vote(request: Request):
    if not ha_ok(request):
        return api_error(403, "bad HA token", "forbidden")
    if ELECTOR and (ELECTOR.isolated or HA_PEER in ELECTOR.blocked):   # test hooks (only the peer asks us)
        return api_error(503, "isolated (test)", "isolated")
    b = await request.json()
    return OWN_VOTER.vote(str(b.get("candidate", ""))[:80], int(b.get("epoch", 0)), bool(b.get("release")))


@ha_routes.post("/ha/test-isolate")
async def ha_test_isolate(request: Request):
    """Test hook (HA_TEST_HOOKS=1 only): behave as if this router lost its network to the others."""
    if not (HA_TEST_HOOKS and ha_ok(request) and ELECTOR):
        return api_error(404, "Not Found", "not_found")
    b = await request.json()
    if "targets" in b:                           # cut chosen links: "peer" and/or "witness"
        urls = {"peer": HA_PEER, "witness": HA_WITNESS}
        ELECTOR.blocked = {urls[t] for t in b["targets"] if t in urls}
        log(f"HA TEST: links cut to {sorted(b['targets']) or 'nothing'}")
    elif b.get("peer_only"):                     # cut only the link to the other router; witness reachable
        ELECTOR.blocked = {HA_PEER} if b.get("on") else set()
        log(f"HA TEST: link to the other router {'CUT' if b.get('on') else 'restored'} (witness still reachable)")
    else:
        ELECTOR.isolated = bool(b.get("on"))
        log(f"HA TEST: network to the other voters {'CUT' if ELECTOR.isolated else 'restored'}")
    return {"isolated": ELECTOR.isolated, "blocked": sorted(ELECTOR.blocked)}


@ha_routes.get("/ha/wal")
async def ha_wal(request: Request):
    """The standby's pull: records after its position (long-poll up to 1 s), or a full snapshot.
    `since` is also its acknowledgement: everything up to it is durable on the standby."""
    if not ha_ok(request):
        return api_error(403, "bad HA token", "forbidden")
    if not is_active():
        return api_error(503, "not the leader", "standby")
    if ELECTOR and (ELECTOR.isolated or HA_PEER in ELECTOR.blocked):    # test hook: link to the peer cut
        return api_error(503, "isolated (test)", "isolated")
    since, sha = int(request.query_params.get("since", 0)), request.query_params.get("sha", "")
    if WAL.since(since, sha) is not None:        # same history up to `since`: that is its acknowledgement
        WAL.standby_acked = max(WAL.standby_acked, since)
    t0 = time.time()
    while time.time() - t0 < 1.0:
        recs = WAL.since(since, sha)
        if recs is None:
            return {"snapshot": WAL.snapshot(), "epoch": ha_epoch()}
        if recs:
            return {"records": recs[:500], "epoch": ha_epoch()}
        await asyncio.sleep(0.05)
    return {"records": [], "epoch": ha_epoch()}


HA_MTLS = bool(HA_PEER) and SCHEME == "https"
ha_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
ha_app.include_router(ha_routes)
if not HA_MTLS:
    app.include_router(ha_routes)          # plain/test mode: same port (allowed only with HA_ALLOW_PLAINTEXT=1)


@app.get("/fleet-ca.pem")
async def fleet_ca():
    """The fleet CA certificate (public). An agent that was given only the CA FINGERPRINT out of band
    downloads this and accepts it only if the fingerprint matches."""
    from fleet_tls import CA_CERT
    if not os.path.exists(CA_CERT):
        return api_error(404, "This router has no fleet CA (run: python router.py tls-setup).", "not_found")
    return PlainTextResponse(open(CA_CERT).read(), media_type="application/x-pem-file")


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return DASHBOARD


@app.get("/chat", response_class=HTMLResponse)
async def chat_page():
    return CHAT_PAGE.replace("__DEFAULT__", DEFAULT_MODEL)


# ---------------------------------------------------------------------------
# 10. Command line: keys, machines, deployments, TLS, services
# ---------------------------------------------------------------------------
def print_secret(title, value):
    print("\n" + "=" * 64 + f"\n  {title}:\n\n    {value}\n")
    print("  Copy it now: only a hash is stored, it cannot be shown again.\n" + "=" * 64 + "\n")


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def run_witness():
    """The third HA voter. Tiny: no models, no keys, only votes. Run it on any third computer
    (a NAS, a Raspberry Pi, a desktop): HA_TOKEN=... python router.py witness"""
    if not HA_TOKEN:
        sys.exit("Set HA_TOKEN (the same secret as on both routers).")
    voter = Voter("witness_state.json")
    w = FastAPI()

    def ok(request):
        return secrets.compare_digest(request.headers.get("x-ha-token", ""), HA_TOKEN)

    @w.post("/ha/vote")
    async def vote(request: Request):
        if not ok(request):
            return api_error(403, "bad HA token", "forbidden")
        b = await request.json()
        before = voter.holder
        r = voter.vote(str(b.get("candidate", ""))[:80], int(b.get("epoch", 0)), bool(b.get("release")))
        if voter.holder != before and voter.holder:
            log(f"witness: vote now held by {voter.holder} (epoch {voter.epoch})")
        return r

    @w.get("/ha/status")
    async def status(request: Request):
        if not ok(request):
            return api_error(403, "bad HA token", "forbidden")
        return {"witness": True, "vote_holder": voter.holder, "epoch": voter.epoch}

    port = int(os.environ.get("WITNESS_PORT", "9001"))
    kw = {}
    if SCHEME == "https":                          # mutual TLS: only fleet-CA certificates may vote
        import ssl as _ssl
        from fleet_tls import CA_CERT
        if not os.path.exists(CA_CERT):
            sys.exit("The witness needs tls/ca.pem, cert.pem and key.pem from: python router.py tls-issue witness")
        kw = {"ssl_certfile": TLS_CERT, "ssl_keyfile": TLS_KEY, "ssl_ca_certs": CA_CERT,
              "ssl_cert_reqs": _ssl.CERT_REQUIRED}
    elif os.environ.get("HA_ALLOW_PLAINTEXT") != "1":
        sys.exit("The witness needs the fleet CA (tls-issue witness) or, for a one-computer test, HA_ALLOW_PLAINTEXT=1.")
    log(f"HA witness listening on {SCHEME}://{lan_ip()}:{port} (epoch {voter.epoch}"
        f"{', mutual TLS' if kw else ''}{', restored vote for ' + str(voter.holder) if voter.restored else ''})")
    uvicorn.run(w, host="0.0.0.0", port=port, log_level="warning", **kw)


def tls_setup():
    """Create the fleet CA (once) and this router's certificate signed by it."""
    import fleet_tls
    created = fleet_tls.ensure_ca()
    ip, host = lan_ip(), socket.gethostname().split(".")[0]
    fleet_tls.issue("router-" + host, ["localhost", "127.0.0.1", ip, host, host + ".local"], "tls")
    fp = fleet_tls.fingerprint(fleet_tls.CA_CERT)
    with open(os.path.join("tls", "fleet_ca_sha256.txt"), "w") as f:
        f.write(fp + "\n")
    print(f"\n{'Created the fleet CA and' if created else 'Using the existing fleet CA;'} issued this router's "
          f"certificate for localhost, {ip} and {host} (valid 825 days).")
    print(f"\n  Fleet CA fingerprint (SHA-256):  {fleet_tls.pretty(fp)}\n  full: {fp}\n")
    print("Give agents the CA out of band, never over the network they will trust it on:")
    print("  put tls/ca.pem next to agent.py as fleet_ca.pem (or tls/fleet_ca_sha256.txt as fleet_ca_sha256.txt)")
    print("  in the install package IT hands out, or set FLEET_CA_SHA256=<full fingerprint> when starting the agent.")
    print("Second router / witness:  python router.py tls-issue NAME --san THEIR-IP   then copy tls-issued/NAME/")
    print("to that computer as its tls/ folder. Keep tls/ca-key.pem on this computer only.\n")


def tls_issue(name, sans):
    import fleet_tls
    if not os.path.exists(fleet_tls.CA_KEY):
        sys.exit("No fleet CA here. Run python router.py tls-setup on the main router first.")
    out = os.path.join("tls-issued", clean_name(name))
    fleet_tls.issue(clean_name(name), list(sans) + ["localhost", "127.0.0.1"], out)
    print(f"Certificate for '{name}' ({', '.join(sans)}) written to {out}/ (cert.pem, key.pem, ca.pem).")
    print(f"Copy that folder to the other computer as its tls/ folder, by USB or another trusted channel. "
          f"key.pem is secret.")


def install_service():
    py, me = sys.executable, os.path.abspath(__file__)
    if sys.platform == "darwin":
        plist = os.path.expanduser("~/Library/LaunchAgents/com.privatefleet.router.plist")
        os.makedirs(os.path.dirname(plist), exist_ok=True)
        with open(plist, "w") as f:
            f.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.privatefleet.router</string>
<key>ProgramArguments</key><array><string>{py}</string><string>{me}</string></array>
<key>WorkingDirectory</key><string>{os.getcwd()}</string>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>StandardOutPath</key><string>{os.getcwd()}/router.out.log</string>
<key>StandardErrorPath</key><string>{os.getcwd()}/router.out.log</string>
</dict></plist>
""")
        subprocess.run(["launchctl", "unload", plist], capture_output=True)
        subprocess.run(["launchctl", "load", "-w", plist], check=True)
        print(f"Router installed as a background service (starts at login). Log: {os.getcwd()}/router.out.log")
        print("Remove with:  python router.py uninstall-service")
    elif sys.platform == "win32":
        subprocess.run(["schtasks", "/Create", "/TN", "PrivateFleetRouter", "/SC", "ONLOGON", "/RL", "LIMITED",
                        "/TR", f'"{py}" "{me}"', "/F"], check=True)
        subprocess.run(["schtasks", "/Run", "/TN", "PrivateFleetRouter"])
        print("Router installed as a scheduled task that starts at logon.")
    else:
        print("On Linux, use systemd or the Kubernetes files in deploy/k8s.")


def uninstall_service():
    if sys.platform == "darwin":
        plist = os.path.expanduser("~/Library/LaunchAgents/com.privatefleet.router.plist")
        subprocess.run(["launchctl", "unload", "-w", plist], capture_output=True)
        if os.path.exists(plist):
            os.remove(plist)
    elif sys.platform == "win32":
        subprocess.run(["schtasks", "/Delete", "/TN", "PrivateFleetRouter", "/F"])
    print("Router service removed.")


def main():
    p = argparse.ArgumentParser(description="Private AI Fleet router. With no command it starts the router.")
    sub = p.add_subparsers(dest="cmd")
    nk = sub.add_parser("newkey", help="create an API key")
    nk.add_argument("name")
    nk.add_argument("--team", default="default")
    nk.add_argument("--limit", type=int, default=100_000, help="tokens per day (0 = no limit)")
    nk.add_argument("--models", default=None, help="comma-separated allowed models")
    nk.add_argument("--role", default="user", choices=list(ROLE_RANK), help="user, viewer, operator or admin")
    nk.add_argument("--admin", action="store_true", help="same as --role admin")
    sub.add_parser("keys", help="list keys and today's usage")
    sub.add_parser("revoke", help="disable a key now").add_argument("name")
    sub.add_parser("rotatekey", help="new secret for a key; the old one works 24 h more").add_argument("name")
    sub.add_parser("agenttoken", help="new shared agent token")
    sub.add_parser("machines", help="list approved machines")
    sr = sub.add_parser("setrole", help="change a machine's role")
    sr.add_argument("name")
    sr.add_argument("role", choices=["bonus", "backbone"])
    sub.add_parser("removemachine", help="remove an approved machine").add_argument("name")
    sub.add_parser("rotatemachine", help="give a machine a new token at its next heartbeat").add_argument("name")
    sub.add_parser("drain", help="stop sending work to a machine").add_argument("name")
    sub.add_parser("undrain", help="put a drained machine back in service").add_argument("name")
    dp = sub.add_parser("deploy", help="list or change deployments")
    dp.add_argument("name", nargs="?")
    dp.add_argument("--min", type=int)
    dp.add_argument("--max", type=int)
    sub.add_parser("tls-setup", help="create a self-signed HTTPS certificate")
    sub.add_parser("witness", help="run the third HA voter (needs HA_TOKEN)")
    ti = sub.add_parser("tls-issue", help="certificate from the fleet CA for a second router or the witness")
    ti.add_argument("name")
    ti.add_argument("--san", action="append", required=True, help="IP address or host name (repeatable)")
    sub.add_parser("tls-fingerprint", help="print the fleet CA fingerprint")
    sub.add_parser("install-service", help="start the router automatically at login")
    sub.add_parser("uninstall-service", help="remove the router service")
    a = p.parse_args()

    if a.cmd == "newkey":
        role = "admin" if a.admin else a.role
        models = [m.strip() for m in a.models.split(",")] if a.models else None
        print_secret(f"New {role} API key for '{a.name}'", create_key(a.name, a.team, a.limit or None, role, models))
    elif a.cmd == "keys":
        print(f"{'name':<14}{'team':<12}{'role':<10}{'key':<18}{'limit/day':>11}{'used today':>12}  flags")
        for k in read_keys_file()["keys"]:
            flags = "REVOKED" if k.get("revoked") else ("rotated" if k.get("prev_hash") else "")
            lim = f"{k['daily_limit']:,}" if k.get("daily_limit") else "none"
            print(f"{k['name']:<14}{k['team']:<12}{key_role(k):<10}{k['prefix']:<18}{lim:>11}"
                  f"{used_today(k['name']):>12,}  {flags}")
    elif a.cmd == "revoke":
        data = read_keys_file()
        hits = [k for k in data["keys"] if k["name"] == a.name and not k.get("revoked")]
        if not hits:
            sys.exit(f"No active key named '{a.name}'.")
        for k in hits:
            k["revoked"] = time.strftime("%Y-%m-%d %H:%M")
        write_json(KEYS_FILE, data)
        print(f"Revoked '{a.name}'.")
    elif a.cmd == "rotatekey":
        print_secret(f"New secret for '{a.name}' (old one valid {KEY_GRACE_S / 3600:.0f} h more)", rotate_key(a.name))
    elif a.cmd == "agenttoken":
        data = read_keys_file()
        token = "agt-" + secrets.token_urlsafe(24)
        data["agent_token_hash"] = key_hash(token)
        write_json(KEYS_FILE, data)
        print_secret("New shared agent token (AGENT_TOKEN)", token)
    elif a.cmd == "machines":
        data = read_keys_file()
        recs, dr = data.get("machines", {}), set(data.get("drained", []))
        if not recs:
            print("No approved machines yet.")
        for name, r in sorted(recs.items()):
            print(f"{name:<24}{r.get('role', '?'):<10}approved {r.get('approved', '?')}"
                  f"{'  DRAINED' if name in dr else ''}{'  token rotated ' + r['rotated'] if r.get('rotated') else ''}")
    elif a.cmd in ("setrole", "removemachine", "rotatemachine"):
        data = read_keys_file()
        recs = data.get("machines", {})
        if a.name not in recs:
            sys.exit(f"No approved machine named '{a.name}'.")
        if a.cmd == "setrole":
            recs[a.name]["role"] = a.role
            print(f"'{a.name}' is now {a.role}.")
        elif a.cmd == "rotatemachine":
            recs[a.name]["rotate"] = True
            print(f"'{a.name}' gets a new token at its next heartbeat (the old one works 10 more minutes).")
        else:
            recs.pop(a.name)
            print(f"Removed '{a.name}'. Its agent stops its models and asks to join again.")
        write_json(KEYS_FILE, data)
    elif a.cmd in ("drain", "undrain"):
        data = read_keys_file()
        dr = set(data.get("drained", []))
        (dr.add if a.cmd == "drain" else dr.discard)(a.name)
        data["drained"] = sorted(dr)
        write_json(KEYS_FILE, data)
        print(f"'{a.name}' {'drained: no new work; its models move elsewhere' if a.cmd == 'drain' else 'back in service'}.")
    elif a.cmd == "deploy":
        data = DEPLOY.raw()
        if a.name:
            d = next((d for d in data["deployments"] if d["name"] == a.name), None)
            if not d:
                sys.exit(f"No deployment named '{a.name}'.")
            r = d.setdefault("replicas", {"min": 1, "max": 1})
            if a.min is not None:
                r["min"] = a.min
            if a.max is not None:
                r["max"] = a.max
            r["max"] = max(r["max"], r["min"])
            DEPLOY.save(data)
            print(f"{a.name}: min {r['min']}, max {r['max']} copies (a running router reloads within 2 s).")
        else:
            print(f"{'name':<10}{'min':>5}{'max':>5}{'memory':>9}  {'roles':<18}model")
            for d in data["deployments"]:
                from fleet_deploy import memory_need_gb
                r = d.get("replicas", {"min": 1, "max": 1})
                print(f"{d['name']:<10}{r['min']:>5}{r['max']:>5}{memory_need_gb(d):>7.1f}GB  "
                      f"{','.join(d.get('roles', ['backbone', 'bonus'])):<18}{d['hf']}")
    elif a.cmd == "tls-setup":
        tls_setup()
    elif a.cmd == "witness":
        run_witness()
    elif a.cmd == "tls-issue":
        tls_issue(a.name, a.san)
    elif a.cmd == "tls-fingerprint":
        import fleet_tls
        print(fleet_tls.pretty(fleet_tls.fingerprint(fleet_tls.CA_CERT)), "\n" + fleet_tls.fingerprint(fleet_tls.CA_CERT))
    elif a.cmd == "install-service":
        install_service()
    elif a.cmd == "uninstall-service":
        uninstall_service()
    else:
        if os.path.exists(KEYS_FILE) and os.path.exists(SETUP_LINK_FILE):
            os.remove(SETUP_LINK_FILE)                # an unused link from an earlier start no longer works
        follower = bool(HA_PEER) and not HA_PRIMARY   # a standby gets its keys from the leader's log
        if not os.path.exists(KEYS_FILE) and not follower:
            preset = os.environ.get("FLEET_ADMIN_KEY")    # containers: key comes from a Secret, never printed
            if preset:
                create_key("admin", "admin", None, "admin", key=preset)
                log("admin key taken from FLEET_ADMIN_KEY")
            else:
                first = create_key("admin", "admin", None, "admin")
                SETUP.update(token=secrets.token_urlsafe(18), key=first)
                with open(SETUP_LINK_FILE, "w") as f:        # read by Start Router to open the browser
                    f.write(f"http://localhost:{PORT}/setup#{SETUP['token']}\n")
                try:
                    os.chmod(SETUP_LINK_FILE, 0o600)
                except OSError:
                    pass
                if SHOW_SECRETS:                             # started in a window: show it there too
                    print_secret("Admin API key (dashboard, usage, tests)", first)
                else:
                    log("first run: open setup_link.txt's link in a browser on this computer to see the admin key")
        if HA_PEER and not (HA_WITNESS and HA_TOKEN):
            sys.exit("HA_PEER needs HA_WITNESS and HA_TOKEN: without a third voter two routers cannot tell a "
                     "dead peer from a cut network, and both could become active. Start a witness on a third "
                     "computer (HA_TOKEN=... python router.py witness) and set HA_WITNESS=https://IP:9001.")
        if HA_PEER and SCHEME == "https":
            from fleet_tls import CA_CERT
            if not os.path.exists(CA_CERT):
                sys.exit("HA over HTTPS needs the fleet CA in tls/ca.pem (python router.py tls-setup on the main "
                         "router, python router.py tls-issue NAME for the others).")
        if HA_PEER and SCHEME != "https" and os.environ.get("HA_ALLOW_PLAINTEXT") != "1":
            sys.exit("HA without TLS would send votes and state unencrypted. Set up the fleet CA (tls-setup) or, "
                     "for a test on one computer only, set HA_ALLOW_PLAINTEXT=1.")
        WAL.enabled = True                       # this process owns the state log
        if not follower:
            WAL.watch(0)
        tok = None if follower else ensure_agent_token()
        if tok and SHOW_SECRETS:
            print_secret("Shared agent token (only for AGENT_TOKEN setups; double-click joining needs none)", tok)
        log(f"router starting: {SCHEME}://localhost:{PORT}/  (dashboard)  {SCHEME}://{lan_ip()}:{PORT}/chat")
        log(f"announcing itself on the local network (UDP {DISCOVERY_PORT}); request log: {REQUEST_LOG}")
        kw = {"ssl_certfile": TLS_CERT, "ssl_keyfile": TLS_KEY} if SCHEME == "https" else {}
        uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning", **kw)


if __name__ == "__main__":
    main()
