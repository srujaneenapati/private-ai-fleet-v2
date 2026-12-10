# Testing Private AI Fleet v2: Mac and PC commands

Two kinds of tests:

- **A. Simulator tests:** need no models and no second machine. They run the real router and
  agent code on one computer, with simulated hardware. Every feature has one. They take about 8 minutes.
- **B. Real-fleet tests:** your Mac (router + backbone) and Windows PC (bonus) with real models.

Commands are given for both machines. Mac: Terminal. PC: **PowerShell** (not Command Prompt).
On the PC, if `python` is not found, use the full path that worked before, for example
`& "C:\Users\YOU\AppData\Local\Programs\Python\Python312\python.exe"` in place of `python`.

---

## 0. Install (once)

Unzip the folder on both machines. In that folder:

| | Mac | PC (PowerShell) |
|---|---|---|
| Router packages (router machine only) | `python3 -m pip install -r requirements.txt` | `python -m pip install -r requirements.txt` |
| Check | `python3 router.py --help` | `python router.py --help` |

Agents need nothing beyond Python and llama.cpp, the same as before.

**Coming from v1:** copy your old `keys.json` and `agent_state.json` into the new folder (or run
v2 in the old folder). Old admin keys stay admin, and paired machines stay paired. Replace `agent.py`
on **both** machines: the v2 router needs the v2 agent (it reports GPU type and memory pressure).

---

## A. Simulator tests (one machine, no models)

Run them from the unzipped folder. They use ports 9100, 9101 and 18100+, so they never
disturb a real fleet on 9000.

| What | Mac | PC (PowerShell) |
|---|---|---|
| All advanced tests (21, about 20 min) | `python3 tests/test_advanced.py` | `python tests/test_advanced.py` |
| Only some | `python3 tests/test_advanced.py kv hedge ha` | `python tests/test_advanced.py kv hedge ha` |
| Failover quality benchmark | `python3 tests/test_recovery.py` | `python tests/test_recovery.py` |
| Scaling benchmark 1/2/5/10/20 machines | `python3 tools/bench.py --sizes 1,2,5,10,20` | `python tools/bench.py --sizes 1,2,5,10,20` |
| Same, with energy cost (price per kWh) | `python3 tools/bench.py --price 0.10` | `python tools/bench.py --price 0.10` |
| A simulated fleet to click around in | `python3 tools/simulate_fleet.py --machines 10 --bonus 3` | `python tools/simulate_fleet.py --machines 10 --bonus 3` |

For the last row, open the printed dashboard address (`http://localhost:9100/`) and paste the printed admin key.
Press Ctrl+C to stop.

What each advanced test proves:

| Test | Passes when |
|---|---|
| `predict` | NVIDIA > Apple > CPU ranking; long prompts predicted slower on CPU; p90 ≥ mean; actual/predicted close to 1 |
| `kv` | a 4-turn chat stays on one node and more than half of all prompt tokens come from its KV cache |
| `priority` | batch jobs wait in the router so 3 people arriving during a batch load still get the fastest machine |
| `hedge` | a request forced onto a slow node gets a second copy on a fast node, and the fast node wins |
| `stall` | a node that stops sending mid-answer is detected after 3 s; the answer finishes elsewhere with no word lost |
| `seam` | a model that repeats the last word at the hand-over: the router removes the repeat |
| `autoscale` | copies grow 1 → 3 under load and shrink back to 1 when idle |
| `drain` | an operator drains a machine; its models move and no request goes to it |
| `rbac` | user/viewer/operator/admin permissions; a rotated key and its old key both work during the grace period |
| `metrics` | /metrics has every series, SLO report, JSON request log, /readyz 200 |
| `persistence` | router restarted: models keep running, learned speeds come back, serving resumes |
| `tls` | HTTPS only; agents pin the certificate. **Needs `openssl`**: built in on Mac; on Windows it comes with Git for Windows, otherwise skip this test |
| `invite` | 3 computers with Fleet Helper appear on the dashboard; the admin invites them; two users click Allow (they join with the chosen role), one clicks Not now (stays out); a fake helper is refused; a removed machine reappears ready to invite |
| `partition` | router A cut off from B and the witness while still running: A stops serving before B starts (both active in 0 samples); agents move; A stays standby after the network heals |
| `ha-tls` | the same failover over HTTPS with pinned peer and witness certificates |
| `calibration` | answers stop early at random; after calibration p90 coverage moves toward 90% and error drops; /admin/calibration reports per hardware/model/load |
| `ha-restart` | witness and router crash-restarts (`kill -9`, some with the vote file deleted) during leadership, including routers cut from each other with the leader holding exactly 2 votes: never both active |
| `ha-state` | CLI key and usage replicate in under 1 s; an API approval is acknowledged by the standby, the leader is killed at once, and the key works on the new leader; with the standby cut off the approval honestly says `replicated: false`; the old leader rejoins with identical state |
| `bootstrap` | a router with no machines is control-plane ready (`/readyz` 200, `/readyz/inference` 503) so the first agent can enroll |
| `security` | every endpoint without a key and with a user key; lockout after repeated wrong keys; no API docs pages; keys.json owner-only |
| `ha` | standby refuses work; primary killed; standby takes over and agents move to it in about 15 s |

The PC simulator runs have not been tried yet (only the Linux sandbox and the Mac-style paths).
If one fails, send the `test_runs/<test>/router.log` file.

---

## B. Real fleet (Mac router + PC)

### B1. Start

| Step | Mac | PC |
|---|---|---|
| 1. Router | Terminal: `cd ~/Downloads/private-ai-fleet-v2` then `python3 router.py` (keep the window open; save the admin key it prints) | — |
| 2. Dashboard | Safari: `http://localhost:9000/` → paste the admin key | |
| 3. Join Fleet | Terminal (new window): `cd ~/Downloads/private-ai-fleet-v2` then `python3 agent.py` | double-click **Join Fleet.bat** (keep the window open) |
| 4. Invite | dashboard → **Devices on the network** → bonus/backbone → **Invite** | |
| 5. Allow | popup on the Mac → **Allow** | popup on the PC → **Yes** |

Any other computer: copy the folder (or download it from `http://ROUTER-IP:9000/join`) and run **Join Fleet**.
Phones: open `http://ROUTER-IP:9000/join` → **Request access** → approve on the dashboard.
Optional, to run without a window and start at login: **Install Fleet Helper** (remove with **Uninstall Fleet Helper**).

Set your key once per terminal window (no space after `=`):

| Mac | PC (PowerShell) |
|---|---|
| `export FLEET_KEY=sk-fleet-YOURADMINKEY` | `$env:FLEET_KEY="sk-fleet-YOURADMINKEY"` |
| `export R=http://127.0.0.1:9000` | `$env:R="http://MAC-IP:9000"` |

The dashboard now shows SLO cards, the deployments table, GPU/CPU type per machine, memory
use, owner-return risk, and each node's predicted time and KV-cache hits.

### B2. Feature checks (Mac commands; PC versions below)

```bash
# which machine would answer, and how long it should take (mean and p90)
curl -s $R/v1/predict -H "Authorization: Bearer $FLEET_KEY" -H "Content-Type: application/json" \
  -d '{"model":"qwen3b","max_tokens":100,"messages":[{"role":"user","content":"hi"}]}'

# deployments: what should run, desired vs running copies
curl -s $R/admin/deployments -H "Authorization: Bearer $FLEET_KEY"
python3 router.py deploy                      # same as a table
python3 router.py deploy qwen3b --min 1 --max 2

# SLO report, recent requests, Prometheus metrics
curl -s $R/admin/slo -H "Authorization: Bearer $FLEET_KEY"
curl -s $R/admin/requests -H "Authorization: Bearer $FLEET_KEY" | head -c 1500
curl -s $R/metrics | head -40

# drain the PC (its models move to the Mac), then bring it back
python3 router.py drain PC-NAME
python3 router.py undrain PC-NAME

# roles: a read-only key for a manager, an operator key for IT
python3 router.py newkey manager --role viewer
python3 router.py newkey it-ops --role operator
python3 router.py rotatekey manager           # the old key keeps working for 24 h

# batch priority: this request yields the fast machine to people
curl -s $R/v1/chat/completions -H "Authorization: Bearer $FLEET_KEY" -H "x-priority: batch" \
  -H "Content-Type: application/json" -d '{"model":"qwen","messages":[{"role":"user","content":"hi"}]}'
```

PC (PowerShell) versions of the most useful ones:

```powershell
$h = @{Authorization="Bearer $env:FLEET_KEY"}
Invoke-RestMethod "$env:R/admin/slo" -Headers $h
Invoke-RestMethod "$env:R/admin/deployments" -Headers $h
$b = '{"model":"qwen3b","max_tokens":100,"messages":[{"role":"user","content":"hi"}]}'
Invoke-RestMethod "$env:R/v1/predict" -Method Post -Headers $h -ContentType "application/json" -Body $b
(Invoke-WebRequest "$env:R/metrics").Content.Substring(0,2000)
```

### B2b. All feature tests on the real fleet (one command)

| | Mac (router folder) |
|---|---|
| Everything automatic (about 10 min) | `python3 tests/test_live.py --key $FLEET_KEY` |
| A machine goes offline mid-answer (guided: you switch the PC's Wi‑Fi off and on) | `python3 tests/test_live.py --key $FLEET_KEY offline` |
| After `persist-save`: restart the router, then | `python3 tests/test_live.py --key $FLEET_KEY persist-check` |

Keep the PC plugged in and untouched. Tests that need both machines are skipped otherwise.

### B3. Load, failover and recovery on real models

| Test | Mac | PC (PowerShell) |
|---|---|---|
| 10 requests at once | `python3 tests/test_fleet.py 10` | `python tests/test_fleet.py 10` |
| Crash a machine mid-answer | `python3 tests/test_failover.py` | `python tests/test_failover.py` |
| Failover quality (100 random crash points, real token positions) | `python3 tests/test_recovery.py --live $R --key $FLEET_KEY --model qwen3b --trials 100` | `python tests/test_recovery.py --live $env:R --key $env:FLEET_KEY --model qwen3b` |
| Benchmark (1, 2, 4, 8 users) | `python3 tools/bench.py --live $R --key $FLEET_KEY --model qwen3b --machines 2` | `python tools/bench.py --live $env:R --key $env:FLEET_KEY --model qwen3b --machines 2` |

`test_recovery.py` answers each prompt once without a crash and once with a crash at a random point.
Then it reports how often the answer completed, any repeated or missing characters at the
hand-over, and how similar the two answers are. On real models the text after a crash can differ
from the crash-free answer: the second machine continues from the words already sent, and it
does not get the first machine's KV cache. A similarity below 100% is therefore expected.
Repeated or missing text at the seam is the number to watch.

### B4. HTTPS (optional)

| Mac (router) | |
|---|---|
| `python3 router.py tls-setup` | makes `tls/cert.pem` for this Mac's IP |
| restart the router | it now serves `https://...:9000` |

Agents find it by themselves and pin the certificate the first time, so a different certificate
later is refused. If you start agents with `ROUTER=...`, change it to `https://`. Browsers
warn about the self-signed certificate: accept it once.

### B5. Background services (optional)

| | Mac | PC (PowerShell) |
|---|---|---|
| Agent as a login service | `python3 agent.py --install-service` | `python agent.py --install-service` |
| Remove it | `python3 agent.py --uninstall-service` | `python agent.py --uninstall-service` |
| Router as a service (Mac) | `python3 router.py install-service` | — |

Pair the machine first (double-click join once), then install the service.

### B6. Standby router with witness (optional; needs 3 computers)

Three voters: router A (the Mac), router B (a second router machine) and a witness, which can be any third computer with Python and the router packages (it runs no models).

1. On router A: `python3 router.py tls-setup` (this creates the fleet CA), then `python3 router.py tls-issue router-b --san B-IP` and `python3 router.py tls-issue witness --san W-IP`.
2. Copy `tls-issued/router-b/` to router B's folder as `tls/`, and `tls-issued/witness/` to the witness's folder as `tls/`. Use USB or AirDrop, not email.
3. Start them, with the same `HA_TOKEN` everywhere:

| Where | Command |
|---|---|
| Witness | `HA_TOKEN=secret python3 router.py witness` (port 9001, mutual TLS) |
| Router A | `HA_PEER=https://B-IP:9002 HA_WITNESS=https://W-IP:9001 HA_TOKEN=secret HA_PRIMARY=1 python3 router.py` |
| Router B | `HA_PEER=https://A-IP:9002 HA_WITNESS=https://W-IP:9001 HA_TOKEN=secret python3 router.py` |
| Agents | `ROUTER=https://A-IP:9000,https://B-IP:9000`, plus `tls/fleet_ca_sha256.txt` copied next to agent.py |

Port 9002 is each router's mutual-TLS HA port; agents and people use 9000. A router refuses to start in HA mode without a witness, without the fleet CA, or (unless `HA_ALLOW_PLAINTEXT=1` for a test on one computer) without TLS. Simulator checks: `python3 tests/test_advanced.py ha ha-tls partition ha-restart ha-state`.

### B6b. Service and container lifecycle

| Test | Mac | PC (PowerShell) |
|---|---|---|
| Helper service: install, crash restart, upgrade, rollback, uninstall | `python3 tests/test_install.py --key $FLEET_KEY` | `python tests/test_install.py --key $env:FLEET_KEY --router http://MAC-IP:9000` |
| Router container: build, run, restart, upgrade, rollback (needs Docker Desktop) | `python3 tests/test_docker.py` | `python tests/test_docker.py` |
| Scheduler accuracy on your real traffic | `python3 tools/calibration.py` (in the router folder) | |

After `test_install.py` passes, restart the computer once and check the machine reappears by itself.

### B7. Containers and Kubernetes (not tried on a real cluster)

```bash
cp deploy/.env.example deploy/.env      # put your own two secrets in
docker compose -f deploy/docker-compose.yml up -d --build
# router :9000, Prometheus :9090, Grafana :3000 (dashboard "Private AI Fleet")

kubectl create namespace private-ai-fleet
kubectl -n private-ai-fleet create secret generic fleet-secrets \
  --from-literal=admin-key=sk-fleet-... --from-literal=agent-token=agt-... --from-literal=metrics-token=...
kubectl label node NODE-NAME fleet.ai/agent=true
kubectl apply -k deploy/k8s
```

The YAML and JSON files are checked for syntax only. They have not been run on Docker or a
Kubernetes cluster yet, and Mac laptops do not run in containers: they join as normal agents.
