"""
Device agent - step 8.

Runs on EVERY machine in the fleet. It:
  1. FINDS the router on the local network by itself and asks to join
     (the admin approves it on the dashboard; the approval is remembered)
  2. tells the router whether this machine may take AI work right now
     - role "bonus":    only while the owner is away and it is plugged in
     - role "backbone": always (a machine dedicated to the fleet)
     The admin chooses the role when approving.
  3. reports the machine's memory, so the router knows which models fit
  4. starts and stops llama-server to run exactly the models the router assigns
  5. protects each llama-server with a random private key, so nobody on the
     network can use the models without going through the router

Only the Python standard library is used: nothing to pip install.

EASIEST: double-click "Join Fleet.command" (Mac) or "Join Fleet.bat" (Windows).
Or run:   python agent.py

The first time, it shows a 4-digit code; approve the machine on the dashboard.
After that it connects by itself every time.

Optional settings (environment variables), normally not needed:
    MACHINE         this machine's name (default: its computer name)
    ROUTER          router address, if automatic discovery cannot find it
    AGENT_TOKEN     shared token: join without approval (older setup)
    ROLE            bonus or backbone, only with AGENT_TOKEN (otherwise the admin decides)
    IDLE_NEEDED_S   seconds without input before a bonus machine is used (default 30)
    MODEL_RAM_GB    memory the fleet may use for models (default: half of this machine's RAM)
    LLAMA_SERVER    full path to llama-server if it is not found automatically
"""

import atexit
import glob
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

AGENT_VERSION = "2.4.0"
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "agent_state.json")      # remembers the approval
LOG_DIR = os.path.join(HERE, "agent_logs")
DISCOVERY_PORT = int(os.environ.get("DISCOVERY_PORT", "9099"))

# ROUTER may list several routers ("https://a:9000,https://b:9000") for an active/standby pair:
# the agent talks to whichever one says it is active, and moves when that changes.
def _router_setting():
    """ROUTER from the environment, else router.txt (put there by the join page's download)."""
    if os.environ.get("ROUTER"):
        return os.environ["ROUTER"]
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "router.txt")) as f:
            return f.read().strip()
    except OSError:
        return ""


ROUTERS = [u.strip().rstrip("/") for u in _router_setting().split(",") if u.strip()]
ROUTER_FROM_FILE = bool(ROUTERS) and not os.environ.get("ROUTER")   # a hint only: still search if it moves
ROUTER = ROUTERS[0] if ROUTERS else ""
TOKEN = os.environ.get("AGENT_TOKEN", "")
SHARED_TOKEN_MODE = bool(TOKEN)                           # older setup: no approval needed
MACHINE = os.environ.get("MACHINE", "") or re.sub(r"[^a-z0-9_-]+", "-",
                                                  socket.gethostname().split(".")[0].lower()).strip("-")
ROLE = os.environ.get("ROLE", "bonus").lower()            # the admin's choice replaces this
IDLE_NEEDED_S = float(os.environ.get("IDLE_NEEDED_S", "30"))
CHECK_EVERY_S = 0.25
HEARTBEAT_EVERY_S = 1.0
FIRST_PORT = int(os.environ.get("AGENT_FIRST_PORT", "8100"))
SECRET = "nk-" + secrets.token_urlsafe(24)   # private key for this machine's llama-servers

if ROLE not in ("bonus", "backbone"):
    sys.exit("ROLE must be 'bonus' or 'backbone'.")


def find_llama():
    """llama-server's location: PATH first, then the usual install places."""
    found = os.environ.get("LLAMA_SERVER") or shutil.which("llama-server")
    if found:
        return found
    places = ["/opt/homebrew/bin/llama-server", "/usr/local/bin/llama-server"]
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        places += glob.glob(os.path.join(local, "Microsoft", "WinGet", "Links", "llama-server.exe"))
        places += glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "ggml.llamacpp*", "llama-server.exe"))
        places += glob.glob(r"C:\llama\**\llama-server.exe", recursive=True)
    return next((p for p in places if os.path.isfile(p)), None)


LLAMA = find_llama()


def now() -> str:
    return time.strftime("%H:%M:%S")


# ---------------------------------------------------------------------------
# 1. Machine facts: idle time, power, memory, heat
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    import ctypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_uint), ("BatteryFullLifeTime", ctypes.c_uint)]

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    _user32, _kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    _kernel32.GetTickCount.restype = ctypes.c_uint

    def idle_seconds() -> float:
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        _user32.GetLastInputInfo(ctypes.byref(info))
        return ((_kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0

    def on_wall_power() -> bool:
        st = SYSTEM_POWER_STATUS()
        _kernel32.GetSystemPowerStatus(ctypes.byref(st))
        return st.ACLineStatus != 0          # 0 = battery; 1 = plugged in; 255 = desktop/unknown

    def ram_total_gb() -> float:
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(st)
        _kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        return st.ullTotalPhys / 1024 ** 3

    def thermal_state():
        return None   # no simple built-in API; the router detects slowdowns from speed instead

elif sys.platform == "darwin":

    def idle_seconds() -> float:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True).stdout
        m = re.search(r'"HIDIdleTime" = (\d+)', out)
        return int(m.group(1)) / 1e9 if m else 0.0

    def on_wall_power() -> bool:
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout
        return "AC Power" in out

    def ram_total_gb() -> float:
        out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout
        return int(out.strip()) / 1024 ** 3

    def thermal_state():
        out = subprocess.run(["pmset", "-g", "therm"], capture_output=True, text=True).stdout
        m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", out)
        if m and int(m.group(1)) < 100:
            return f"CPU limited to {m.group(1)}%"
        m = re.search(r"(thermal|performance) warning level set to (\d+)", out, re.I)
        return f"{m.group(1).lower()} warning level {m.group(2)}" if m else None

else:   # Linux: supported as a backbone machine (no idle detection)
    # no idle detection on Linux: a Linux machine is always treated as backbone

    def idle_seconds() -> float:
        return 1e9

    def on_wall_power() -> bool:
        return True

    def ram_total_gb() -> float:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024 ** 3

    def thermal_state():
        return None


SIM = {k[10:].lower(): v for k, v in os.environ.items() if k.startswith("FLEET_SIM_")}   # simulator hooks


def ram_free_gb():
    """Memory available to new programs right now."""
    try:
        if sys.platform == "win32":
            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(st)
            _kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return st.ullAvailPhys / 1024 ** 3
        if sys.platform == "darwin":
            out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
            page = int(re.search(r"page size of (\d+)", out).group(1))
            pages = lambda name: int((re.search(rf"{name}:\s+(\d+)", out) or [0, 0])[1])
            return (pages("Pages free") + pages("Pages inactive") + pages("Pages speculative")) * page / 1024 ** 3
        with open("/proc/meminfo") as f:
            m = re.search(r"MemAvailable:\s+(\d+) kB", f.read())
        return int(m.group(1)) / 1024 ** 2 if m else None
    except Exception:
        return None


def detect_accelerator():
    """Apple Silicon (unified memory), NVIDIA GPU (own VRAM) or CPU. Integrated GPUs are
    reported for information; llama.cpp's standard builds run on the CPU there."""
    if SIM.get("accel"):                                   # e.g. "nvidia:8", "apple", "cpu"
        kind, _, gb = SIM["accel"].partition(":")
        a = {"type": kind, "name": f"simulated {kind}"}
        if kind == "nvidia":
            a.update(vram_total_gb=float(gb or 8), vram_free_gb=float(gb or 8))
        return a
    if sys.platform == "darwin":
        brand = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip()
        if "Apple" in brand:
            return {"type": "apple", "name": brand.replace("Apple ", "")}
        return {"type": "cpu", "name": brand}
    smi = shutil.which("nvidia-smi") or (r"C:\Windows\System32\nvidia-smi.exe" if sys.platform == "win32" else None)
    if smi and os.path.exists(smi) or shutil.which("nvidia-smi"):
        try:
            out = subprocess.run([smi or "nvidia-smi", "--query-gpu=name,memory.total,memory.free",
                                  "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5).stdout
            name, total, free = [x.strip() for x in out.strip().splitlines()[0].split(",")]
            return {"type": "nvidia", "name": name, "vram_total_gb": round(int(total) / 1024, 1),
                    "vram_free_gb": round(int(free) / 1024, 1)}
        except Exception:
            pass
    igpu = None
    if sys.platform == "win32":
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "(Get-CimInstance Win32_VideoController).Name"],
                                 capture_output=True, text=True, timeout=10).stdout
            igpu = ", ".join(x.strip() for x in out.splitlines() if x.strip()) or None
        except Exception:
            pass
    return {"type": "cpu", "name": f"{os.cpu_count()} CPU threads", **({"igpu": igpu} if igpu else {})}


RAM_GB = float(SIM.get("ram_gb") or round(ram_total_gb(), 1))
BUDGET_GB = float(os.environ.get("MODEL_RAM_GB") or round(RAM_GB * 0.5, 1))
ACCEL = detect_accelerator()
LABELS = [x.strip() for x in os.environ.get("LABELS", "").split(",") if x.strip()]
_accel_checked = {"t": time.time()}


def accel_now():
    """Refresh free VRAM every 30 s on NVIDIA machines (other programs use the GPU too)."""
    global ACCEL
    if ACCEL["type"] == "nvidia" and not SIM.get("accel") and time.time() - _accel_checked["t"] > 30:
        ACCEL, _accel_checked["t"] = detect_accelerator(), time.time()
    return ACCEL


def memory_pressure():
    if SIM.get("mem_pressure"):
        return float(SIM["mem_pressure"])
    free = ram_free_gb()
    return round(1 - free / RAM_GB, 3) if free is not None and RAM_GB else None


# simulated owner: alternates "away" and "at the machine" periods (seconds, random around the mean)
_sim_owner = {"away": True, "until": 0.0}


def sim_idle_seconds():
    import random
    away_mean, present_mean = (float(x) for x in SIM.get("owner", "600,60").split(","))
    now_ = time.time()
    if now_ >= _sim_owner["until"]:
        _sim_owner["away"] = not _sim_owner["away"]
        mean = away_mean if _sim_owner["away"] else present_mean
        _sim_owner["until"] = now_ + random.expovariate(1 / mean)
        _sim_owner["since"] = now_
    return (now_ - _sim_owner.get("since", now_) + IDLE_NEEDED_S) if _sim_owner["away"] else 0.0


if SIM.get("owner"):
    idle_seconds = sim_idle_seconds                        # noqa: F811
    on_wall_power = lambda: True                            # noqa: E731
if SIM.get("thermal"):
    thermal_state = lambda: SIM["thermal"]                  # noqa: E731
_thermal = {"value": None, "checked": 0.0}


def thermal_cached():
    if time.time() - _thermal["checked"] > 10:
        try:
            _thermal["value"] = thermal_state()
        except Exception:
            _thermal["value"] = None
        _thermal["checked"] = time.time()
    return _thermal["value"]


LAST = {"idle_s": None}


def decide():
    """May this machine take AI work right now?"""
    if ROLE == "backbone":
        return True, "backbone: always available"
    idle = idle_seconds()
    LAST["idle_s"] = round(min(idle, 1e7), 1)
    if idle >= 1e8:
        return True, "always available (no idle detection on this system)"
    if not on_wall_power():
        return False, "on battery"
    if idle < IDLE_NEEDED_S:
        return False, f"owner active (idle {idle:.0f}s)"
    return True, f"owner away {idle:.0f}s"


# ---------------------------------------------------------------------------
# 2. Running llama-server processes to match the router's plan
# ---------------------------------------------------------------------------
RUNNING = {}     # model -> {"proc", "port", "hf", "started"}
TROUBLE = {}     # model -> {"fails", "retry_at"}: backoff after crashes


def free_port() -> int:
    used = {r["port"] for r in RUNNING.values()}
    port = FIRST_PORT
    while True:
        if port not in used:
            with socket.socket() as s:
                try:
                    s.bind(("0.0.0.0", port))
                    return port
                except OSError:
                    pass
        port += 1


def start_model(d: dict) -> None:
    model = d["model"]
    t = TROUBLE.get(model)
    if t and time.time() < t["retry_at"]:
        return                                   # crashed recently: wait before retrying
    port = free_port()
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f"{model}.log")
    cmd = [LLAMA, "-hf", d["hf"], "-c", str(d.get("ctx", 4096)), "-ngl", str(d.get("ngl", 0)),
           "--host", "0.0.0.0", "--port", str(port), "--api-key", SECRET]
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    with open(log_path, "ab") as logf:
        proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=flags)
    RUNNING[model] = {"proc": proc, "port": port, "hf": d["hf"], "ngl": d.get("ngl", 0), "started": time.time()}
    print(f"{now()} START {model} on port {port} (first start may download it; log: {log_path})", flush=True)


def stop_model(model: str, why: str) -> None:
    r = RUNNING.pop(model, None)
    if not r:
        return
    if r["proc"].poll() is None:
        r["proc"].terminate()
        try:
            r["proc"].wait(timeout=10)
        except subprocess.TimeoutExpired:
            r["proc"].kill()
    print(f"{now()} STOP  {model} ({why})", flush=True)


def reconcile(desired: list) -> None:
    want = {d["model"]: d for d in desired}
    for model in list(RUNNING):
        r = RUNNING[model]
        if r["proc"].poll() is not None:          # crashed or exited by itself
            code = r["proc"].returncode
            RUNNING.pop(model)
            t = TROUBLE.setdefault(model, {"fails": 0, "retry_at": 0})
            t["fails"] += 1
            wait = min(300, 10 * 2 ** (t["fails"] - 1))
            t["retry_at"] = time.time() + wait
            print(f"{now()} {model} exited (code {code}); retry in {wait}s - see agent_logs/{model}.log",
                  flush=True)
        elif model not in want or want[model]["hf"] != r["hf"] or want[model].get("ngl", 0) != r.get("ngl", 0):
            stop_model(model, "router no longer assigns it here")
    for model, d in want.items():
        if model not in RUNNING:
            start_model(d)
    for model, r in RUNNING.items():              # healthy for 2 minutes: forget old crashes
        if model in TROUBLE and time.time() - r["started"] > 120:
            TROUBLE.pop(model)


def stop_all(*_):
    for model in list(RUNNING):
        stop_model(model, "agent shutting down")


atexit.register(stop_all)
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))


# ---------------------------------------------------------------------------
# 3. Finding the router and joining the fleet
# ---------------------------------------------------------------------------
class NotApproved(Exception):
    """The router no longer accepts this machine: ask to join again."""


PINS_FILE = os.path.join(HERE, "agent_tls_pins.json")


class PinMismatch(Exception):
    pass


def _pins():
    try:
        with open(PINS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


CA_FILE = os.environ.get("FLEET_CA_FILE") or os.path.join(HERE, "fleet_ca.pem")
CA_FP_FILE = os.path.join(HERE, "fleet_ca_sha256.txt")
REQUIRE_VERIFIED = os.environ.get("FLEET_REQUIRE_VERIFIED_TLS") == "1"


def _expected_ca_fp():
    fp = os.environ.get("FLEET_CA_SHA256", "")
    if not fp and os.path.exists(CA_FP_FILE):
        fp = open(CA_FP_FILE).read()
    return "".join(c for c in fp.lower() if c in "0123456789abcdef")


def _bootstrap_ca(u):
    """Only the CA FINGERPRINT was given out of band: download the CA certificate and keep it only
    if its SHA-256 matches. A man in the middle cannot produce a CA with the same fingerprint."""
    import hashlib
    import hmac
    import http.client
    import ssl
    expected = _expected_ca_fp()
    if len(expected) != 64:
        return False
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # integrity comes from the fingerprint
    conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=5, context=ctx)
    try:
        conn.request("GET", "/fleet-ca.pem")
        pem = conn.getresponse().read().decode()
    finally:
        conn.close()
    got = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    if not hmac.compare_digest(got, expected):
        raise PinMismatch(f"the router offered a CA with fingerprint {got[:16]}..., not the expected "
                          f"{expected[:16]}...: refusing (someone may be intercepting this network)")
    with open(CA_FILE, "w") as f:
        f.write(pem)
    print(f"{now()} fleet CA verified against the fingerprint you were given and saved: {CA_FILE}", flush=True)
    return True


def http_json(method: str, url: str, body=None, headers=None, timeout=2.0):
    """JSON over HTTP or HTTPS. HTTPS trust, strongest first:
      1. fleet_ca.pem (given out of band, or bootstrapped from its fingerprint): the router's
         certificate must be signed by the fleet CA, from the very first connection;
      2. otherwise trust on first use (pin the first certificate seen), with a warning.
         FLEET_REQUIRE_VERIFIED_TLS=1 forbids this fallback."""
    import hashlib
    import http.client
    import ssl
    from urllib.parse import urlparse
    u = urlparse(url)
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    if u.scheme == "https":
        if not os.path.exists(CA_FILE) and _expected_ca_fp():
            _bootstrap_ca(u)
        if os.path.exists(CA_FILE):
            ctx = ssl.create_default_context(cafile=CA_FILE)
            ctx.check_hostname = False                  # addresses change; the private CA is the identity
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout, context=ctx)
            try:
                conn.connect()
            except ssl.SSLCertVerificationError as e:
                raise PinMismatch(f"the router at {u.hostname}:{u.port} has a certificate NOT signed by the fleet "
                                  f"CA ({e.verify_message}): refusing")
        else:
            if REQUIRE_VERIFIED:
                raise PinMismatch("no fleet CA or CA fingerprint given and FLEET_REQUIRE_VERIFIED_TLS=1: refusing "
                                  "to trust the router's certificate on first sight")
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE      # identity checked by the pin below
            conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout, context=ctx)
            conn.connect()
            fp = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
            pins, host = _pins(), f"{u.hostname}:{u.port}"
            if host not in pins:
                pins[host] = fp
                with open(PINS_FILE, "w") as f:
                    json.dump(pins, f, indent=2)
                print(f"{now()} WARNING: no fleet CA was given, so the router's certificate {fp[:16]}... was "
                      f"trusted on first sight. Give this machine fleet_ca.pem for verified TLS.", flush=True)
            elif pins[host] != fp:
                conn.close()
                raise PinMismatch(f"the router at {host} presented a DIFFERENT certificate; refusing "
                                  f"(delete {PINS_FILE} only if you replaced the certificate yourself)")
    else:
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.request(method, u.path + (("?" + u.query) if u.query else ""), body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status >= 400:
            raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, None)
        return json.loads(raw)
    finally:
        conn.close()


def is_router(url: str) -> bool:
    try:
        info = http_json("GET", url + "/fleet-info", timeout=1.5)
        return info.get("fleet") == "private-ai-fleet" and info.get("active", True)
    except PinMismatch as e:
        print(f"{now()} WARNING: {e}", flush=True)
        return False
    except Exception:
        return False


MAX_EPOCH = {"n": 0, "router": None}   # fencing: highest router epoch seen, and which router showed it


def active_router():
    """The router in ROUTER that answers as active with the highest epoch, or None."""
    best, best_epoch = None, -1
    for url in ROUTERS:
        try:
            info = http_json("GET", url + "/fleet-info", timeout=1.5)
        except Exception:
            continue
        e = int(info.get("epoch", 0))
        newer = e > MAX_EPOCH["n"] or (e == MAX_EPOCH["n"] and url == MAX_EPOCH["router"]) or e == 0
        if info.get("fleet") == "private-ai-fleet" and info.get("active", True) and newer and e > best_epoch:
            best, best_epoch = url, e
    return best


def discover(max_wait_s=None):
    """Find the router: this computer first, then listen for its broadcast on the network."""
    for local in ("http://127.0.0.1:9000", "https://127.0.0.1:9000"):
        if is_router(local):
            return local
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    sock.bind(("", DISCOVERY_PORT))
    sock.settimeout(1.0)
    started, last_note = time.time(), 0.0
    try:
        while max_wait_s is None or time.time() - started < max_wait_s:
            if time.time() - last_note > 15:
                print(f"{now()} looking for the fleet router on this network...", flush=True)
                last_note = time.time()
            try:
                data, (ip, _) = sock.recvfrom(2048)
                msg = json.loads(data)
            except (socket.timeout, ValueError):
                continue
            if msg.get("fleet") == "private-ai-fleet":
                url = f"{msg.get('scheme', 'http')}://{ip}:{int(msg.get('port', 9000))}"
                if is_router(url):
                    print(f"{now()} found the router at {url}", flush=True)
                    return url
    finally:
        sock.close()
    return None


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)
    try:
        os.chmod(STATE_FILE, 0o600)       # only this user can read the machine's token
    except OSError:
        pass


def ask_to_join(router: str) -> dict:
    """Send a join request, show the code, wait for the admin's decision."""
    info = {"machine": MACHINE, "os": f"{sys.platform} {os.environ.get('PROCESSOR_ARCHITECTURE', '')}".strip(),
            "ram_total_gb": RAM_GB, "llama_found": bool(LLAMA), "accel": ACCEL}
    while True:
        try:
            reply = http_json("POST", router + "/agent/pair-request", info)
        except Exception as e:
            print(f"{now()} cannot send the join request ({e}); retrying in 5 s", flush=True)
            time.sleep(5)
            continue
        print("\n" + "=" * 56)
        print(f"  This machine ('{reply['machine']}') is asking to join the fleet.")
        print(f"\n      Code:  {reply['code']}\n")
        print("  On the fleet dashboard, check the code matches and")
        print("  click Approve. Waiting...")
        print("=" * 56 + "\n", flush=True)
        while True:
            time.sleep(2)
            try:
                st = http_json("GET", f"{router}/agent/pair-status/{reply['request_id']}")
            except urllib.error.HTTPError as e:
                if e.code == 404:          # expired (10 minutes): ask again with a new code
                    print(f"{now()} the request expired; asking again", flush=True)
                    break
                raise
            except Exception:
                continue                   # router briefly unreachable: keep waiting
            if st["status"] == "approved":
                print(f"{now()} APPROVED as {st['role']}. This machine will now connect by itself.", flush=True)
                return {"router": router, "machine": st["machine"], "token": st["token"], "role": st["role"]}
            if st["status"] == "rejected":
                sys.exit("The admin rejected this machine. Close this window.")


# ---------------------------------------------------------------------------
# 3b. Fleet Helper: be visible on the network, wait for the admin's invitation,
#     and ask the person at this computer before joining.
# ---------------------------------------------------------------------------
HELPER_FILE = os.path.join(HERE, "helper_id.json")
CODE_MODE = "--code" in sys.argv                 # old way: show a 4-digit code instead


def helper_identity() -> dict:
    try:
        with open(HELPER_FILE) as f:
            ident = json.load(f)
        if ident.get("id") and ident.get("secret"):
            return ident
    except (OSError, ValueError):
        pass
    ident = {"id": "h-" + secrets.token_hex(8), "secret": secrets.token_urlsafe(24)}
    with open(HELPER_FILE, "w") as f:
        json.dump(ident, f)
    return ident


def ask_user(invite: dict):
    """Show a native popup. Returns "allow", "decline", or None if nobody answered."""
    sim = os.environ.get("FLEET_SIM_POPUP")
    if sim:                                        # simulator / tests
        return sim if sim in ("allow", "decline") else None
    title = "Private AI Fleet"
    text = invite["message"] + "\n\nYou can leave the fleet at any time."
    try:
        if sys.platform == "darwin":
            t = text.replace("\\", "").replace('"', "'")
            script = (f'display dialog "{t}" with title "{title}" buttons {{"Not now", "Allow"}} '
                      f'default button "Allow" with icon note giving up after 300')
            out = subprocess.run(["osascript", "-e", script], capture_output=True, text=True).stdout
            if "gave up:true" in out:
                return None
            return "allow" if "button returned:Allow" in out else "decline"
        if sys.platform == "win32":
            ps = ("$w=New-Object -ComObject WScript.Shell; "
                  "exit $w.Popup($env:FLEET_POPUP_TEXT + [char]10 + [char]10 + 'Allow? (Yes = Allow, No = Not now)', "
                  "300, 'Private AI Fleet', 4 + 32 + 4096)")
            r = subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                               env={**os.environ, "FLEET_POPUP_TEXT": text.replace("\n", " ")},
                               creationflags=0x08000000)
            return {6: "allow", 7: "decline"}.get(r.returncode)
        if shutil.which("zenity"):
            r = subprocess.run(["zenity", "--question", "--title", title, "--text", text, "--ok-label", "Allow",
                                "--cancel-label", "Not now", "--timeout", "300"])
            return {0: "allow", 1: "decline"}.get(r.returncode)
    except Exception as e:
        print(f"{now()} could not show the popup: {e}", flush=True)
    print(f"{now()} no popup available on this system; answer in a terminal with:  python agent.py --code",
          flush=True)
    return None


def wait_for_invite(router: str) -> dict:
    """Announce this computer to the router until the admin invites it and the user accepts."""
    import getpass
    ident = helper_identity()
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    print("\n" + "=" * 60)
    print(f"  Fleet Helper is running on '{MACHINE}'.")
    print("  The fleet admin can now see this computer and send an invitation.")
    print("  Nothing runs until you click Allow in the popup.")
    print("=" * 60 + "\n", flush=True)
    answered, last_ok = set(), time.time()
    while True:
        body = {"helper_id": ident["id"], "secret": ident["secret"], "machine": MACHINE, "user": user,
                "os": f"{sys.platform} {os.environ.get('PROCESSOR_ARCHITECTURE', '')}".strip(),
                "ram_total_gb": RAM_GB, "llama_found": bool(LLAMA), "accel": ACCEL}
        try:
            reply = http_json("POST", router + "/helper/announce", body)
            last_ok = time.time()
        except Exception:
            reply = None
            if time.time() - last_ok > 20:          # router moved, or the standby took over
                found = active_router() if ROUTERS else None
                if not found and (ROUTER_FROM_FILE or not ROUTERS):
                    found = discover(max_wait_s=8)
                router = found or router
                last_ok = time.time()
        inv = (reply or {}).get("invite")
        if inv and inv["id"] not in answered:
            answered.add(inv["id"])
            print(f"{now()} invitation from {inv['from']}: asking the person at this computer...", flush=True)
            answer = ask_user(inv)
            try:
                res = http_json("POST", router + "/helper/answer",
                                {**body, "invite_id": inv["id"], "answer": answer or "decline"})
            except Exception as e:
                print(f"{now()} could not send the answer ({e}); the admin can invite again", flush=True)
                res = {}
            if res.get("status") == "approved":
                print(f"{now()} ALLOWED: joined the fleet as {res['role']}. It connects by itself from now on.",
                      flush=True)
                return {"router": router, "machine": res["machine"], "token": res["token"], "role": res["role"]}
            print(f"{now()} {'not now' if answer == 'decline' else 'no answer'}: staying out of the fleet. "
                  f"The admin can invite again later.", flush=True)
        time.sleep(3)


def connect() -> None:
    """Work out ROUTER, TOKEN, MACHINE and ROLE before the main loop starts."""
    global ROUTER, TOKEN, MACHINE, ROLE
    if SHARED_TOKEN_MODE:                          # older setup with AGENT_TOKEN
        ROUTER = (active_router() or ROUTERS[0]) if ROUTERS else discover()
        return
    state = load_state()
    if state:
        ROUTER, TOKEN, MACHINE, ROLE = state["router"], state["token"], state["machine"], state["role"]
        if not is_router(ROUTER):                  # router moved (new IP address)?
            print(f"{now()} router not answering at {ROUTER}; searching the network...", flush=True)
            found = active_router() if ROUTERS else None
            found = found or (discover() if (ROUTER_FROM_FILE or not ROUTERS) else ROUTERS[0])
            ROUTER = state["router"] = found
            save_state(state)
        return
    router = (active_router() or ROUTERS[0]) if ROUTERS else discover()
    state = ask_to_join(router) if CODE_MODE else wait_for_invite(router)
    save_state(state)
    ROUTER, TOKEN, MACHINE, ROLE = state["router"], state["token"], state["machine"], state["role"]


# ---------------------------------------------------------------------------
# 4. Heartbeat: report to the router, receive the plan
# ---------------------------------------------------------------------------
def heartbeat(available: bool, reason: str):
    body = {
        "machine": MACHINE, "role": ROLE, "available": available, "reason": reason,
        "ram_total_gb": RAM_GB, "budget_gb": BUDGET_GB, "thermal": thermal_cached(),
        "ram_free_gb": round(ram_free_gb() or 0, 2), "mem_pressure": memory_pressure(),
        "accel": accel_now(), "cpu_cores": os.cpu_count(), "labels": LABELS, "idle_s": LAST["idle_s"],
        "llama_found": bool(LLAMA), "secret": SECRET, "version": AGENT_VERSION,
        "running": [{"model": m, "port": r["port"], "ngl": r.get("ngl", 0)} for m, r in RUNNING.items()],
    }
    try:
        return http_json("POST", ROUTER + "/agent/heartbeat", body, {"x-agent-token": TOKEN})
    except PinMismatch as e:                       # say WHY, not just "cannot reach router"
        if LAST.get("pin_error") != str(e):
            LAST["pin_error"] = str(e)
            print(f"{now()} SECURITY: {e}", flush=True)
        return None
    except urllib.error.HTTPError as e:
        if e.code == 401:
            if SHARED_TOKEN_MODE:
                return {"error": "router rejected the AGENT_TOKEN"}
            raise NotApproved()
        return None
    except Exception:
        return None


def run() -> None:
    global ROLE, ROUTER, TOKEN
    print(f"agent '{MACHINE}' ({ROLE}) connected to {ROUTER}")
    print(f"  RAM {RAM_GB} GB, models may use {BUDGET_GB} GB; llama-server: {LLAMA or 'NOT FOUND'}")
    if not LLAMA:
        print("  Install llama.cpp or set LLAMA_SERVER to the full path of llama-server.")
    last_state, last_sent, router_ok, last_error, last_ok = None, 0.0, True, None, time.time()
    while True:
        available, reason = decide()
        changed = available != last_state
        if changed or time.time() - last_sent >= HEARTBEAT_EVERY_S:
            reply = heartbeat(available, reason)
            last_sent = time.time()
            if changed:
                label = "AVAILABLE for AI work" if available else "HANDED BACK to owner"
                print(f"{now()} {label} ({reason})", flush=True)
                last_state = available
            if reply and "error" not in reply:
                e = int(reply.get("epoch", 0))
                # Same router: its epoch may not go down. A DIFFERENT router must show a strictly
                # higher epoch, so two routers claiming the same epoch are never both obeyed.
                stale = e < MAX_EPOCH["n"] or (e == MAX_EPOCH["n"] and MAX_EPOCH["router"] not in (None, ROUTER)
                                               and e > 0)
                if stale:
                    print(f"{now()} ignoring {ROUTER}: epoch {e} is not newer than {MAX_EPOCH['n']} "
                          f"(from {MAX_EPOCH['router']})", flush=True)
                    reply = None
                else:
                    MAX_EPOCH["n"], MAX_EPOCH["router"] = e, ROUTER
            ok = reply is not None and "error" not in reply
            if reply and "error" in reply and reply["error"] != last_error:
                print(f"{now()} {reply['error']}", flush=True)
            last_error = reply.get("error") if reply else None
            reachable = reply is not None
            if reachable != router_ok:
                print(f"{now()} {'router reachable again' if reachable else 'cannot reach router'}", flush=True)
                router_ok = reachable
            if ok and reply.get("new_token"):
                TOKEN = reply["new_token"]
                st = load_state()
                if st:
                    st["token"] = TOKEN
                    save_state(st)
                print(f"{now()} received and saved a new machine token (rotation)", flush=True)
            if ok:
                last_ok = time.time()
                new_role = reply.get("role")
                if new_role in ("bonus", "backbone") and new_role != ROLE:
                    print(f"{now()} the admin set this machine's role to {new_role}", flush=True)
                    ROLE, last_state = new_role, None
                if LLAMA:
                    reconcile(reply.get("desired", []))
            elif not reachable and len(ROUTERS) > 1 and time.time() - last_ok > 4:
                found = active_router()            # active/standby pair: follow the active one
                if found and found != ROUTER:
                    print(f"{now()} switching to the active router {found}", flush=True)
                    ROUTER = found
                    state = load_state()
                    if state:
                        state["router"] = found
                        save_state(state)
                last_ok = time.time() if found else last_ok
            elif not reachable and time.time() - last_ok > 20 and (not ROUTERS or ROUTER_FROM_FILE):
                found = discover(max_wait_s=8)     # router got a new IP address?
                if found and found != ROUTER:
                    ROUTER = found
                    state = load_state()
                    if state:
                        state["router"] = found
                        save_state(state)
                last_ok = time.time()
        time.sleep(CHECK_EVERY_S)


def main() -> None:
    while True:
        connect()
        try:
            run()
        except NotApproved:
            print(f"\n{now()} the admin removed this machine from the fleet: stopping its models", flush=True)
            stop_all()
            try:
                os.remove(STATE_FILE)
            except OSError:
                pass
            print(f"{now()} asking to join again...", flush=True)


# ---------------------------------------------------------------------------
# 5. Background service: start automatically at login
#    Mac: a LaunchAgent. Windows: a Task Scheduler task at logon (it must run in the
#    user's session to see keyboard/mouse activity). Pair the machine first.
# ---------------------------------------------------------------------------
SERVICE_ENV = ("ROUTER", "AGENT_TOKEN", "MACHINE", "ROLE", "IDLE_NEEDED_S", "MODEL_RAM_GB", "LLAMA_SERVER", "LABELS")


def install_service():
    me = os.path.abspath(__file__)       # unpaired machines start as a Fleet Helper and wait for an invitation
    env = {k: os.environ[k] for k in SERVICE_ENV if os.environ.get(k)}
    if LLAMA:
        env["LLAMA_SERVER"] = LLAMA
    os.makedirs(LOG_DIR, exist_ok=True)
    if sys.platform == "darwin":
        plist = os.path.expanduser("~/Library/LaunchAgents/com.privatefleet.agent.plist")
        os.makedirs(os.path.dirname(plist), exist_ok=True)
        env_xml = "".join(f"<key>{k}</key><string>{v}</string>" for k, v in env.items())
        with open(plist, "w") as f:
            f.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.privatefleet.agent</string>
<key>ProgramArguments</key><array><string>{sys.executable}</string><string>{me}</string></array>
<key>WorkingDirectory</key><string>{HERE}</string>
<key>EnvironmentVariables</key><dict>{env_xml}</dict>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>StandardOutPath</key><string>{LOG_DIR}/agent.out.log</string>
<key>StandardErrorPath</key><string>{LOG_DIR}/agent.out.log</string>
</dict></plist>
""")
        subprocess.run(["launchctl", "unload", plist], capture_output=True)
        stop_running_helper()                      # a copy started by hand in a Terminal window
        subprocess.run(["launchctl", "load", "-w", plist], check=True)
        print("Fleet Helper installed: it starts at login and restarts if it stops.")
        print("The admin can now see this Mac and invite it; you will get a popup to Allow or say Not now.")
        print(f"Log: {LOG_DIR}/agent.out.log")
    elif sys.platform == "win32":
        # The user's Startup folder: starts at logon, in the user's own session (so it can see
        # keyboard/mouse activity and show the Allow popup), and needs no administrator rights.
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        exe = pyw if os.path.exists(pyw) else sys.executable
        launcher = os.path.join(HERE, "agent_service.cmd")
        with open(launcher, "w", newline="") as f:
            f.write("@echo off\r\n" + "".join(f'set "{k}={v}"\r\n' for k, v in env.items())
                    + f'cd /d "{HERE}"\r\n"{exe}" "{me}"\r\n')
        vbs = win_startup_file()
        stop_flag = os.path.join(HERE, "agent_stop.flag")
        # No console window, and a watchdog: if the helper ever stops, start it again after 5 s,
        # until Uninstall writes agent_stop.flag.
        with open(vbs, "w", newline="") as f:
            f.write('Set sh = CreateObject("WScript.Shell")\r\n'
                    'Set fso = CreateObject("Scripting.FileSystemObject")\r\n'
                    'Do\r\n'
                    f'  If fso.FileExists("{stop_flag}") Then WScript.Quit\r\n'
                    f'  sh.Run "cmd /c ""{launcher}""", 0, True\r\n'
                    '  WScript.Sleep 5000\r\n'
                    'Loop\r\n')
        if os.path.exists(PID_FILE):               # an older copy is running: let its watchdog quit first
            open(stop_flag, "w").close()
            stop_running_helper()
            time.sleep(6.5)
        try:
            os.remove(stop_flag)
        except OSError:
            pass
        subprocess.Popen(["wscript", vbs])        # start it now as well
        print("Fleet Helper installed: it starts when you log on (no administrator rights needed).")
        print("The admin can now see this PC and invite it; you will get a popup to Allow or say Not now.")
        print(f"Log: {LOG_DIR}\\agent.out.log")
    else:
        sys.exit("On Linux, use systemd or the Kubernetes DaemonSet in deploy/k8s.")
    print("Remove with:  python agent.py --uninstall-service")


def uninstall_service():
    if sys.platform == "darwin":
        plist = os.path.expanduser("~/Library/LaunchAgents/com.privatefleet.agent.plist")
        subprocess.run(["launchctl", "unload", "-w", plist], capture_output=True)
        if os.path.exists(plist):
            os.remove(plist)
    elif sys.platform == "win32":
        open(os.path.join(HERE, "agent_stop.flag"), "w").close()   # tells the watchdog loop to quit
        try:
            os.remove(win_startup_file())
        except OSError:
            pass
        stop_running_helper()
        subprocess.run(["schtasks", "/Delete", "/TN", "PrivateFleetAgent", "/F"], capture_output=True)  # older installs
    print("Agent service removed (models stop with it).")


def win_startup_file():
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs",
                        "Startup", "Private AI Fleet Helper.vbs")


PID_FILE = os.path.join(HERE, "agent.pid")


def stop_running_helper():
    """Stop a background copy started earlier (and the model servers it started)."""
    try:
        pid = int(open(PID_FILE).read().strip())
    except (OSError, ValueError):
        return
    if pid != os.getpid():
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    try:
        os.remove(PID_FILE)
    except OSError:
        pass


if __name__ == "__main__":
    if sys.stdout is None:                      # started without a console (pythonw service)
        os.makedirs(LOG_DIR, exist_ok=True)
        sys.stdout = sys.stderr = open(os.path.join(LOG_DIR, "agent.out.log"), "a", buffering=1)
    if "--install-service" in sys.argv:
        install_service()
    elif "--uninstall-service" in sys.argv:
        uninstall_service()
    else:
        stop_running_helper() if "--replace" in sys.argv else None
        with open(PID_FILE, "w") as f:          # lets --install/--uninstall-service stop this copy
            f.write(str(os.getpid()))
        try:
            main()
        except KeyboardInterrupt:
            print(f"\n{now()} stopping: shutting down this machine's models...")
