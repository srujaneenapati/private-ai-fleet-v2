"""
Install lifecycle test for the Fleet Helper service, run ON the machine being tested (Mac or Windows):
install -> running and seen by the router -> crash -> restarts by itself -> upgrade -> rollback ->
uninstall -> gone -> reinstall (so the machine stays in the fleet afterwards).

    Mac:  python3 tests/test_install.py --key sk-fleet-ADMIN
    PC:   python tests/test_install.py --key sk-fleet-ADMIN --router http://MAC-IP:9000

The machine must already be paired (it joined through Invite + Allow). About 3 minutes.
A real reboot is the one step it cannot do: after it passes, restart the computer once and check
the dashboard shows the machine again without touching it.
"""
import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT = os.path.join(HERE, "agent.py")
PID = os.path.join(HERE, "agent.pid")
RESULTS = []


def step(name, ok, detail):
    RESULTS.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


def machine_name():
    try:
        return json.load(open(os.path.join(HERE, "agent_state.json")))["machine"]
    except Exception:
        return os.environ.get("MACHINE") or re.sub(r"[^a-z0-9_-]+", "-",
                                                   socket.gethostname().split(".")[0].lower()).strip("-")


def router_view(a, name):
    r = urllib.request.Request(a.router + "/machines", headers={"Authorization": f"Bearer {a.key}"})
    try:
        ms = json.loads(urllib.request.urlopen(r, timeout=5).read())["machines"]
        return next((m for m in ms if m["name"] == name), None)
    except Exception:
        return None


def pid():
    try:
        p = int(open(PID).read().strip())
    except (OSError, ValueError):
        return None
    return p if alive(p) else None


def alive(p):
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {p}", "/NH"], capture_output=True, text=True).stdout
        return str(p) in out
    try:
        os.kill(p, 0)
        return True
    except OSError:
        return False


def kill(p):
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(p)], capture_output=True)   # not /T: models get orphaned
    else:                                                                         # like a real crash
        os.kill(p, signal.SIGKILL)


def wait(cond, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v, time.time() - t0
        time.sleep(1)
    return None, timeout


def service(arg):
    return subprocess.run([sys.executable, AGENT, arg], cwd=HERE, capture_output=True, text=True)


def startup_entry():
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/LaunchAgents/com.privatefleet.agent.plist")
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs",
                        "Startup", "Private AI Fleet Helper.vbs")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key", required=True)
    ap.add_argument("--router", default="http://127.0.0.1:9000")
    a = ap.parse_args()
    a.router = a.router.rstrip("/")
    if sys.platform not in ("darwin", "win32"):
        sys.exit("This test is for the Mac and Windows services. Linux uses deploy/k8s or systemd.")
    name = machine_name()
    if not os.path.exists(os.path.join(HERE, "agent_state.json")):
        sys.exit("Pair this machine first (Invite + Allow), then run this test.")
    with open(AGENT) as f:
        original = f.read()
    version = re.search(r'AGENT_VERSION = "([^"]+)"', original).group(1)
    backup = AGENT + ".install-test-backup"
    shutil.copy(AGENT, backup)
    print(f"testing the service on '{name}' (agent {version}); router {a.router}\n", flush=True)
    try:
        # 1. install
        out = service("--install-service")
        p1, t = wait(pid, 40)
        seen, t2 = wait(lambda: (router_view(a, name) or {}).get("online") and router_view(a, name), 40)
        step("install", out.returncode == 0 and p1 and seen and os.path.exists(startup_entry()),
             f"service started (pid {p1}) in {t:.0f}s; router sees '{name}' online, version "
             f"{(seen or {}).get('version')}; start-at-login entry {startup_entry()} exists: "
             f"{os.path.exists(startup_entry())}" + ("" if out.returncode == 0 else f"; {out.stderr[-300:]}"))
        # 2. crash -> restarts by itself
        kill(p1)
        p2, t = wait(lambda: (pid() if pid() and pid() != p1 else None), 60)
        back, t3 = wait(lambda: (router_view(a, name) or {}).get("online") and router_view(a, name), 60)
        step("crash-restart", p2 and back, f"killed pid {p1}; a new copy (pid {p2}) started by itself after "
                                            f"{t:.0f}s and the router saw it online again")
        # 3. upgrade: a new agent.py, picked up on the next restart
        with open(AGENT, "w") as f:
            f.write(original.replace(f'AGENT_VERSION = "{version}"', 'AGENT_VERSION = "upgrade-test"'))
        kill(pid() or p2)
        up, t = wait(lambda: (router_view(a, name) or {}).get("version") == "upgrade-test", 90)
        step("upgrade", bool(up), f"new agent.py in place; after a restart the router reports version "
                                  f"'upgrade-test' ({t:.0f}s)")
        # 4. rollback
        shutil.copy(backup, AGENT)
        kill(pid())
        down, t = wait(lambda: (router_view(a, name) or {}).get("version") == version, 90)
        step("rollback", bool(down), f"old agent.py restored; router reports version {version} again ({t:.0f}s)")
        # 5. uninstall
        last = pid()
        service("--uninstall-service")
        time.sleep(12)
        gone = pid() is None and not (last and alive(last))
        step("uninstall", gone and not os.path.exists(startup_entry()),
             f"no helper process left: {gone}; start-at-login entry removed: {not os.path.exists(startup_entry())}")
    finally:
        shutil.copy(backup, AGENT)
        os.remove(backup)
        out = service("--install-service")              # leave the machine in the fleet
        p, _ = wait(pid, 40)
        print(f"\nreinstalled so this machine stays in the fleet (pid {p}).", flush=True)
    print(f"\n{sum(bool(r) for r in RESULTS)} of {len(RESULTS)} passed. Last manual check: restart this computer "
          f"once and confirm '{name}' comes back on the dashboard by itself.")


if __name__ == "__main__":
    main()
