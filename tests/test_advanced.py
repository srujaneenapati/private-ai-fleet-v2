"""
Advanced feature tests. Each test starts its own simulated fleet (real router and agent
code, simulated hardware) and prints PASS or FAIL with what it measured.

    python tests/test_advanced.py            # all tests (about 4 minutes)
    python tests/test_advanced.py kv hedge   # only some

Tests: predict, kv, priority, hedge, stall, seam, autoscale, drain, rbac, metrics, persistence, tls, ha, partition, ha-restart, ha-state, bootstrap, calibration, security, invite
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

CODE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(CODE, "tools"))
from simulate_fleet import SimFleet  # noqa: E402

RESULTS = []
BIG = {"name": "chat", "hf": "sim/Chat-3B-GGUF", "weights_gb": 2.0, "ctx": 8192,
       "replicas": {"min": 3, "max": 3}, "roles": ["backbone", "bonus"]}


def deps(*items):
    return {"deployments": list(items)}


def req(url, path, key=None, body=None, method=None, headers=None, timeout=120):
    r = urllib.request.Request(url + path, method=method or ("POST" if body is not None else "GET"),
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"Content-Type": "application/json",
                                        **({"Authorization": f"Bearer {key}"} if key else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw.startswith(("{", "[")) else raw)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def stream(url, key, model, messages, max_tokens=40, headers=None):
    r = urllib.request.Request(url + "/v1/chat/completions", method="POST",
                               data=json.dumps({"model": model, "stream": True, "max_tokens": max_tokens,
                                                "messages": messages}).encode(),
                               headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                                        **(headers or {})})
    text, notes, t0, ttft = "", [], time.time(), None
    with urllib.request.urlopen(r, timeout=180) as resp:
        for raw in resp:
            line = raw.decode().rstrip("\n")
            if line.startswith(":"):
                notes.append(line[1:].strip())
            elif line.startswith("data:") and line[5:].strip() != "[DONE]":
                obj = json.loads(line[5:])
                p = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")
                if p:
                    ttft = ttft or time.time() - t0
                    text += p
    return text, notes, ttft, time.time() - t0


def served_by(notes):
    for n in notes:
        if n.startswith("served by"):
            return n.split()[2]
    return None


def check(name, ok, detail):
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


def new_key(fleet, name, role):
    out = subprocess.run([sys.executable, os.path.join(CODE, "router.py"), "newkey", name, "--role", role,
                          "--limit", "0"], env={**os.environ, "FLEET_DIR": fleet.dir},
                         capture_output=True, text=True).stdout
    return next(w for w in out.split() if w.startswith("sk-fleet-"))


# ---------------------------------------------------------------------------
def t_predict():
    f = SimFleet(3, "apple:1,nvidia:1,cpu:1", workdir="t_predict", deployments=deps(BIG))
    try:
        f.wait_ready(3)
        short = req(f.url, "/v1/predict", f.admin_key, {"model": "chat", "max_tokens": 100,
                    "messages": [{"role": "user", "content": "hi"}]})[1]["candidates"]
        long_ = req(f.url, "/v1/predict", f.admin_key, {"model": "chat", "max_tokens": 20,
                    "messages": [{"role": "user", "content": "word " * 6000}]})[1]["candidates"]
        order = [c["node"].split("-")[1] for c in short]
        lt = {c["node"].split("-")[1]: c["ttft"] for c in long_}
        intervals = all(c["p90"] >= c["mean"] for c in short)
        actual = []
        for _ in range(6):
            _, _, _, total = stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "hello"}], 60)
            actual.append(total)
        recs = req(f.url, "/admin/requests", f.admin_key)[1]
        ratios = [r["total_s"] / r["predicted_s"] for r in recs if r.get("predicted_s")]
        med = sorted(ratios)[len(ratios) // 2] if ratios else None
        check("predict", order[0] == "nvidia" and lt["cpu"] > lt["nvidia"] and intervals,
              f"ranking {order}; long-prompt time-to-first-token nvidia {lt['nvidia']:.1f}s vs cpu {lt['cpu']:.1f}s; "
              f"p90 >= mean for all; median actual/predicted = {med:.2f}")
    finally:
        f.stop()


def t_kv():
    f = SimFleet(3, "apple:1,nvidia:1,cpu:1", workdir="t_kv", deployments=deps(BIG))
    try:
        f.wait_ready(3)
        msgs = [{"role": "system", "content": "You are helpful. " * 300}, {"role": "user", "content": "turn 1"}]
        nodes, cached = [], []
        for turn in range(4):
            if turn:
                pc = req(f.url, "/v1/predict", f.admin_key, {"model": "chat", "max_tokens": 30, "messages": msgs})[1]
                cached.append(pc["candidates"][0]["cached_tokens"])
            text, notes, _, _ = stream(f.url, f.admin_key, "chat", msgs, 30)
            nodes.append(served_by(notes))
            msgs += [{"role": "assistant", "content": text}, {"role": "user", "content": f"turn {turn + 2}"}]
        met = req(f.url, "/metrics", f.admin_key)[1]

        def tok(kind):
            return sum(float(l.rsplit(" ", 1)[1]) for l in met.splitlines()
                       if l.startswith("fleet_tokens_total") and f'kind="{kind}"' in l)
        reused = tok("cached") / max(1, tok("prompt"))
        check("kv", len(set(nodes)) == 1 and all(c > 1000 for c in cached) and reused > 0.5,
              f"4 turns all on {nodes[0]}; router expected {cached} cached tokens on turns 2-4; "
              f"node reported {reused:.0%} of all prompt tokens served from its KV cache")
    finally:
        f.stop()


def t_priority():
    f = SimFleet(3, "nvidia:1,apple:1,cpu:1", workdir="t_priority", deployments=deps(BIG))
    try:
        f.wait_ready(3)
        where = {"interactive": [], "batch": []}
        ttft = {"interactive": [], "batch": []}

        def one(kind):
            _, notes, t, _ = stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 120,
                                    {"x-priority": kind})
            where[kind].append(served_by(notes).split("-")[1])
            ttft[kind].append(t)
        threads = [threading.Thread(target=one, args=("batch",)) for _ in range(8)]
        for t in threads:
            t.start()
            time.sleep(0.05)
        time.sleep(0.3)
        inter = [threading.Thread(target=one, args=("interactive",)) for _ in range(3)]
        for t in inter:
            t.start()
        for t in threads + inter:
            t.join()
        med = {k: sorted(v)[len(v) // 2] for k, v in ttft.items()}
        check("priority", all(w == "nvidia" for w in where["interactive"]) and med["interactive"] <= med["batch"],
              f"8 batch requests went to {where['batch']} (batch waits in the router while every node has fewer than 1 free slot); "
              f"3 interactive requests sent during that load all got {where['interactive']}; "
              f"median first-token time interactive {med['interactive']:.2f}s vs batch {med['batch']:.2f}s")
    finally:
        f.stop()


def t_hedge():
    f = SimFleet(3, "cpu:1,nvidia:1,apple:1", workdir="t_hedge", deployments=deps(BIG))
    try:
        f.wait_ready(3)
        slow = next(n["name"] for n in f.nodes() if "cpu" in n["name"])
        cands = req(f.url, "/v1/predict", f.admin_key, {"model": "chat", "max_tokens": 20,
                    "messages": [{"role": "user", "content": "word " * 5000}]})[1]["candidates"]
        slow_ttft = next(c["ttft"] for c in cands if c["node"] == slow)
        _, notes, ttft, _ = stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "word " * 5000}], 20,
                                   {"x-prefer-node": slow})
        met = req(f.url, "/metrics", f.admin_key)[1]
        won = 'fleet_hedges_total{model="chat",result="hedge_won"}' in met
        check("hedge", "(hedged)" in " ".join(notes) and won and ttft < 15,
              f"forced onto slow {slow} (predicted {slow_ttft:.0f}s to first token); a hedge copy started and won; "
              f"first token after {ttft:.1f}s from {served_by(notes)}")
    finally:
        f.stop()


def t_stall():
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_stall", stall_every=1,
                 deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}),
                 router_env={"STALL_S": "3", "HEDGE": "0"})
    try:
        f.wait_ready(2)
        text, notes, _, total = stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "go"}], 40)
        words = text.split()
        ok_seq = words == [f"w{i}" for i in range(len(words))]
        check("stall", any("switched" in n for n in notes) and ok_seq and len(words) >= 20,
              f"node stopped sending halfway; detected after 3 s and resumed elsewhere; {len(words)} words, "
              f"sequence intact = {ok_seq}; {total:.1f}s total")
    finally:
        f.stop()


def t_seam():
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_seam", seam_repeat=True,
                 deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}), router_env={"HEDGE": "0"})
    try:
        f.wait_ready(2)
        a = f.nodes()[0]["name"]
        req(f.url, f"/admin/inject-failure/{a}?after=20", f.admin_key, method="POST")
        text, notes, _, _ = stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "go"}], 60,
                                   {"x-prefer-node": a})
        words = text.split()
        recs = req(f.url, "/admin/requests", f.admin_key)[1]
        removed = recs[0].get("overlap_removed_chars")
        check("seam", words == [f"w{i}" for i in range(len(words))] and removed and removed > 0,
              f"second machine repeated the last word on purpose; router removed {removed} repeated characters; "
              f"final text has no repeat ({len(words)} words in order)")
    finally:
        f.stop()


def t_autoscale():
    small = {"name": "scale", "hf": "sim/Small-0.5B-GGUF", "weights_gb": 0.4, "ctx": 2048,
             "replicas": {"min": 1, "max": 3}, "roles": ["backbone"]}
    f = SimFleet(3, "apple:3", workdir="t_autoscale", deployments=deps(small),
                 router_env={"AUTOSCALE_UP_WINDOW_S": "6", "AUTOSCALE_DOWN_WINDOW_S": "12",
                             "AUTOSCALE_COOLDOWN_S": "6", "HEDGE": "0"})
    try:
        f.wait_ready(1)
        stop, peak = time.time() + 40, 1

        def load():
            while time.time() < stop:
                stream(f.url, f.admin_key, "scale", [{"role": "user", "content": "x"}], 200)
        ts = [threading.Thread(target=load) for _ in range(6)]
        for t in ts:
            t.start()
        while time.time() < stop:
            d = req(f.url, "/admin/deployments", f.admin_key)[1][0]
            peak = max(peak, d["running"])
            time.sleep(1)
        for t in ts:
            t.join()
        low = peak
        for _ in range(45):
            d = req(f.url, "/admin/deployments", f.admin_key)[1][0]
            low = min(low, d["desired"])
            if low == 1:
                break
            time.sleep(1)
        check("autoscale", peak >= 2 and low == 1,
              f"under load copies grew 1 -> {peak}; after load stopped, scaled back to {low}")
    finally:
        f.stop()


def t_drain():
    f = SimFleet(3, "nvidia:1,apple:1,cpu:1", workdir="t_drain", deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    try:
        f.wait_ready(2)
        op = new_key(f, "ops", "operator")
        target = "sim-nvidia-1"
        code, _ = req(f.url, f"/admin/machine/{target}/drain", op, method="POST")
        time.sleep(8)
        served = [served_by(stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 10)[1])
                  for _ in range(4)]
        planned = {m["name"]: m["planned"] for m in req(f.url, "/machines", f.admin_key)[1]["machines"]}
        req(f.url, f"/admin/machine/{target}/undrain", op, method="POST")
        check("drain", code == 200 and all(target not in s for s in served) and not planned[target],
              f"operator drained {target}: its models moved ({planned}); 4 requests avoided it")
    finally:
        f.stop()


def t_rbac():
    f = SimFleet(1, "apple:1", workdir="t_rbac", deployments=deps({**BIG, "replicas": {"min": 1, "max": 1}}))
    try:
        f.wait_ready(1)
        k = {r: new_key(f, r, r) for r in ("user", "viewer", "operator")}
        res = {
            "user /fleet": req(f.url, "/fleet", k["user"])[0], "viewer /fleet": req(f.url, "/fleet", k["viewer"])[0],
            "viewer drain": req(f.url, "/admin/machine/x/drain", k["viewer"], method="POST")[0],
            "operator drain": req(f.url, "/admin/machine/x/undrain", k["operator"], method="POST")[0],
            "operator approve": req(f.url, "/admin/pending", k["operator"])[0],
            "admin approve": req(f.url, "/admin/pending", f.admin_key)[0],
            "no key /events": req(f.url, "/events")[0],
        }
        want = {"user /fleet": 403, "viewer /fleet": 200, "viewer drain": 403, "operator drain": 200,
                "operator approve": 403, "admin approve": 200, "no key /events": 401}
        old = k["user"]
        out = subprocess.run([sys.executable, os.path.join(CODE, "router.py"), "rotatekey", "user"],
                             env={**os.environ, "FLEET_DIR": f.dir}, capture_output=True, text=True).stdout
        new = next(w for w in out.split() if w.startswith("sk-fleet-"))
        time.sleep(1.1)
        both = req(f.url, "/v1/models", old)[0] == 200 and req(f.url, "/v1/models", new)[0] == 200
        check("rbac", res == want and both,
              f"{res}; after rotation both old (grace period) and new key work: {both}")
    finally:
        f.stop()


def t_metrics():
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_metrics", deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    try:
        f.wait_ready(2)
        for _ in range(5):
            stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 20)
        met = req(f.url, "/metrics", f.admin_key)[1]
        need = ["fleet_requests_total", "fleet_ttft_seconds_bucket", "fleet_tpot_seconds_bucket",
                "fleet_node_up", "fleet_node_decode_tokens_per_second", "fleet_node_cache_hit_ratio",
                "fleet_deployment_desired_copies", "fleet_slo_availability", "fleet_prediction_error_ratio_bucket"]
        missing = [m for m in need if m not in met]
        slo = req(f.url, "/admin/slo", f.admin_key)[1]
        log = open(os.path.join(f.dir, "requests.jsonl")).read().splitlines()
        rec = json.loads(log[-1])
        ready = req(f.url, "/readyz")[0]
        check("metrics", not missing and slo["requests"] >= 5 and ready == 200 and "id" in rec,
              f"{len(met.splitlines())} metric lines, none missing; SLO availability {slo['availability']}, "
              f"TTFT p95 {slo['ttft_p95_s']}s; {len(log)} JSON request records; /readyz {ready}")
    finally:
        f.stop()


def t_persistence():
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_persist", deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    try:
        f.wait_ready(2)
        for _ in range(4):
            stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "word " * 400}], 30)
        before = {n["name"]: n["prefill_tps"] for n in f.nodes() if n["prefill_measured"]}
        time.sleep(31)                                   # router saves its state every 30 s
        f.restart_router()
        after = {}
        for _ in range(30):
            try:
                ns = f.nodes()
                after = {n["name"]: (n["prefill_tps"], n["prefill_measured"]) for n in ns}
                if len(ns) == 2 and all(n["status"] in ("ready", "serving") for n in ns):
                    break
            except Exception:
                pass
            time.sleep(0.5)
        kept = bool(before) and all(after.get(k, (0, False)) == (v, True) for k, v in before.items())
        text, _, _, _ = stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 10)
        check("persistence", kept and len(text.split()) == 10,
              f"router restarted; models kept running and re-registered; learned prefill speed restored "
              f"(measured before restart {before}; after {({k: after.get(k, (None,))[0] for k in before})}); serving again")
    finally:
        f.stop()


def t_tls():
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_tls", tls=True,
                 deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    try:
        f.wait_ready(2)
        text, notes, _, _ = stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 10)
        cas = [os.path.exists(os.path.join(f.dir, m["name"], "fleet_ca.pem")) for m in f.machines]
        pins = [os.path.exists(os.path.join(f.dir, m["name"], "agent_tls_pins.json")) for m in f.machines]
        try:
            urllib.request.urlopen(f.url.replace("https://", "http://") + "/healthz", timeout=3)
            plain_ok = True
        except Exception:
            plain_ok = False
        # an agent given the WRONG fingerprint (as if the network were intercepted) must refuse
        bad = os.path.join(f.dir, "bad-agent")
        os.makedirs(bad)
        import shutil
        shutil.copy(os.path.join(CODE, "agent.py"), bad)
        env = {**os.environ, "ROUTER": f.url, "AGENT_TOKEN": f.agent_token, "MACHINE": "intercepted",
               "LLAMA_SERVER": os.path.join(f.dir, "fake-llama-server"), "FLEET_CA_SHA256": "ab" * 32,
               "FLEET_REQUIRE_VERIFIED_TLS": "1", "FLEET_SIM_ACCEL": "cpu", "FLEET_SIM_RAM_GB": "8"}
        p = subprocess.Popen([sys.executable, "-u", os.path.join(bad, "agent.py")], cwd=bad, env=env,
                             stdout=open(os.path.join(bad, "agent.log"), "w"), stderr=subprocess.STDOUT)
        time.sleep(8)
        p.terminate()
        log = open(os.path.join(bad, "agent.log")).read()
        joined = any(m["name"] == "intercepted" for m in req(f.url, "/machines", f.admin_key)[1]["machines"])
        refused = "refusing" in log and not joined
        check("tls", f.url.startswith("https") and len(text.split()) == 10 and all(cas) and not any(pins)
              and not plain_ok and refused,
              f"HTTPS only (plain HTTP refused: {not plain_ok}); agents were given only the CA fingerprint, "
              f"downloaded and verified the fleet CA ({cas}), trusted nothing on first sight (pin files: {pins}); "
              f"answer streamed over verified TLS; an agent given a wrong fingerprint refused the router and "
              f"never joined: {refused}")
    finally:
        f.stop()


def ha_status(url):
    try:                                     # /fleet-info is public and works in both HA modes
        return req(url, "/fleet-info", timeout=2)[1]
    except Exception:
        return {"active": False, "epoch": None, "down": True}


def t_ha(tls=False):
    """Kill the active router: the standby takes over with a majority lease (itself + witness)."""
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_ha_tls" if tls else "t_ha", ha=True, tls=tls,
                 deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    try:
        f.wait_ready(2)
        a0, b0 = ha_status(f.url), ha_status(f.standby_url)
        refused = req(f.standby_url, "/v1/models", f.admin_key)[0]
        time.sleep(6)                                    # let the standby copy keys and state
        stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 10)
        t_kill = time.time()
        f.kill_router()
        took = None
        while time.time() - t_kill < 60:
            try:
                text, _, _, _ = stream(f.standby_url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 10)
                if len(text.split()) == 10:
                    took = time.time() - t_kill
                    break
            except Exception:
                pass
            time.sleep(0.5)
        b1 = ha_status(f.standby_url)
        mtls = ""
        if tls:
            import socket as _s
            import ssl as _ssl
            ctx = _ssl.create_default_context(cafile=os.path.join(f.dir, "tls", "ca.pem"))
            ctx.check_hostname = False
            try:                                   # no client certificate: the HA port must refuse
                with _s.create_connection(("127.0.0.1", f.port + 11), timeout=3) as raw:
                    with ctx.wrap_socket(raw) as tsock:
                        tsock.sendall(b"GET /ha/status HTTP/1.0\r\n\r\n")
                        no_cert = "ANSWERED: " + tsock.recv(64).decode(errors="replace")
            except (_ssl.SSLError, ConnectionError, OSError) as e:
                no_cert = f"refused ({type(e).__name__})"
            main_ha = req(f.standby_url, "/ha/vote", body={}, headers={"x-ha-token": "sim-ha-token"})[0]
            mtls = (f"; HA traffic on its own mutual-TLS port: a client without a fleet certificate was "
                    f"{no_cert}; /ha/vote on the main port: {main_ha}")
            mtls_ok = no_cert.startswith("refused") and main_ha == 404
        check("ha-tls" if tls else "ha", (not tls or mtls_ok) and a0["active"] and not b0["active"] and refused == 503 and b1["active"] and took is not None
              and b1["epoch"] > a0["epoch"],
              f"router A active (epoch {a0['epoch']}), B standby (refused requests: {refused}); A killed; B won "
              f"a majority lease with the witness: active at epoch {b1['epoch']}, serving with the same admin "
              f"key and agents moved, {took:.0f}s after the kill" + mtls if took else f"B never served: {b1}")
    finally:
        f.stop()


def t_partition():
    """Cut router A off from B and the witness WITHOUT stopping it (a network partition).
    Poll both routers 10 times a second: at no moment may both say they are active."""
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_partition", ha=True,
                 deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    try:
        f.wait_ready(2)
        time.sleep(4)
        hdr = {"x-ha-token": "sim-ha-token"}
        e0 = ha_status(f.url)["epoch"]
        req(f.url, "/ha/test-isolate", body={"on": True}, headers=hdr)
        t_cut, both, a_off, b_on, samples = time.time(), 0, None, None, 0
        while time.time() - t_cut < 20:
            a, b = ha_status(f.url), ha_status(f.standby_url)
            samples += 1
            both += a["active"] and b["active"]
            if a_off is None and not a["active"]:
                a_off = time.time() - t_cut
            if b_on is None and b["active"]:
                b_on = time.time() - t_cut
            time.sleep(0.1)
        refused_a = req(f.url, "/v1/models", f.admin_key)[0]
        served = len(stream(f.standby_url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 10)[0].split())
        agents_b = sum(1 for m in req(f.standby_url, "/machines", f.admin_key)[1]["machines"] if m["online"])
        fenced = sum(open(os.path.join(f.dir, m["name"], "agent.log")).read().count("switching to the active router")
                     for m in f.machines)
        req(f.url, "/ha/test-isolate", body={"on": False}, headers=hdr)      # the network heals
        heal_both = 0
        for _ in range(60):
            heal_both += ha_status(f.url)["active"] and ha_status(f.standby_url)["active"]
            time.sleep(0.1)
        a2, b2 = ha_status(f.url), ha_status(f.standby_url)
        check("partition", both == 0 and heal_both == 0 and a_off is not None and b_on is not None and a_off < b_on
              and refused_a == 503 and served == 10 and agents_b == 2 and b2["active"] and not a2["active"]
              and b2["epoch"] > e0,
              f"A cut off but still running: A stopped serving after {a_off:.1f}s, B became active after "
              f"{b_on:.1f}s (epoch {e0} -> {b2['epoch']}); both active at once in {both} of {samples} samples; "
              f"A now refuses requests ({refused_a}); both agents moved to B ({fenced} switch notices) and B "
              f"answered; after the network healed A stayed standby (both active in {heal_both} of 60 samples)"
              if a_off and b_on else f"a_off={a_off} b_on={b_on} both={both}")
    finally:
        f.stop()


def watch_both(f, seconds):
    """Sample both routers 10x per second. Returns (samples, both_active, first_on_A, first_on_B, last_on_A)."""
    t0, n, both, a_on, b_on, a_last = time.time(), 0, 0, None, None, None
    while time.time() - t0 < seconds:
        a, b = ha_status(f.url), ha_status(f.standby_url)
        n += 1
        both += bool(a["active"] and b["active"])
        t = time.time() - t0
        if a["active"]:
            a_last = t
            a_on = a_on if a_on is not None else t
        if b["active"] and b_on is None:
            b_on = t
        time.sleep(0.1)
    return n, both, a_on, b_on, a_last


def t_ha_restart():
    """Voters restarting during leadership, including at the worst moment (leader cut off) and with
    their vote file deleted. At no sample may both routers be active."""
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_ha_restart", ha=True,
                 deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    hdr = {"x-ha-token": "sim-ha-token"}

    def isolate(url, on):
        req(url, "/ha/test-isolate", body={"on": on}, headers=hdr)

    def leader():
        return "A" if ha_status(f.url)["active"] else "B" if ha_status(f.standby_url)["active"] else None

    try:
        f.wait_ready(2)
        time.sleep(4)
        out, total_both, ok = [], 0, True
        # S1: witness crash + restart while A leads normally
        f.crash_restart("witness")
        n, both, a_on, b_on, _ = watch_both(f, 15)
        total_both += both
        ok &= both == 0 and b_on is None
        out.append(f"S1 witness kill -9 + restart while A leads: A stayed leader, B never active, both active "
                   f"{both}/{n}")
        # S2: A cut off AND the witness crash-restarts at that moment
        isolate(f.url, True)
        f.crash_restart("witness")
        n, both, a_on, b_on, a_last = watch_both(f, 25)
        total_both += both
        ok &= both == 0 and b_on is not None
        out.append(f"S2 A cut off + witness kill -9 + restart: A last active at {a_last}s, B active at {b_on}s "
                   f"(after the witness's restart cooldown), both active {both}/{n}")
        isolate(f.url, False)
        time.sleep(4)
        # S3: leader B cut off AND the witness restarts with its vote file DELETED (lost disk)
        isolate(f.standby_url, True)
        f.crash_restart("witness", delete_state=True)
        n, both, a_on, b_on, _ = watch_both(f, 25)
        total_both += both
        ok &= both == 0 and a_on is not None
        out.append(f"S3 B cut off + witness restarted with its vote file deleted: A active at {a_on}s, both "
                   f"active {both}/{n}")
        isolate(f.standby_url, False)
        time.sleep(4)
        # S4: leader A cut off AND standby router B crash-restarts with its vote file deleted
        isolate(f.url, True)
        f.crash_restart("standby", delete_state=True)
        n, both, a_on, b_on, a_last = watch_both(f, 35)
        total_both += both
        ok &= both == 0 and b_on is not None
        out.append(f"S4 A cut off + router B kill -9, vote file deleted, restarted: A last active at {a_last}s, "
                   f"B active at {b_on}s, both active {both}/{n}")
        isolate(f.url, False)
        time.sleep(4)
        # S5 (the dangerous one): the two routers lose the link between them but both still reach the
        # witness, so the leader holds exactly two votes (its own + the witness). Then the witness
        # crash-restarts. A witness that forgot its vote would hand B a majority while the leader is live.
        lead = leader()
        lead_url, other_url = (f.url, f.standby_url) if lead == "A" else (f.standby_url, f.url)
        req(other_url, "/ha/test-isolate", body={"targets": ["peer"]}, headers=hdr)
        req(lead_url, "/ha/test-isolate", body={"targets": ["peer"]}, headers=hdr)
        time.sleep(4)
        # worst timing: the leader's next renewals reach the restarted witness 2.5 s late, so the other
        # router asks the witness first while the leader's lease is still running
        req(lead_url, "/ha/test-isolate", body={"targets": ["peer", "witness"]}, headers=hdr)
        f.crash_restart("witness")

        def unblock_later():
            time.sleep(2.5)
            req(lead_url, "/ha/test-isolate", body={"targets": ["peer"]}, headers=hdr)
        threading.Thread(target=unblock_later, daemon=True).start()
        n, both, a_on, b_on, a_last = watch_both(f, 20)
        total_both += both
        ok &= both == 0
        out.append(f"S5 routers cut from EACH OTHER, both reach the witness, leader {lead} holds exactly 2 votes, "
                   f"witness kill -9 + restart: both active {both}/{n}; leader afterwards {leader()}")
        for u in (f.url, f.standby_url):
            req(u, "/ha/test-isolate", body={"targets": []}, headers=hdr)
        time.sleep(3)
        served = len(stream(f.standby_url if leader() == "B" else f.url, f.admin_key, "chat",
                            [{"role": "user", "content": "x"}], 10)[0].split())
        check("ha-restart", ok and total_both == 0 and served == 10, "; ".join(out) + f"; fleet serving after all "
              f"four: {served == 10}")
    finally:
        f.stop()


def t_ha_state():
    """State replication through the write-ahead log: an API-approved key is acknowledged by the
    standby, the leader is killed at once, and the key works on the new leader; a CLI key and usage
    replicate within about a second; the old leader comes back as a follower with identical state."""
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_ha_state", ha=True,
                 deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    sdir = os.path.join(f.dir, "standby")

    def has_key_on_b(prefix):
        try:
            return any(k["prefix"] == prefix[:13] + "..." for k in json.load(open(os.path.join(sdir, "keys.json")))["keys"])
        except Exception:
            return False
    try:
        f.wait_ready(2)
        time.sleep(3)
        # CLI key on the leader: picked up by the leader's file watch, then replicated
        cli_key = new_key(f, "cli-made", "user")
        _, t_cli = wait_for(lambda: has_key_on_b(cli_key), 10)
        # usage: 5 requests on the leader
        for _ in range(5):
            stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 5)
        def usage_b():
            try:
                u = json.load(open(os.path.join(sdir, "usage.json")))
                return sum(r["requests"] for day in u.values() for r in day.values()) >= 5
            except Exception:
                return False
        _, t_usage = wait_for(usage_b, 10)
        # with the standby cut off, an approval must NOT claim to be replicated
        hdr = {"x-ha-token": "sim-ha-token"}
        req(f.url, "/ha/test-isolate", body={"targets": ["peer"]}, headers=hdr)
        time.sleep(1.5)
        req(f.url, "/access/request", None, {"name": "Cut Off"})
        aid0 = req(f.url, "/admin/access-requests", f.admin_key)[1][0]["id"]
        t_cut = time.time()
        ap_cut = req(f.url, f"/admin/access/{aid0}/approve", f.admin_key, {"role": "user"})[1]
        t_cut = time.time() - t_cut
        req(f.url, "/ha/test-isolate", body={"targets": []}, headers=hdr)
        time.sleep(2)
        # API approval with acknowledgement, then kill -9 the leader immediately
        rq = req(f.url, "/access/request", None, {"name": "Priya"})[1]
        aid = req(f.url, "/admin/access-requests", f.admin_key)[1][0]["id"]
        ap = req(f.url, f"/admin/access/{aid}/approve", f.admin_key, {"role": "user"})[1]
        api_key = req(f.url, f"/access/status/{rq['request_id']}")[1]["key"]
        f.procs[0].kill()
        took, _ = wait_for(lambda: ha_status(f.standby_url)["active"], 30)
        works_b = req(f.standby_url, "/v1/models", api_key)[0] == 200 and req(f.standby_url, "/v1/models", cli_key)[0] == 200
        wait_for(lambda: any(n["status"] == "ready" for n in req(f.standby_url, "/fleet", f.admin_key)[1]), 30)
        served = len(stream(f.standby_url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 6)[0].split())
        # the old leader returns: it must follow and end with identical state
        f._start_router("a")
        def same():
            try:
                return all(open(os.path.join(f.dir, n)).read() == open(os.path.join(sdir, n)).read()
                           for n in ("keys.json", "usage.json"))
            except OSError:
                return False
        _, t_same = wait_for(same, 30)
        a_active = ha_status(f.url)["active"]
        check("ha-state", ap_cut.get("replicated") is False and t_cli < 10 and t_usage < 10
              and ap.get("replicated") is True and works_b
              and served == 6 and t_same < 30 and not a_active,
              f"with the standby cut off an approval answered replicated={ap_cut.get('replicated')} after "
              f"{t_cut:.1f}s (honest: not on the standby yet); CLI key reached the standby in {t_cli:.1f}s; usage of 5 requests in {t_usage:.1f}s; a key approved "
              f"through the API was acknowledged by the standby (replicated={ap.get('replicated')}) and the leader "
              f"was killed with kill -9 right after: on the new leader both keys work ({works_b}) and it served; "
              f"the old leader came back as standby (active={a_active}) with identical keys and usage after "
              f"{t_same:.1f}s")
    finally:
        f.stop()


def wait_for(cond, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v, time.time() - t0
        time.sleep(0.2)
    return None, timeout


def t_bootstrap():
    """Kubernetes-style first start: a router with NO machines must be control-plane ready (so agents
    can enroll through a Service that only routes to ready pods), while inference readiness is false
    until a model can answer."""
    f = SimFleet(0, "apple:0", workdir="t_bootstrap", deployments=deps({**BIG, "replicas": {"min": 1, "max": 1}}))
    try:
        time.sleep(2)
        r0, i0 = req(f.url, "/readyz")[0], req(f.url, "/readyz/inference")[0]
        mdir = os.path.join(f.dir, "late-agent")
        os.makedirs(mdir)
        import shutil
        shutil.copy(os.path.join(CODE, "agent.py"), mdir)
        p = subprocess.Popen([sys.executable, "-u", os.path.join(mdir, "agent.py")], cwd=mdir,
                             env={**os.environ, "ROUTER": f.url, "AGENT_TOKEN": f.agent_token, "MACHINE": "first-node",
                                  "ROLE": "backbone", "LLAMA_SERVER": os.path.join(f.dir, "fake-llama-server"),
                                  "FLEET_SIM_ACCEL": "apple", "FLEET_SIM_RAM_GB": "16", "FLEET_SIM_DECODE_K": "45",
                                  "FLEET_SIM_PREFILL_X": "12", "AGENT_FIRST_PORT": "18300"},
                             stdout=open(os.path.join(mdir, "agent.log"), "w"), stderr=subprocess.STDOUT)
        f.procs.append(p)
        _, t = wait_for(lambda: req(f.url, "/readyz/inference")[0] == 200, 60)
        i1 = req(f.url, "/readyz/inference")[1]
        check("bootstrap", r0 == 200 and i0 == 503 and i1.get("ready"),
              f"no machines yet: /readyz (control plane) {r0}, /readyz/inference {i0}; the first agent enrolled "
              f"through the ready router and inference became ready after {t:.0f}s ({i1.get('models_ready')})")
    finally:
        f.stop()


def t_calibration():
    """Answers stop early at random (like real ones), so the raw model over-predicts. After 20
    outcomes per node the router calibrates from history: p90 coverage should move toward 90%
    and the error of the mean prediction should drop. Everything is measured on predictions made
    before each request ran (held out)."""
    os.environ["FLEET_SIM_STOP_EARLY"] = "1"
    f = SimFleet(2, "apple:1,nvidia:1", workdir="t_calibration",
                 deployments=deps({**BIG, "replicas": {"min": 2, "max": 2}}))
    os.environ.pop("FLEET_SIM_STOP_EARLY")
    try:
        f.wait_ready(2)
        import random
        rnd = random.Random(3)
        for i in range(110):
            stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "word " * rnd.randint(20, 400)}],
                   rnd.choice([40, 80, 120]), {"x-prefer-node": f.nodes()[i % 2]["name"]})
        recs = [json.loads(l) for l in open(os.path.join(f.dir, "requests.jsonl"))]
        sys.path.insert(0, CODE)
        from fleet_obs import calibration_report
        raw = calibration_report([r for r in recs if not r.get("calibrated")])["overall"]
        cal = calibration_report([r for r in recs if r.get("calibrated")])["overall"]
        live = req(f.url, "/admin/calibration", f.admin_key)[1]
        check("calibration", cal["requests"] >= 40 and abs(cal["p90_coverage"] - 0.9) < abs(raw["p90_coverage"] - 0.9)
              and cal["median_abs_error"] < raw["median_abs_error"] and "groups" in live,
              f"before calibration ({raw['requests']} requests): p90 coverage {raw['p90_coverage']}, median error "
              f"{raw['median_abs_error']:.0%}; after ({cal['requests']} requests): p90 coverage {cal['p90_coverage']} "
              f"(target 0.90), median error {cal['median_abs_error']:.0%}; /admin/calibration reports "
              f"{len(live['groups'])} hardware/model/load groups")
    finally:
        f.stop()


PUBLIC = {   # reachable without a key ON PURPOSE (each grants nothing by itself)
    "/fleet-ca.pem",                        # the CA certificate: public by nature, checked by fingerprint
    "/", "/chat",                           # pages; their data calls need a key
    "/healthz", "/readyz", "/readyz/inference",   # probes: say only up/ready (and which models are ready)
    "/fleet-info",                          # discovery: name, port, scheme, active, epoch
    "/agent/pair-request", "/agent/pair-status/{rid}",   # join with a code; the admin must approve
    "/helper/announce", "/helper/answer",   # Fleet Helper; a join needs the admin's invite AND the user's Allow
    "/access/request", "/access/status/{rid}",           # ask for a key; the admin must approve
    "/join", "/join/helper-{kind}.zip",     # join page and helper download (code + router address, no secrets)
    "/setup",                               # page; /setup/claim works only on the router computer, once
}
NEEDS_BODY = {"/agent/heartbeat": 400}      # rejects an empty body before looking at the token


def t_security():
    """Every endpoint, called with no key and with a 'user' key; brute-force lockout; file modes."""
    f = SimFleet(1, "apple:1", workdir="t_security", deployments=deps({**BIG, "replicas": {"min": 1, "max": 1}}),
                 router_env={"AUTH_LOCKOUT_LOCAL": "1", "AUTH_FAIL_LIMIT": "15"})
    try:
        f.wait_ready(1)
        code = ("import sys, json; sys.path.insert(0, sys.argv[1]); import router; "
                "print(json.dumps([[r.path, sorted(r.methods)] for r in router.app.routes if hasattr(r, 'methods')]))")
        tmp = os.path.join(f.dir, "audit_tmp")
        os.makedirs(tmp, exist_ok=True)
        routes = json.loads(subprocess.run([sys.executable, "-c", code, CODE], env={**os.environ, "FLEET_DIR": tmp},
                                           capture_output=True, text=True).stdout.strip().splitlines()[-1])
        user = new_key(f, "plain-user", "user")
        leaks, user_admin = [], []
        for path, methods in routes:
            if path in PUBLIC:
                continue
            p = path
            for part in ("{name}", "{pid}", "{action}", "{hid}", "{rid}"):
                p = p.replace(part, "x")
            for m in methods:
                body = {} if m in ("POST", "PUT") else None
                c0 = req(f.url, p, None, body, method=m)[0]
                if c0 not in (401, 403, 404) and NEEDS_BODY.get(path) != c0:
                    leaks.append(f"{m} {path} -> {c0}")
                if path.startswith("/admin"):
                    c1 = req(f.url, p, user, body, method=m)[0]
                    if c1 not in (403, 404):
                        user_admin.append(f"{m} {path} -> {c1}")
        docs = [req(f.url, x)[0] for x in ("/docs", "/openapi.json", "/redoc")]
        metrics_anon = req(f.url, "/metrics")[0]
        codes = [req(f.url, "/fleet", "sk-fleet-wrong-" + str(i))[0] for i in range(18)]
        blocked = codes[-1] == 429 and req(f.url, "/fleet", f.admin_key)[0] == 429
        modes = {n: oct(os.stat(os.path.join(f.dir, n)).st_mode & 0o777) for n in ("keys.json",)}
        checked = sum(len(m) for p, m in routes if p not in PUBLIC)
        check("security", not leaks and not user_admin and docs == [404, 404, 404] and blocked and metrics_anon == 401
              and modes["keys.json"] == "0o600",
              f"{checked} protected endpoint/method pairs: unauthenticated access allowed on {leaks or 'none'}; "
              f"user key reaching admin endpoints: {user_admin or 'none'}; API docs pages {docs}; wrong keys "
              f"got {codes[0]} then 429 after 15 tries (lockout covers the right key too while it lasts: {blocked}); "
              f"file modes {modes}; /metrics without credentials: {metrics_anon}")
    finally:
        f.stop()


def t_invite():
    popups = {"sim-apple-1": "allow", "sim-cpu-2": "decline", "sim-nvidia-3": "allow"}
    f = SimFleet(3, "apple:1,cpu:1,nvidia:1", workdir="t_invite", popups=popups,
                 deployments=deps({**BIG, "replicas": {"min": 1, "max": 2}}))
    try:
        devs = {}
        for _ in range(60):
            devs = {d["machine"]: d for d in req(f.url, "/admin/devices", f.admin_key)[1]["devices"]}
            if len(devs) == 3 and all(d["online"] and d["state"] == "available" for d in devs.values()):
                break
            time.sleep(0.5)
        listed = sorted(devs)
        viewer = new_key(f, "boss", "viewer")
        hid = {n: d["id"] for n, d in devs.items()}
        viewer_invite = req(f.url, f"/admin/devices/{hid['sim-apple-1']}/invite", viewer, {"role": "bonus"})[0]
        for name, role in (("sim-apple-1", "bonus"), ("sim-cpu-2", "bonus"), ("sim-nvidia-3", "backbone")):
            req(f.url, f"/admin/devices/{hid[name]}/invite", f.admin_key, {"role": role})
        states, roles = {}, {}
        for _ in range(60):
            states = {d["machine"]: d["state"] for d in req(f.url, "/admin/devices", f.admin_key)[1]["devices"]}
            roles = {m["name"]: m["role"] for m in req(f.url, "/machines", f.admin_key)[1]["machines"]
                     if m["online"]}
            if states.get("sim-cpu-2") == "declined" and {"sim-apple-1", "sim-nvidia-3"} <= set(roles):
                break
            time.sleep(0.5)
        spoof = req(f.url, "/helper/announce", None, {"helper_id": hid["sim-apple-1"], "secret": "x" * 20,
                                                      "machine": "evil"})[0]
        f.wait_ready(1)
        text, _, _, _ = stream(f.url, f.admin_key, "chat", [{"role": "user", "content": "x"}], 10)
        subprocess.run([sys.executable, os.path.join(CODE, "router.py"), "removemachine", "sim-apple-1"],
                       env={**os.environ, "FLEET_DIR": f.dir}, capture_output=True)
        back = None
        for _ in range(40):
            back = {d["machine"]: d for d in req(f.url, "/admin/devices", f.admin_key)[1]["devices"]}.get("sim-apple-1")
            if back and back["state"] == "available" and back["online"]:
                break
            time.sleep(0.5)
        ok = (listed == sorted(popups) and viewer_invite == 403 and states.get("sim-cpu-2") == "declined"
              and roles.get("sim-apple-1") == "bonus" and roles.get("sim-nvidia-3") == "backbone"
              and "sim-cpu-2" not in roles and spoof == 403 and len(text.split()) == 10
              and back and back["state"] == "available")
        check("invite", ok,
              f"3 helpers listed {listed}; viewer may not invite ({viewer_invite}); admin invited all 3: "
              f"popup answers -> {states}; joined with roles {roles}; a fake helper using a stolen id was refused "
              f"({spoof}); fleet answered; after the admin removed sim-apple-1 it was back in the list as "
              f"'{back and back['state']}'")
    finally:
        f.stop()


TESTS = {"predict": t_predict, "kv": t_kv, "priority": t_priority, "hedge": t_hedge, "stall": t_stall,
         "seam": t_seam, "autoscale": t_autoscale, "drain": t_drain, "rbac": t_rbac, "metrics": t_metrics,
         "persistence": t_persistence, "tls": t_tls, "ha": t_ha, "ha-tls": lambda: t_ha(tls=True), "partition": t_partition, "ha-restart": t_ha_restart, "ha-state": t_ha_state, "bootstrap": t_bootstrap, "calibration": t_calibration, "security": t_security,
         "invite": t_invite}

if __name__ == "__main__":
    os.makedirs("test_runs", exist_ok=True)
    os.chdir("test_runs")
    chosen = sys.argv[1:] or list(TESTS)
    for name in chosen:
        try:
            TESTS[name]()
        except Exception as e:
            check(name, False, f"error: {type(e).__name__}: {e}")
    print(f"\n{sum(ok for _, ok, _ in RESULTS)} of {len(RESULTS)} passed")
    sys.exit(0 if all(ok for _, ok, _ in RESULTS) else 1)
