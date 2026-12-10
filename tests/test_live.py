"""
Advanced-feature tests against your REAL fleet (real router, real machines, real models).
Run it on the router machine, in the router's folder, with the router running:

    Mac:  python3 tests/test_live.py --key sk-fleet-ADMIN
    PC:   python tests/test_live.py --key sk-fleet-ADMIN --router http://MAC-IP:9000   (rbac then skipped)

    only some:   python3 tests/test_live.py --key ... predict kv hedge
    after a router restart:  python3 tests/test_live.py --key ... persist-check

Tests: hardware predict kv priority hedge drain rbac metrics autoscale persist-save persist-check
       offline (guided: you switch a machine's Wi-Fi off mid-answer and back on; not in the default run)
Most tests need the bonus PC to be AVAILABLE: plugged in, nobody touching it.
It cleans up after itself (undrains, revokes the test keys).
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("FLEET_DIR", HERE)          # where the router keeps keys.json
RESULTS = []
A = None


def req(path, key=None, body=None, method=None, headers=None, timeout=300):
    key = A.key if key is None else key
    r = urllib.request.Request(A.router + path, method=method or ("POST" if body is not None else "GET"),
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"Content-Type": "application/json",
                                        **({"Authorization": f"Bearer {key}"} if key else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw[:1] in "{[" else raw)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def stream(messages, max_tokens=40, headers=None, model=None):
    body = {"model": model or A.model, "stream": True, "max_tokens": max_tokens, "temperature": 0,
            "messages": messages}
    r = urllib.request.Request(A.router + "/v1/chat/completions", data=json.dumps(body).encode(), method="POST",
                               headers={"Content-Type": "application/json", "Authorization": f"Bearer {A.key}",
                                        **(headers or {})})
    text, notes, t0, ttft = "", [], time.time(), None
    with urllib.request.urlopen(r, timeout=600) as resp:
        for raw in resp:
            line = raw.decode().rstrip("\n")
            if line.startswith(":"):
                notes.append(line[1:].strip())
            elif line.startswith("data:") and line[5:].strip() != "[DONE]":
                p = ((json.loads(line[5:]).get("choices") or [{}])[0].get("delta") or {}).get("content")
                if p:
                    ttft = ttft or time.time() - t0
                    text += p
    return text, notes, ttft, time.time() - t0


def served_by(notes):
    for n in notes:
        if n.startswith("served by"):
            return n.split()[2]
    return None


def machine_of(node):
    return next((n["machine"] for n in req("/fleet")[1] if n["name"] == node), node)


def check(name, ok, detail):
    ok = bool(ok)
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}\n", flush=True)


def skip(name, why):
    RESULTS.append((name, None, why))
    print(f"[SKIP] {name}: {why}\n", flush=True)


def nodes_for(model):
    return [n for n in req("/fleet")[1] if n["model"] == model]


def need_two(name):
    ns = [n for n in nodes_for(A.model) if n["status"] in ("ready", "serving")]
    if len(ns) < 2:
        skip(name, f"needs 2 ready copies of {A.model}, found {[n['name'] for n in ns]}. "
                   "Is the PC plugged in and untouched for 30 s?")
        return None
    return ns


def cli(*args):
    out = subprocess.run([sys.executable, os.path.join(HERE, "router.py"), *args], cwd=HERE,
                         capture_output=True, text=True)
    return out.stdout + out.stderr


# ---------------------------------------------------------------------------
def t_hardware():
    ms = req("/machines")[1]["machines"]
    kinds = {m["name"]: (m["accel"] or {}).get("type", "cpu") for m in ms}
    rows = [f"{m['name']}: {(m['accel'] or {}).get('type')} {(m['accel'] or {}).get('name', '')}, "
            f"{m['ram_total_gb']} GB, models {m['planned_gb']}/{m['budget_gb']} GB {m['planned']}" for m in ms]
    check("hardware", len(ms) >= 2 and all(kinds.values()), "; ".join(rows))


def t_predict():
    pc = req("/v1/predict", body={"model": A.model, "max_tokens": 100,
                                 "messages": [{"role": "user", "content": "hi"}]})[1]["candidates"]
    for _ in range(4):
        stream([{"role": "user", "content": "Name three rivers in India."}], 60)
    recs = [r for r in req("/admin/requests")[1] if r.get("predicted_s") and r.get("status") == "ok"][:4]
    ratios = sorted(r["total_s"] / r["predicted_s"] for r in recs)
    med = ratios[len(ratios) // 2] if ratios else None
    rank = ", ".join(f"{c['node']} {c['mean']:.1f}s (p90 {c['p90']:.1f}s)" for c in pc)
    check("predict", bool(pc) and all(c["p90"] >= c["mean"] for c in pc) and med is not None and 0.4 < med < 2.5,
          f"ranking for a 100-token answer: {rank}; 4 real answers took {med:.2f}x the predicted time (median)"
          if med else f"ranking: {rank}; no request records")


def t_kv():
    msgs = [{"role": "system", "content": "You are a careful assistant for a company. " * 60},
            {"role": "user", "content": "Say hello in one sentence."}]
    served, cached = [], []
    for turn in range(3):
        if turn:
            c = req("/v1/predict", body={"model": A.model, "max_tokens": 30, "messages": msgs})[1]["candidates"]
            cached.append(c[0]["cached_tokens"])
        text, notes, ttft, _ = stream(msgs, 30)
        served.append((served_by(notes), round(ttft or 0, 2)))
        msgs += [{"role": "assistant", "content": text}, {"role": "user", "content": "And once more, shorter."}]
    same = len({s for s, _ in served}) == 1
    check("kv", same and all(c > 300 for c in cached),
          f"3 turns served by {[s for s, _ in served]}; router expected {cached} cached tokens on turns 2-3; "
          f"time to first token per turn {[t for _, t in served]} s (turns 2-3 skip the long system prompt)")


def t_priority():
    if not need_two("priority"):
        return
    where = {"batch": [], "interactive": []}
    lock = threading.Lock()

    def one(kind):
        _, notes, t, _ = stream([{"role": "user", "content": "Write two sentences about rain."}], 50,
                                {"x-priority": kind})
        with lock:
            where[kind].append((machine_of(served_by(notes)), round(t or 0, 1)))
    ts = [threading.Thread(target=one, args=("batch",)) for _ in range(8)]
    for t in ts:
        t.start()
        time.sleep(0.1)
    time.sleep(1)
    it = [threading.Thread(target=one, args=("interactive",)) for _ in range(2)]
    for t in it:
        t.start()
    for t in ts + it:
        t.join()
    best = req("/v1/predict", body={"model": A.model, "max_tokens": 50,
                                    "messages": [{"role": "user", "content": "x"}]})[1]["candidates"][0]["node"]
    fast = machine_of(best)
    i_ttft = sorted(t for _, t in where["interactive"])
    b_ttft = sorted(t for _, t in where["batch"])
    check("priority", all(m == fast for m, _ in where["interactive"]) and i_ttft[-1] <= b_ttft[len(b_ttft) // 2] + 1,
          f"8 batch jobs went to {[m for m, _ in where['batch']]}; 2 people arriving during them got "
          f"{[m for m, _ in where['interactive']]} (fastest: {fast}); first-token times people {i_ttft} s, "
          f"batch median {b_ttft[len(b_ttft) // 2]} s")


def t_hedge():
    ns = need_two("hedge")
    if not ns:
        return
    slow = max(ns, key=lambda n: n["est_100_tokens_s"])
    before = req("/metrics")[1].count("hedge_won")
    _, notes, ttft, total = stream([{"role": "user", "content": "Summarise this text. " + "The office network " * 500}],
                                   20, {"x-prefer-node": slow["name"]})
    hedged = "(hedged)" in " ".join(notes)
    check("hedge", hedged and served_by(notes) != slow["name"],
          f"forced onto the slow {slow['name']} with a ~2,500-token prompt; first word late, so a second copy "
          f"started; winner {served_by(notes)}; first token after {ttft:.1f}s, done in {total:.1f}s")


def t_drain():
    ns = need_two("drain")
    if not ns:
        return
    op = cli("newkey", "live-test-ops", "--role", "operator", "--limit", "0")
    opkey = next((w for w in op.split() if w.startswith("sk-fleet-")), None)
    if not opkey:
        return skip("drain", "could not create an operator key (run in the router folder): " + op[-200:])
    target = ns[0]["machine"]
    code = req(f"/admin/machine/{target}/drain", opkey, method="POST")[0]
    time.sleep(6)
    used = [machine_of(served_by(stream([{"role": "user", "content": "hi"}], 8)[1])) for _ in range(3)]
    req(f"/admin/machine/{target}/undrain", opkey, method="POST")
    cli("revoke", "live-test-ops")
    check("drain", code == 200 and target not in used,
          f"operator key drained {target} (HTTP {code}); 3 requests went to {used}; undrained again")


def t_rbac():
    if not os.path.exists(os.path.join(DATA, "keys.json")):
        return skip("rbac", "run this on the router machine, inside the router folder")
    keys = {}
    for role in ("user", "viewer", "operator"):
        out = cli("newkey", f"live-test-{role}", "--role", role, "--limit", "0")
        keys[role] = next(w for w in out.split() if w.startswith("sk-fleet-"))
    res = {"user sees dashboard": req("/fleet", keys["user"])[0],
           "viewer sees dashboard": req("/fleet", keys["viewer"])[0],
           "viewer drains": req("/admin/machine/nobody/drain", keys["viewer"], method="POST")[0],
           "operator drains": req("/admin/machine/nobody/undrain", keys["operator"], method="POST")[0],
           "operator invites": req("/admin/devices/x/invite", keys["operator"], {"role": "bonus"})[0],
           "no key": req("/fleet", "")[0],
           "user chats": req("/v1/models", keys["user"])[0]}
    want = {"user sees dashboard": 403, "viewer sees dashboard": 200, "viewer drains": 403, "operator drains": 200,
            "operator invites": 403, "no key": 401, "user chats": 200}
    old = keys["user"]
    new = next(w for w in cli("rotatekey", "live-test-user").split() if w.startswith("sk-fleet-"))
    time.sleep(1.2)
    both = req("/v1/models", old)[0] == 200 and req("/v1/models", new)[0] == 200
    for role in keys:
        cli("revoke", f"live-test-{role}")
    revoked = req("/v1/models", new)[0]
    check("rbac", res == want and both and revoked == 401,
          f"{res}; after rotation old and new key both work: {both}; after revoke: {revoked}")


def t_metrics():
    met = req("/metrics")[1]
    need = ["fleet_requests_total", "fleet_ttft_seconds_bucket", "fleet_tpot_seconds_bucket", "fleet_node_up",
            "fleet_node_decode_tokens_per_second", "fleet_slo_availability", "fleet_deployment_desired_copies",
            "fleet_machine_memory_pressure", "fleet_prediction_error_ratio_bucket"]
    missing = [m for m in need if m not in met] if isinstance(met, str) else need
    slo = req("/admin/slo")[1]
    ready = req("/readyz", "")[0]
    check("metrics", not missing and ready == 200,
          f"{len(met.splitlines()) if isinstance(met, str) else 0} metric lines, missing {missing}; "
          f"SLO: availability {slo.get('availability')}, TTFT p50 {slo.get('ttft_p50_s')} s / p95 "
          f"{slo.get('ttft_p95_s')} s over {slo.get('requests')} requests; /readyz {ready}")


def t_autoscale():
    small = "qwen"
    dep = next((d for d in req("/admin/deployments")[1] if d["name"] == small), None)
    if not dep or dep["max"] <= dep["min"]:
        return skip("autoscale", f"deployment '{small}' needs max > min")
    start = dep["desired"]
    print(f"   autoscale: loading '{small}' with 6 users for up to 90 s (copies now {start}) ...", flush=True)
    stop, peak = time.time() + 90, start

    def load():
        while time.time() < stop:
            try:
                stream([{"role": "user", "content": "Count from 1 to 60."}], 150, model=small)
            except Exception:
                time.sleep(1)
    ts = [threading.Thread(target=load, daemon=True) for _ in range(6)]
    for t in ts:
        t.start()
    while time.time() < stop:
        d = next(d for d in req("/admin/deployments")[1] if d["name"] == small)
        peak = max(peak, d["desired"])
        if peak > start:
            break
        time.sleep(3)
    check("autoscale", peak > start,
          f"under load the autoscaler raised '{small}' from {start} to {peak} copies "
          f"(it shrinks back after about 3 idle minutes: watch the Deployments table)")


SNAP = os.path.join(DATA, "live_persist_snapshot.json")


def t_persist_save():
    for n in nodes_for(A.model):                  # make sure every copy has measured its reading speed
        if n["status"] in ("ready", "serving"):
            stream([{"role": "user", "content": "Read this and reply OK. " + "Notes from the meeting. " * 120}], 5,
                   {"x-prefer-node": n["name"]})
    snap = {n["name"]: n["prefill_tps"] for n in req("/fleet")[1] if n["prefill_measured"]}
    json.dump(snap, open(SNAP, "w"))
    print(f"   saved learned prefill speeds {snap}.\n   Wait 35 s, then stop the router (Ctrl+C), start it "
          f"again, and run:  python3 tests/test_live.py --key ... persist-check\n")
    check("persist-save", bool(snap), f"snapshot written to {SNAP}")


def t_persist_check():
    if not os.path.exists(SNAP):
        return skip("persist-check", "run persist-save first")
    snap = json.load(open(SNAP))
    now = {}
    for _ in range(30):
        now = {n["name"]: n for n in req("/fleet")[1]}
        if all(k in now and now[k]["status"] in ("ready", "serving", "owner active") for k in snap):
            break
        time.sleep(2)
    kept = {k: (v, now.get(k, {}).get("prefill_tps"), now.get(k, {}).get("prefill_measured")) for k, v in snap.items()}
    ok = all(m for _, _, m in kept.values())
    text, _, _, _ = stream([{"role": "user", "content": "hi"}], 8)
    check("persist-check", ok and text,
          f"after the restart the router remembered (before, after, measured): {kept}; serving again: {bool(text)}")


def t_offline():
    """Guided: a machine disappears mid-answer (Wi-Fi off), then comes back."""
    ns = need_two("offline")
    if not ns:
        return
    local = os.environ.get("FLEET_TEST_LOCAL_MACHINE")        # simulator: name the "router" computer
    here = {local} if local else {x["name"] for x in req("/machines")[1]["machines"]
                                  if x["ip"] in ("127.0.0.1", "::1", "localhost")}
    away = [n for n in ns if n["machine"] not in here]
    if not away:
        return skip("offline", "no copy on another computer to take offline")
    target = away[0]
    m = target["machine"]
    print(f"   An answer will start on {m}. When asked, switch off {m}'s Wi-Fi (or pull its cable).", flush=True)
    out, bg = {}, {"ok": 0, "err": 0, "on": []}
    stop = threading.Event()

    def long_answer():
        try:
            out["r"] = stream([{"role": "user", "content": "Write a long story (about 300 words) about a lighthouse."}],
                              300, {"x-prefer-node": target["name"]})
        except Exception as e:
            out["err"] = str(e)

    def background():                               # other people keep using the fleet meanwhile
        while not stop.is_set():
            try:
                _, notes, _, _ = stream([{"role": "user", "content": "Say hi."}], 8)
                bg["ok"] += 1
                bg["on"].append(machine_of(served_by(notes)))
            except Exception:
                bg["err"] += 1
            time.sleep(2)
    t1 = threading.Thread(target=long_answer)
    t1.start()
    time.sleep(6)
    input(f"\n   >>> NOW switch off Wi-Fi on {m}, then press Enter here ... ")
    t_off = time.time()
    t2 = threading.Thread(target=background, daemon=True)
    t2.start()
    detected = None
    while time.time() - t_off < 90:
        mm = {x["name"]: x for x in req("/machines")[1]["machines"]}
        if m in mm and not mm[m]["online"]:
            detected = time.time() - t_off
            break
        time.sleep(1)
    t1.join(timeout=240)
    text, notes, _, total = out.get("r", ("", [], None, 0))
    switched = any("switched" in n for n in notes)
    time.sleep(6)
    stop.set()
    input(f"\n   >>> Switch {m}'s Wi-Fi back ON, then press Enter here ... ")
    t_on, back = time.time(), None
    while time.time() - t_on < 180:
        st = {x["name"]: x for x in req("/fleet")[1]}.get(target["name"])
        if st and st["status"] in ("ready", "serving"):
            back = time.time() - t_on
            break
        time.sleep(2)
    words = text.split()
    dup = sum(1 for i in range(1, len(words)) if words[i] == words[i - 1] and len(words[i]) > 3)
    ok = (switched and len(words) > 150 and detected is not None and bg["err"] == 0
          and all(x != m for x in bg["on"]) and back is not None)
    check("offline", ok,
          f"{m} went offline mid-answer: answer moved to another machine = {switched}, finished with "
          f"{len(words)} words in {total:.0f}s ({dup} doubled words); router marked {m} offline after "
          f"{detected if detected is None else round(detected)}s; meanwhile {bg['ok']} other requests all "
          f"answered ({bg['err']} errors) by {sorted(set(bg['on']))}; after Wi-Fi came back {m} was "
          f"serving again in {back if back is None else round(back)}s" + ("" if "err" not in out else
                                                                          f"; stream error: {out['err']}"))


TESTS = {"offline": t_offline, "hardware": t_hardware, "predict": t_predict, "kv": t_kv, "priority": t_priority, "hedge": t_hedge,
         "drain": t_drain, "rbac": t_rbac, "metrics": t_metrics, "autoscale": t_autoscale,
         "persist-save": t_persist_save, "persist-check": t_persist_check}
DEFAULT = ["hardware", "predict", "kv", "priority", "hedge", "drain", "rbac", "metrics", "autoscale",
           "persist-save"]

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tests", nargs="*")
    ap.add_argument("--key", required=True, help="admin key")
    ap.add_argument("--router", default="http://127.0.0.1:9000")
    ap.add_argument("--model", default="qwen3b")
    A = ap.parse_args()
    A.router = A.router.rstrip("/")
    for name in A.tests or DEFAULT:
        print(f"--- {name}", flush=True)
        try:
            TESTS[name]()
        except Exception as e:
            check(name, False, f"error: {type(e).__name__}: {e}")
    done = [ok for _, ok, _ in RESULTS if ok is not None]
    print(f"{sum(done)} of {len(done)} passed, {sum(1 for _, ok, _ in RESULTS if ok is None)} skipped")
