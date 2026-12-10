# Private AI Fleet v2 — full design notes and test results

Turns the computers a company already owns (Macs, Windows PCs, GPU servers) into one private,
OpenAI-compatible AI service. Requests stay inside the building, and laptops are borrowed only
while their owner is away.

v1 was built and tested on real machines on 9 Dec 2026 (MacBook Air 16 GB + Windows PC 15.7 GB).
v2 adds the advanced scheduler, deployments, fault tolerance and observability below. Every v2
feature has an automated test: they ran in a simulator with the real router and agent code and
simulated hardware, and 14 of 14 passed. On 9 Dec they also ran on the real Mac and PC
(`tests/test_live.py`, 10 of 10 plus the guided offline test). See `results/real_fleet_v2_results.md`.

## No Terminal: how people use it

- **Admin:** start the router on the Mac (`python3 router.py`, or double-click **Start Router**) and save the admin key it prints.
- **Any computer on the Wi-Fi:** open `http://ROUTER-IP:9000/join` and download Fleet Helper (it already knows the router's address). Run **Join Fleet** (or **Install Fleet Helper** to run without a window), then wait for the admin's invitation and click **Allow**.
- **Phones:** open the same join page and tap **Request access**. The admin clicks **Give access** and the phone's chat opens, signed in. Or the admin creates a key and the phone scans its QR code.
- **Dashboard → Everything on this Wi-Fi:** every device the router can see, its probable type (iPhone, Windows PC, Mac, printer, TV, Wi-Fi router, smart device…) and the reason it can or cannot join. Phones can use the AI but cannot run models; printers and TVs cannot run software; computers need Fleet Helper. Types are guesses from which network services answer; guest Wi-Fi often hides devices from each other.
- **Keys and machines** are managed with buttons: create keys with a role and a daily limit, change roles, issue a new secret, revoke; and set a machine's role, drain it or remove it.

## Adding computers: Fleet Helper

Install Fleet Helper once on a computer: double-click `Install Fleet Helper` (Mac or PC), or
let IT deploy it with Jamf or Intune. It starts at login, runs no AI, and announces the computer on
the office network. The admin sees it under **Devices on the network** and clicks **Invite**. The
person at that computer gets a native popup and chooses **Allow** or **Not now**. On Allow it joins
by itself with the role the admin picked: no codes, no Terminal. Other devices seen on the network
(phones, printers) are listed as "without Fleet Helper". Software can't appear on a computer that
has nothing installed, so the one-time install is unavoidable. Each helper proves who it is with a
secret it created the first time it ran, so another device cannot take its invitation.

## What v2 adds

**Predictive scheduling, calibrated**
- p90 is no longer "mean + 1.28 × standard deviation". After 20 real outcomes per node and load level, the router takes the median and the 90th percentile of actual/predicted from that node's own history.
- Every request logs what was predicted before it ran, so `python tools/calibration.py` (or `/admin/calibration`) is a held-out check of p90 coverage and error, per hardware type, model and load.
- In the simulator, p90 coverage went from 1.00 (far too cautious) to 0.87 against a 0.90 target. Median error went from 153% to 34%; most of what remains is answer length, which nobody knows in advance.
- Each node learns its own speed: prefill tokens/s, time per token at each concurrency level (fitted when a level hasn't been seen yet), and overhead. All are tracked as running means with variance.
- The router predicts each request's finish time as a mean and a p90: queue wait + prefill of the uncached part + decode.
- The prediction accounts for machines that run several models at once, heat throttling, memory pressure and the chance that the owner comes back.
- The request goes to the node with the best p90. `POST /v1/predict` shows the ranking, and every answer is logged with its predicted vs actual time.

**Priority**
- Requests are `interactive` (the default) or `batch` (set with the `x-priority` header).
- Batch requests wait in the router rather than taking the last free slot of any node, so people arriving during a batch job still get the fastest machine.

**KV-cache-aware routing (estimated, checked against the engine)**
- The router hashes prompts in 256-character blocks and remembers each node's last 4 prompts, matching llama-server's 4 slots. It counts matching blocks as cached tokens, so multi-turn chats stay where their cache is.
- This is an estimate. Every request also logs what llama-server measured (`timings.cache_n`), and `/admin/calibration` compares the two. In the simulator the estimate was within about 10% of the measured value; the older whole-message index had missed it completely.

**Phase-aware routing (prefill/decode)**
- Machines can be labelled `prefill` or `decode`. Long-prompt requests lean towards `prefill` machines, and long-answer requests towards `decode` machines.
- This routes each *whole* request by the phase that dominates it. It does **not** transfer the KV cache between machines the way disaggregated serving systems do.

**Deployments (automatic model placement)**
- `deployments.json` says what should run: model, min/max copies, allowed roles, preferred hardware and priority. It hot-reloads.
- Placement checks each machine's memory pool: GPU VRAM, Apple unified memory or the RAM budget. The model needs weights + KV cache for its context + 0.3 GB.
- GPU and Apple machines offload all layers (`-ngl 999`).
- Placement is sticky, so models don't move about while machines join.
- `python router.py deploy` lists the deployments and changes them.

**Autoscaling (automatic replication)**
- Adds a copy when utilisation stays above 70% for 30 s.
- Removes one when it stays below 20% for 3 minutes.
- Waits 60 s between changes, and stays within min/max.

**Fault tolerance**
- **Hedged first token:** if the first word is late, a second machine is asked and the faster one wins.
- **Stall detection:** a node silent for 20 s counts as failed. If a machine's agent goes silent (Wi‑Fi off, sleep), its running answers move at once, after about 6 s.
- **Circuit breakers:** 3 failures in 60 s keeps a node out for 30 s, then one probe request tests it.
- **Drain:** `python router.py drain NAME` moves work off a machine.
- **Mid-stream failover:** see the note below.
- **Persistent state:** learned speeds and owner patterns are saved, so a router restart keeps them. Models keep running during the restart.
- **Active/standby router pair with majority leases** (`fleet_ha.py`):
  - Three voters: router A, router B and a tiny **witness** (`python router.py witness`) on any third computer. A router serves only while 2 of 3 have granted it a time-limited lease.
  - Each voter writes whom it voted for, the lease deadline and the epoch to disk, synced and replaced atomically, *before* it grants. After a restart it grants nothing new for one full lease period (a restart cooldown), which also covers a lost state file.
  - Each change of leader raises a fencing **epoch**. Agents ignore a router with an older epoch, and accept a different router only with a strictly higher one.
  - Votes and replication use a separate port with **mutual TLS**: both sides must present a certificate from the fleet CA.
  - Fault-injection test, with the old forgetful voter vs the new one: the routers lose their link to each other, then the witness is killed with `kill -9` and restarts. Both routers were active at once in **17 of 193 samples** with the old voter and **0 of 193** with the new one. Across all five restart scenarios the new voter had 0 overlapping samples.
- **Replicated state through a write-ahead log** (`fleet_wal.py`), replacing the old 5-second file copy:
  - Every change to keys, approvals, usage, deployments or learned state gets a sequence number and is synced to `state.wal` before the file is replaced. A crash at any point is repaired on the next start.
  - The standby follows the log continuously, verifying every record's hash. If its history diverged, it takes a full snapshot instead.
  - **Approvals and keys made through the API return only after the standby has confirmed them** (`"replicated": true`). If the standby can't be reached, the reply says `false` after 2 s instead of pretending.
  - CLI changes replicate within about 0.5 s. Usage counters and learned speeds replicate asynchronously, so a failover can lose up to about the last second of them.
  - In-flight requests on a router that dies are cut; OpenAI-style clients retry.

**Security**
- Roles: user < viewer < operator < admin.
- Keys can be rotated with a 24-hour grace period, and so can machine tokens.
- HTTPS: `python router.py tls-setup`. Agents pin the certificate on first contact.
- The dashboard needs a key.

**Observability**
- Prometheus `/metrics`: requests, tokens, TTFT/TPOT/latency histograms, prediction error, per-node speed/health/cache/breaker, deployments, SLO.
- An SLO report (`/admin/slo`): availability, TTFT p50/p95/p99, error-budget burn.
- A JSON-lines request log, plus `/healthz` and `/readyz`.
- Prometheus alert rules and a Grafana dashboard are in `deploy/observability`.

**Heterogeneous hardware**
- Agents detect Apple Silicon, NVIDIA (VRAM from `nvidia-smi`), or CPU with its integrated GPU name, and report free memory.
- Scheduling and placement use each type's own speed prior until real measurements replace it.

**Packaging**
- Dockerfiles, docker-compose (router + agent + Prometheus + Grafana), Kubernetes manifests (router Deployment + PVC + probes, agent DaemonSet, Secret, ConfigMap), and launchd/Task Scheduler services.

## How failover works (precise wording)

If a machine fails mid-answer, the router sends the original prompt **plus the text already
streamed** to another machine running the same model. That machine continues from that text, and the
router removes any words repeated at the join. The KV cache is **not** transferred, and the second
machine rebuilds it from the text. The answer carries on from what the user already saw, but the
words after the join can differ from what the first machine would have written. The thing to
measure is whether the answer completed with nothing repeated or missing at the join. That is
what `tests/test_recovery.py` reports. The v1 PDF guides describe this more loosely ("continues the
same sentence", "consistent continuation"); this paragraph is the accurate version.

## Measured so far

| Where | Result |
| --- | --- |
| Real Mac + PC (v2, 9 Dec) | 10/10 live feature tests passed; the PC's Wi‑Fi was switched off mid-answer and the answer finished on the Mac (0 doubled words, 0 errors for others), and the PC rejoined by itself; 5/5 crashes recovered with 0 text repeated; restart kept the learned speeds; up to 106 tok/s with 4 users |
| Real Mac + PC (v1, 9 Dec) | Failover after 40 tokens: 300/300 tokens delivered, 37.8 s; owner hand-back in about 1 s; Qwen 2.5 3B at about 16-18 tok/s on the Mac and about 6.4 on the PC |
| Simulator, advanced tests | 14/14 passed, including the Fleet Helper invite flow (`results/advanced_tests_sandbox.txt`) |
| Simulator, failover quality | 10/10 completed; 0 repeated and 0 missing characters at the join |
| Simulator, scaling 1 → 20 machines | 54 → 1003 tok/s; scaling efficiency 90-94%; TTFT p95 0.12 → 0.37 s; 0 errors (`results/bench_report.md`) |

The simulated numbers measure the router: scheduling, overhead and scaling. Machine and
model speeds in the simulator are set from the v1 measurements; they are not new hardware results.
Energy figures are modelled from assumed wattages, not measured.

## Trust and certificates

`python router.py tls-setup` creates a **private fleet CA** and this router's certificate, signed by it. `python router.py tls-issue NAME --san IP` makes certificates for a second router or the witness. The CA key stays on the main router, readable only by its owner.

**Trust is bootstrapped out of band.** Give each agent either the CA file (`fleet_ca.pem` next to `agent.py`) or just its fingerprint (`fleet_ca_sha256.txt`, or the `FLEET_CA_SHA256` setting). Hand it over through a channel an attacker on the network can't change: the install package from IT or MDM, a USB stick, or reading the fingerprint off the router's screen.

From the first connection on, the agent accepts only certificates signed by that CA. An agent given a wrong fingerprint refuses the router; the simulator tests this. Trust-on-first-use remains only as a fallback for older setups, with a warning, and `FLEET_REQUIRE_VERIFIED_TLS=1` turns it off.

Two caveats:
- **Downloads from `/join`.** The helper package from the router's `/join` page includes the CA, but the download itself is plain HTTP, so it's only as trustworthy as the network it came over. Use the IT channel for anything sensitive.
- **Agents don't have their own certificates.** They authenticate with per-machine tokens over the verified TLS connection, and those tokens can be rotated. Python's standard library can't create certificate requests, and Windows has no `openssl`.

## Readiness and metrics

- `/readyz` is **control-plane** readiness: this is the active router, ready to take enrollments and admin calls. It does *not* wait for models, because Kubernetes agents enroll through the router's Service and that would deadlock the first start.
- `/readyz/inference` reports whether any model can answer.
- `/metrics` **requires authentication by default**: Prometheus sends `METRICS_TOKEN` as a bearer token, or a person uses a viewer key. `METRICS_PUBLIC=1` opts out. The Prometheus configs in `deploy/` send the token.

## Security model (what is and isn't protected)

- Every admin and data endpoint needs a key with the right role. `tests/test_advanced.py security` calls **every** endpoint without a key and with a user key. The few deliberately public endpoints (pages, health, discovery, join requests that an admin must approve) are listed with their reasons in that test.
- After 20 failed logins in a minute, the address is locked out for a minute.
- The API docs pages (`/docs`, `/openapi.json`) are off.
- `keys.json` and the HA state files are created owner-only (0600). `keys.json` holds only SHA-256 hashes of keys. Agents keep their machine token in an owner-only file.
- Not done: OS keychain storage for the CA key and tokens, client certificates for agents (see above), and a formally proven consensus protocol. The lease scheme is tested by fault injection, not verified with a formal model checker such as TLA+. Also not done: network isolation (use a separate VLAN for fleet machines) and testing on a real hostile network.
- Network scan (`fleet_net.py`): it checks a few ports on every address in the subnet. It runs only when an **admin** clicks "Scan again", never automatically, and `FLEET_NETWORK_SCAN=0` turns it off. Check your company's policy before using it on an office network.

## Not yet verified

- HTTPS, the standby router with witness, and the background services on the real machines (they pass in the simulator).
- The simulator tests on Windows.
- Docker: build, run, restart, upgrade and rollback of the router container pass (`tests/test_docker.py`, 5/5), but only with a substitute base image, because this build machine cannot reach Docker Hub. The `apt-get` and `pip` lines and the llama.cpp agent image have not been built. Kubernetes manifests: syntax-checked only.
- Mac and Windows service install, crash restart, upgrade and rollback: `tests/test_install.py` is written for both, but has not run on them yet.
- The Grafana dashboard: built from the real metric names, but never opened in Grafana.
- Energy: modelled only.
- NVIDIA detection: written for `nvidia-smi`, but no NVIDIA machine has joined yet.
- The join page, the Wi-Fi device list, QR codes, phone access and the browser setup were tested on a router in a Linux sandbox. On your real Wi-Fi the device-type guesses have not been checked yet.
- Programs are unsigned, so managed company PCs may block them.

## Files

```
router.py            API, scheduler, placement, autoscaler, failover, security, metrics, dashboard
agent.py             runs on every machine: hardware report, owner detection, starts/stops models
fleet_sched.py       performance models, predictions, owner-return model, KV prefix index
fleet_deploy.py      deployments, memory-aware placement, autoscaler
fleet_obs.py         Prometheus metrics, request log, SLO tracker
fleet_pages.py       dashboard and chat pages
Start Router.command, Join Fleet (.command / .bat), Install/Uninstall Fleet Helper   launchers
fleet_net.py         Wi-Fi device discovery and plain-language reasons
fleet_qr.py          QR codes for phone access (no dependencies)
tests/               test_advanced.py (14 features), test_recovery.py, test_fleet.py, test_failover.py
tools/               bench.py, simulate_fleet.py, fake_llama_server.py
deploy/              Docker, docker-compose, Kubernetes, Prometheus, alerts, Grafana
results/             sandbox test output, benchmark report and CSV, recovery report
TESTING.md           every test command for Mac and PC
```
