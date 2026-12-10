"""
Run a whole simulated fleet on ONE computer: a router plus N simulated machines,
each with its own agent and simulated llama-server. Uses the real router and the
real agent code; only the hardware and the models are simulated.

    python tools/simulate_fleet.py --machines 10
    python tools/simulate_fleet.py --machines 6 --mix apple:2,nvidia:1,cpu:3 --bonus 3

It uses port 9100 and discovery port 9199, so it never disturbs a real fleet on 9000.
Open the printed dashboard address, paste the printed admin key. Ctrl+C stops everything.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request

CODE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE = os.path.join(CODE, "tools", "fake_llama_server.py")

PROFILES = {   # decode K (tok/s x GB), prefill multiplier, RAM GB; calibrated on the first real fleet
    "apple":  {"accel": "apple",    "k": 45,  "x": 12, "ram": 16},
    "nvidia": {"accel": "nvidia:8", "k": 140, "x": 25, "ram": 32},
    "cpu":    {"accel": "cpu",      "k": 17,  "x": 6,  "ram": 16},
}


def parse_mix(mix, n):
    if not mix:
        cycle = ["apple", "cpu", "nvidia", "cpu"]
        return [cycle[i % len(cycle)] for i in range(n)]
    out = []
    for part in mix.split(","):
        kind, _, count = part.partition(":")
        out += [kind.strip()] * int(count or 1)
    return out[:n] if n else out


def trust_cert(cert_path):
    """Make urllib in this process trust the fleet's self-signed certificate (tests only)."""
    import ssl
    ctx = ssl.create_default_context(cafile=cert_path)
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx)))


def http(method, url, key=None, body=None, timeout=5):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {key}"} if key else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


class SimFleet:
    def __init__(self, machines=4, mix=None, bonus=0, port=9100, workdir="sim_run", deployments=None,
                 owner="600,60", router_env=None, stall_every=0, quiet=True, labels=None,
                 seam_repeat=False, tls=False, ha=False, popups=None):
        self.port, self.dir, self.procs = port, os.path.abspath(workdir), []
        scheme = "https" if tls else "http"
        self.url = f"{scheme}://127.0.0.1:{port}"
        self.standby_url = f"{scheme}://127.0.0.1:{port + 1}" if ha else None
        if os.path.exists(self.dir):
            shutil.rmtree(self.dir)
        os.makedirs(self.dir)
        self.tls = tls
        if tls:                                     # the router's own tls-setup: fleet CA + router certificate
            subprocess.run([sys.executable, os.path.join(CODE, "router.py"), "tls-setup"], check=True,
                           env={**os.environ, "FLEET_DIR": self.dir}, capture_output=True)
            trust_cert(os.path.join(self.dir, "tls", "ca.pem"))
            self.ca_fp = open(os.path.join(self.dir, "tls", "fleet_ca_sha256.txt")).read().strip()
        if deployments:
            with open(os.path.join(self.dir, "deployments.json"), "w") as f:
                json.dump(deployments, f, indent=2)
        # router
        self.router_env = {**os.environ, "FLEET_DIR": self.dir, "ROUTER_PORT": str(port), "DISCOVERY_PORT": "9199",
                           "FLEET_PRINT_SECRETS": "1", **(router_env or {})}
        def issued(name, dest):                     # tls-issue on the main router, then "copy it over"
            subprocess.run([sys.executable, os.path.join(CODE, "router.py"), "tls-issue", name, "--san", "127.0.0.1"],
                           check=True, env={**os.environ, "FLEET_DIR": self.dir}, capture_output=True)
            shutil.copytree(os.path.join(self.dir, "tls-issued", name), os.path.join(dest, "tls"))

        plain = {} if tls else {"HA_ALLOW_PLAINTEXT": "1"}
        # HA ports: in TLS mode votes/state use a separate mutual-TLS port on each router
        self.ha_a = f"{scheme}://127.0.0.1:{port + 10}" if tls else self.url
        self.ha_b = (f"{scheme}://127.0.0.1:{port + 11}" if tls else self.standby_url) if ha else None
        if ha:                                      # witness first: the third voter
            self.witness_url = f"{scheme}://127.0.0.1:{port + 2}"
            wdir = os.path.join(self.dir, "witness")
            os.makedirs(wdir)
            if tls:
                issued("witness", wdir)
            self._witness_args = ([sys.executable, "-u", os.path.join(CODE, "router.py"), "witness"],
                                  {**os.environ, "FLEET_DIR": wdir, "HA_TOKEN": "sim-ha-token",
                                   "WITNESS_PORT": str(port + 2), **plain}, wdir)
            self.witness = self._spawn(*self._witness_args, "witness.log")
            time.sleep(1.5)
            self.router_env.update(HA_PEER=self.ha_b, HA_TOKEN="sim-ha-token", HA_PRIMARY="1",
                                   HA_WITNESS=self.witness_url, HA_TEST_HOOKS="1", HA_ID="router-A",
                                   HA_PORT=str(port + 10), **plain)
        self._start_router("w")
        self.admin_key = self.agent_token = None
        for _ in range(100):
            time.sleep(0.2)
            text = open(os.path.join(self.dir, "router.log")).read()
            k, t = re.search(r"sk-fleet-[\w-]+", text), re.search(r"agt-[\w-]+", text)
            if k and t and "router starting" in text:
                self.admin_key, self.agent_token = k.group(0), t.group(0)
                break
        if not self.admin_key:
            raise RuntimeError("router did not start; see " + os.path.join(self.dir, "router.log"))
        with open(os.path.join(self.dir, "admin.key"), "w") as f:
            f.write(self.admin_key)
        if ha:                                      # standby router: its own folder, copies the active one
            sdir = os.path.join(self.dir, "standby")
            os.makedirs(sdir)
            if tls:
                shutil.copytree(os.path.join(self.dir, "tls"), os.path.join(sdir, "tls"))
            senv = {**os.environ, "FLEET_PRINT_SECRETS": "1", "FLEET_DIR": sdir, "ROUTER_PORT": str(port + 1), "DISCOVERY_PORT": "9199",
                    **(router_env or {}), "HA_PEER": self.ha_a, "HA_TOKEN": "sim-ha-token",
                    "HA_WITNESS": self.witness_url, "HA_TEST_HOOKS": "1", "HA_ID": "router-B",
                    "HA_PORT": str(port + 11), **plain}
            self._standby_args = ([sys.executable, "-u", os.path.join(CODE, "router.py")], senv, sdir)
            self.standby = self._spawn(*self._standby_args, "router.log")
            time.sleep(3)
        # llama-server stand-in for this operating system
        if sys.platform == "win32":
            wrapper = os.path.join(self.dir, "fake-llama-server.cmd")
            with open(wrapper, "w") as f:
                f.write(f'@"{sys.executable}" "{FAKE}" %*\r\n')
        else:
            wrapper = os.path.join(self.dir, "fake-llama-server")
            with open(wrapper, "w") as f:
                f.write(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
            os.chmod(wrapper, 0o755)
        # machines
        kinds = parse_mix(mix, machines)
        self.machines = []
        for i, kind in enumerate(kinds):
            prof = PROFILES[kind]
            name = f"sim-{kind}-{i + 1}"
            role = "bonus" if i >= len(kinds) - bonus else "backbone"
            mdir = os.path.join(self.dir, name)
            os.makedirs(mdir)
            shutil.copy(os.path.join(CODE, "agent.py"), mdir)
            routers = self.url + ("," + self.standby_url if ha else "")
            aenv = {**os.environ, "ROUTER": routers, "AGENT_TOKEN": self.agent_token, "MACHINE": name,
                    "ROLE": role, "LLAMA_SERVER": wrapper, "DISCOVERY_PORT": "9199",
                    "AGENT_FIRST_PORT": str(18100 + 20 * i), "FLEET_SIM_ACCEL": prof["accel"],
                    "FLEET_SIM_RAM_GB": str(prof["ram"]), "FLEET_SIM_DECODE_K": str(prof["k"]),
                    "FLEET_SIM_PREFILL_X": str(prof["x"]), "IDLE_NEEDED_S": "5"}
            if role == "bonus":
                aenv["FLEET_SIM_OWNER"] = owner
            if popups is not None:                  # Fleet Helper mode: no shared token, wait for an invite
                aenv.pop("AGENT_TOKEN", None)
                aenv.pop("ROLE", None)
                aenv["FLEET_SIM_POPUP"] = popups.get(name, "none")
            if stall_every:
                aenv["FLEET_SIM_STALL_EVERY"] = str(stall_every)
            if seam_repeat:
                aenv["FLEET_SIM_SEAM_REPEAT"] = "1"
            if labels and name in labels:
                aenv["LABELS"] = labels[name]
            if tls:                                 # agents get ONLY the CA fingerprint, out of band
                aenv["FLEET_CA_SHA256"] = self.ca_fp
                aenv["FLEET_REQUIRE_VERIFIED_TLS"] = "1"
            log = open(os.path.join(mdir, "agent.log"), "w")
            self.procs.append(subprocess.Popen([sys.executable, "-u", os.path.join(mdir, "agent.py")],
                                               cwd=mdir, env=aenv, stdout=log, stderr=subprocess.STDOUT))
            self.machines.append({"name": name, "kind": kind, "role": role})
        if not quiet:
            print(f"started router + {len(kinds)} simulated machines in {self.dir}")

    def _start_router(self, mode):
        out = open(os.path.join(self.dir, "router.log"), mode)
        proc = subprocess.Popen([sys.executable, "-u", os.path.join(CODE, "router.py")],
                                env=self.router_env, stdout=out, stderr=subprocess.STDOUT)
        if self.procs:
            self.procs[0] = proc
        else:
            self.procs.append(proc)

    def restart_router(self):
        """Stop only the router (agents and models keep running), then start it again."""
        self.procs[0].terminate()
        self.procs[0].wait(timeout=10)
        self._start_router("a")
        for _ in range(50):
            time.sleep(0.2)
            try:
                http("GET", self.url + "/healthz")
                return
            except Exception:
                pass

    def nodes(self):
        return http("GET", self.url + "/fleet", self.admin_key)

    def wait_ready(self, count, timeout=90):
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                ready = [n for n in self.nodes() if n["status"] in ("ready", "serving")
                         and n["speed_curve"]]
                if len(ready) >= count:
                    return ready
            except Exception:
                pass
            time.sleep(1)
        raise RuntimeError(f"only {len(ready) if 'ready' in dir() else 0} of {count} nodes became ready")

    def _spawn(self, cmd, env, cwd, logname, mode="w"):
        return subprocess.Popen(cmd, env=env, stdout=open(os.path.join(cwd, logname), mode),
                                stderr=subprocess.STDOUT)

    def crash_restart(self, which, delete_state=False):
        """kill -9 the witness or the standby router and start it again at once (fault injection).
        delete_state=True also deletes its vote file, as if its disk had been lost."""
        proc, args, logname, state = ((self.witness, self._witness_args, "witness.log", "witness_state.json")
                                      if which == "witness" else
                                      (self.standby, self._standby_args, "router.log", "ha_voter_state.json"))
        proc.kill()
        proc.wait()
        if delete_state:
            try:
                os.remove(os.path.join(args[2], state))
            except OSError:
                pass
        new = self._spawn(*args, logname, mode="a")
        if which == "witness":
            self.witness = new
        else:
            self.standby = new

    def kill_router(self):
        """Stop the (primary) router and leave it stopped: for the standby takeover test."""
        self.procs[0].terminate()
        self.procs[0].wait(timeout=10)

    def stop(self):
        for extra in (getattr(self, "standby", None), getattr(self, "witness", None)):
            if extra and extra.poll() is None:
                extra.terminate()
        for p in reversed(self.procs):
            if p.poll() is None:
                if sys.platform == "win32":      # also stop the simulated llama-servers it started
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
                else:
                    p.terminate()                # the agent stops its own model servers on exit
        deadline = time.time() + 10
        for p in self.procs:
            try:
                p.wait(timeout=max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--machines", type=int, default=4)
    ap.add_argument("--mix", default=None, help="e.g. apple:2,nvidia:1,cpu:3")
    ap.add_argument("--bonus", type=int, default=0, help="how many of the machines have an owner who comes and goes")
    ap.add_argument("--owner", default="120,30", help="mean seconds away, mean seconds at the machine")
    ap.add_argument("--port", type=int, default=9100)
    a = ap.parse_args()
    fleet = SimFleet(a.machines, a.mix, a.bonus, a.port, owner=a.owner, quiet=False)
    print(f"\n  Dashboard:  {fleet.url}/        Chat: {fleet.url}/chat")
    print(f"  Admin key:  {fleet.admin_key}\n")
    print("  Waiting for the simulated models to come up...")
    try:
        fleet.wait_ready(min(2, a.machines))
        print("  Ready. Press Ctrl+C to stop the simulated fleet.\n")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        fleet.stop()
        print("stopped")


if __name__ == "__main__":
    main()
