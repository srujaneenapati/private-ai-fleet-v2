<div align="center">

# Private AI Fleet

**Turn the Macs, PCs and GPU servers your company already owns into one private, OpenAI-compatible LLM service.**

Predictive scheduling · automatic model placement · mid-stream failover · high availability · observability

[![Python](https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white)](requirements.txt)
[![FastAPI](https://img.shields.io/badge/FastAPI-router-009688?logo=fastapi&logoColor=white)](router.py)
[![llama.cpp](https://img.shields.io/badge/engine-llama.cpp-black)](agent.py)
[![OpenAI compatible](https://img.shields.io/badge/API-OpenAI--compatible-412991?logo=openai&logoColor=white)](#api)
[![Kubernetes](https://img.shields.io/badge/deploy-Docker%20%7C%20Kubernetes-326CE5?logo=kubernetes&logoColor=white)](deploy/)

[Overview](#overview) · [Quick start](#quick-start) · [Features](#features) · [Results](#measured-results) · [Testing](TESTING.md) · [Full design notes](docs/DETAILS.md)

</div>

---

## Overview

Most companies have plenty of idle compute: laptops on desks, workstations, the odd GPU server. **Private AI Fleet** pools those machines into a single AI endpoint that any OpenAI SDK can call. Requests never leave the building, and personal laptops are borrowed **only while their owner is away**.

```
   apps / chat / phones ── OpenAI API ──►  ROUTER  ── schedules each request ──►  agents (llama.cpp)
                                            │  predicts finish time per machine (mean + p90)
                                            │  KV-cache-aware · priorities · hedged first token
                                            │  places & autoscales models from deployments.json
                                            │  failover mid-answer · standby router + witness
                                            └─ keys & roles · metrics · SLOs · dashboard
                                                                                   ├─ MacBook (Apple Silicon)
                                                                                   ├─ Windows PC (CPU / iGPU)
                                                                                   └─ GPU server (NVIDIA)
```

- **Router** (`router.py`): one OpenAI-compatible address, the scheduler, placement, security, dashboard and metrics.
- **Agent** (`agent.py`): runs on each machine. It reports the hardware, detects when the owner is back, and starts and stops `llama-server`.
- **Fleet Helper**: a one-time install that lets the admin invite a computer with a click. The person at that computer approves it in a native popup.

## Quick start

```bash
pip install -r requirements.txt
python router.py                     # or double-click "Start Router.command" on a Mac
```

On first run, the router writes a one-time setup link to `setup_link.txt`. Open it on the router machine to get the admin key, then visit the dashboard at `http://localhost:9000`.

**Add a computer:** on any machine on the same network, open `http://ROUTER-IP:9000/join`, download Fleet Helper, then run **Join Fleet** (or **Install Fleet Helper** to run it as a background service). Click **Invite** on the dashboard; the owner of that computer clicks **Allow**.

**Use it** like any OpenAI endpoint:

```python
from openai import OpenAI

client = OpenAI(base_url="http://ROUTER-IP:9000/v1", api_key="sk-fleet-...")
client.chat.completions.create(model="qwen3b", messages=[{"role": "user", "content": "Hello!"}])
```

**Try it without any models** using the simulator, which runs the real router and agent code against simulated hardware:

```bash
python tools/simulate_fleet.py --machines 10 --bonus 3
```

### Containers

```bash
cd deploy && docker compose up -d --build        # router + CPU agent + Prometheus + Grafana
kubectl apply -k deploy/k8s                      # router Deployment + agent DaemonSet
```

## Features

| | |
|---|---|
| 🧮 **Predictive scheduling** | Each node learns its own prefill speed, per-concurrency decode speed and overhead. Every request goes to the node with the best predicted **p90** finish time, which accounts for queueing, heat, memory pressure and the chance that the owner returns. |
| 🎯 **Calibrated predictions** | p90 is derived from each node's own history of actual vs. predicted times. Coverage is checked held-out via `/admin/calibration`. |
| 🧠 **KV-cache-aware routing** | Prompts are block-hashed so that multi-turn chats stay on the machine holding their cache. The estimate is checked against llama.cpp's measured `cache_n`. |
| ⚡ **Priorities & phases** | `interactive` vs `batch` requests (batch work queues in the router), and prefill/decode-aware placement on labelled machines. |
| 📦 **Deployments & autoscaling** | `deployments.json` declares models, replica bounds, roles and priority. Placement respects VRAM, unified memory and KV cache, and replicas scale with utilisation. |
| 🛟 **Fault tolerance** | Hedged first token, stall detection, circuit breakers, draining, and **mid-stream failover** that continues the answer on another machine with no repeated text at the join. |
| 🏛️ **High availability** | An active/standby router pair with a witness, majority leases, fencing epochs and mutual TLS, plus a replicated write-ahead log for state. |
| 🔐 **Security** | Role-based keys (user < viewer < operator < admin), rotation with a grace period, machine approval, a private fleet CA with out-of-band trust, and login lockout. |
| 📊 **Observability** | Prometheus metrics, SLO reports, a JSON request log, `/healthz` and `/readyz`, alert rules and a Grafana dashboard. |
| 📱 **No-Terminal UX** | Join page, Wi-Fi device discovery with plain-language reasons, phone access via QR code, and button-driven key and machine management. |

## Measured results

| Setting | Result |
|---|---|
| **Real fleet** (MacBook Air M5 + Windows laptop) | 10/10 live feature tests passed. The PC's Wi-Fi was cut mid-answer and the answer finished on the Mac with **0 doubled words**. 5/5 crash recoveries with 0 repeated text. Up to **106 tok/s** with 4 users. |
| **Failover quality** (simulator) | 10/10 completed, with **0 repeated and 0 missing characters** at the join |
| **Scaling 1 → 20 machines** (simulator) | **54 → 1003 tok/s**, 90–94% scaling efficiency, TTFT p95 0.12 → 0.37 s, 0 errors |
| **HA split-brain test** | Both routers were active at once in 17/193 samples with the old voter, and in **0/193** with the persistent-lease voter |
| **Prediction calibration** | p90 coverage 0.87 against a 0.90 target. Median error fell from 153% to 34%. |
| Advanced feature suite (simulator) | 14/14 passed |

The simulator uses the real router and agent code, with machine speeds calibrated from the real fleet. It measures the router's scheduling and scaling, not new hardware speeds. Full reports are in [`results/`](results/), and the method and caveats are in [docs/DETAILS.md](docs/DETAILS.md).

## API

| Endpoint | Description |
|---|---|
| `POST /v1/chat/completions` | OpenAI-compatible chat, streaming and non-streaming (`x-priority: batch` optional) |
| `GET /v1/models` | Available models |
| `POST /v1/predict` | Per-node predicted finish times for a request |
| `GET /admin/calibration` | Prediction accuracy (held-out p90 coverage, KV-cache estimate) |
| `GET /admin/slo` | Availability, TTFT p50/p95/p99, error-budget burn |
| `GET /metrics` | Prometheus metrics (token required by default) |
| `GET /healthz`, `/readyz`, `/readyz/inference` | Liveness, control-plane readiness and model readiness |
| `/join` | Fleet Helper download and phone access |

### CLI

```bash
python router.py deploy               # list or change deployments
python router.py drain NAME           # move work off a machine (undrain to restore)
python router.py rotatekey NAME       # new secret; the old one stays valid for 24 h
python router.py tls-setup            # create the private fleet CA and router certificate
python router.py witness              # run the HA witness on a third computer
python router.py --help               # all commands
```

## Project structure

```
router.py              API, scheduler, placement, autoscaler, failover, security, metrics
agent.py               per-machine agent: hardware report, owner detection, model lifecycle
fleet_sched.py         performance models, predictions, owner-return model, KV prefix index
fleet_deploy.py        deployments, memory-aware placement, autoscaler
fleet_ha.py            active/standby routers, witness, majority leases, fencing epochs
fleet_wal.py           replicated write-ahead log for router state
fleet_tls.py           private fleet CA and certificates
fleet_obs.py           Prometheus metrics, request log, SLO tracker
fleet_pages.py         dashboard, chat and join pages
fleet_net.py           Wi-Fi device discovery
fleet_qr.py            dependency-free QR codes for phone access
deployments.json       which models to serve and how many copies
*.command / *.bat      double-click launchers for macOS and Windows
deploy/                Dockerfiles, docker-compose, Kubernetes, Prometheus, Grafana
tests/                 feature, failover, recovery, install, Docker and live-fleet tests
tools/                 benchmark, fleet simulator, fake llama server, calibration report
results/               benchmark and test reports
docs/DETAILS.md        full design notes, security model and limitations
TESTING.md             every test command for Mac and PC
```

## Testing

```bash
python tests/test_advanced.py                  # all advanced feature tests (simulator)
python tests/test_recovery.py                  # failover quality benchmark
python tools/bench.py --sizes 1,2,5,10,20      # scaling benchmark
```

See [TESTING.md](TESTING.md) for the real-fleet tests on Mac and PC.

## Status and limitations

Some things are verified only in the simulator so far: HTTPS, the standby router and the background services on real machines. Others are untested: NVIDIA detection on real hardware, the Kubernetes manifests beyond a syntax check, and the Grafana dashboard. Energy figures are modelled, not measured, and the launchers are unsigned. See [docs/DETAILS.md](docs/DETAILS.md#not-yet-verified) for the full list.

## Author

Built by **[Eenapati Srujan](https://github.com/srujaneenapati)**.
