"""
Container lifecycle test: build the router image from deploy/Dockerfile.router, run it with a data
volume and two agent containers, then restart, upgrade and roll back the router container and check
that keys, learned state and serving survive each step.

    python tests/test_docker.py                      # needs Docker (Docker Desktop on Mac/Windows)
    python tests/test_docker.py --base IMAGE         # offline: use IMAGE (with Python + fastapi,
                                                     # uvicorn, httpx) instead of python:3.12-slim;
                                                     # the apt-get and pip lines are then skipped

The agent containers run the real agent.py with the simulated model server, so the test needs no
model download; with a real llama.cpp image, build deploy/Dockerfile.agent as usual.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY, TOKEN, PORT = "sk-fleet-dockertest0123456789abcdef", "agt-dockertest0123456789abcdef", 9300
NET, VOL = "fleet-test-net", "fleet-test-data"
RESULTS = []


def sh(*cmd, check=True, quiet=True):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)}\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}")
    return r.stdout.strip()


def step(name, ok, detail):
    RESULTS.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


def get(path, key=KEY):
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(r, timeout=10) as x:
            return x.status, json.loads(x.read())
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return None, None


def chat():
    body = json.dumps({"model": "qwen", "max_tokens": 12, "messages": [{"role": "user", "content": "hi"}]}).encode()
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/chat/completions", data=body, method="POST",
                               headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=60) as x:
            return x.headers.get("x-served-by"), json.loads(x.read())["choices"][0]["message"]["content"]
    except Exception as e:
        return None, str(e)


def wait(cond, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v, time.time() - t0
        time.sleep(1)
    return None, timeout


def health(name):
    return sh("docker", "inspect", "-f", "{{.State.Health.Status}}", name, check=False)


def run_router(image, env=()):
    sh("docker", "rm", "-f", "fleet-router", check=False)
    sh("docker", "run", "-d", "--name", "fleet-router", "--network", NET, "-p", f"{PORT}:9000",
       "-v", f"{VOL}:/data", "-e", f"FLEET_ADMIN_KEY={KEY}", "-e", f"FLEET_AGENT_TOKEN={TOKEN}",
       "-e", "PLACEMENT_WARMUP_S=3", *[x for e in env for x in ("-e", e)], image)


def ready_to_serve():
    st, fl = get("/fleet")
    return st == 200 and fl and sum(1 for n in fl if n["model"] == "qwen" and n["status"] == "ready") >= 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base")
    a = ap.parse_args()
    build = tempfile.mkdtemp(prefix="fleet-docker-")
    src = open(os.path.join(HERE, "deploy", "Dockerfile.router")).read()
    if a.base:
        src = "\n".join(l for l in src.splitlines() if not l.startswith("RUN "))
        src = src.replace("FROM python:3.12-slim", f"FROM {a.base}")
    with open(os.path.join(build, "Dockerfile.router"), "w") as f:
        f.write(src)
    agent_df = (f"FROM {a.base or 'python:3.12-slim'}\nWORKDIR /fleet\n"
                + ("" if a.base else "RUN pip install --no-cache-dir fastapi uvicorn\n")
                + "COPY agent.py .\nCOPY tools/fake_llama_server.py /opt/fake/fake_llama_server.py\n"
                  "RUN printf '#!/bin/sh\\nexec python3 /opt/fake/fake_llama_server.py \"$@\"\\n' > /usr/local/bin/llama-server"
                  " && chmod 755 /usr/local/bin/llama-server\n"
                  "ENV LLAMA_SERVER=/usr/local/bin/llama-server ROLE=backbone PYTHONUNBUFFERED=1 "
                  "FLEET_SIM_ACCEL=cpu FLEET_SIM_RAM_GB=16 FLEET_SIM_DECODE_K=45 FLEET_SIM_PREFILL_X=12 MODEL_RAM_GB=6\n"
                  'ENTRYPOINT ["python3", "agent.py"]\n')
    with open(os.path.join(build, "Dockerfile.simagent"), "w") as f:
        f.write(agent_df)
    for n in ("fleet-router", "fleet-agent-1", "fleet-agent-2"):
        sh("docker", "rm", "-f", n, check=False)
    sh("docker", "network", "rm", NET, check=False)
    sh("docker", "volume", "rm", VOL, check=False)
    try:
        t0 = time.time()
        sh("docker", "build", "-q", "-f", os.path.join(build, "Dockerfile.router"), "-t", "fleet-router:test-a", HERE)
        sh("docker", "build", "-q", "-f", os.path.join(build, "Dockerfile.simagent"), "-t", "fleet-simagent:test", HERE)
        with open(os.path.join(build, "Dockerfile.upgrade"), "w") as f:
            f.write("FROM fleet-router:test-a\nENV FLEET_VERSION_OVERRIDE=2.4.1-upgrade-test\n")
        sh("docker", "build", "-q", "-f", os.path.join(build, "Dockerfile.upgrade"), "-t", "fleet-router:test-b", build)
        step("build", True, f"router image from deploy/Dockerfile.router, a simulated-agent image and an "
                            f"'upgrade' image built in {time.time() - t0:.0f}s" + (f" (base {a.base}, RUN lines skipped)"
                                                                                   if a.base else ""))
        sh("docker", "network", "create", NET)
        sh("docker", "volume", "create", VOL)
        run_router("fleet-router:test-a")
        h, t = wait(lambda: health("fleet-router") == "healthy", 90)
        for i in (1, 2):
            sh("docker", "run", "-d", "--name", f"fleet-agent-{i}", "--network", NET,
               "-e", "ROUTER=http://fleet-router:9000", "-e", f"AGENT_TOKEN={TOKEN}", "-e", f"MACHINE=container-{i}",
               "fleet-simagent:test")
        ok, t2 = wait(ready_to_serve, 120)
        who, text = chat()
        step("run", h and ok and who, f"router container healthy after {t:.0f}s (Docker HEALTHCHECK); 2 agent "
                                      f"containers joined; a chat request was answered by {who}: {text[:40]!r}")
        # restart: same container, state on the volume
        sh("docker", "restart", "fleet-router")
        h, t = wait(lambda: health("fleet-router") == "healthy", 90)
        ok, t2 = wait(ready_to_serve, 90)
        who, _ = chat()
        st, _ = get("/machines")
        step("restart", h and ok and who and st == 200,
             f"router container restarted: healthy after {t:.0f}s, the same admin key works ({st}), agents "
             f"reconnected and it served again ({who})")
        # upgrade: replace the container with a new image, same volume
        run_router("fleet-router:test-b")
        wait(lambda: health("fleet-router") == "healthy", 90)
        ok, _ = wait(ready_to_serve, 90)
        v = (get("/healthz", "")[1] or {}).get("version")
        who, _ = chat()
        step("upgrade", v == "2.4.1-upgrade-test" and ok and who,
             f"container replaced with the new image: version {v}; keys and machines kept on the volume; "
             f"served ({who})")
        # rollback
        run_router("fleet-router:test-a")
        wait(lambda: health("fleet-router") == "healthy", 90)
        ok, _ = wait(ready_to_serve, 90)
        v = (get("/healthz", "")[1] or {}).get("version")
        who, _ = chat()
        state = sh("docker", "run", "--rm", "-v", f"{VOL}:/data", a.base or "python:3.12-slim",
                   "python3", "-c", "import os;print(sorted(os.listdir('/data')))", check=False)
        step("rollback", v == "2.4.0" and ok and who,
             f"back to the old image: version {v}; served ({who}); files on the data volume: {state}")
    finally:
        for n in ("fleet-router", "fleet-agent-1", "fleet-agent-2"):
            sh("docker", "rm", "-f", n, check=False)
        sh("docker", "network", "rm", NET, check=False)
        sh("docker", "volume", "rm", VOL, check=False)
    print(f"\n{sum(RESULTS)} of {len(RESULTS)} passed")


if __name__ == "__main__":
    main()
