# Real-fleet results, v2 (9 Dec 2026)

Machines:
- MacBook Air, Apple M5, 16 GB. It runs the router and is a backbone machine (always available). Models: qwen3b, qwen, gemma.
- Windows laptop, Intel CPU with UHD Graphics, 15.7 GB, on 192.168.0.108. It is a bonus machine (only used while its owner is away). Model: qwen3b, plus a second qwen copy when the autoscaler added one.

Both machines joined through Fleet Helper: the admin clicked Invite, and the user clicked Allow on each machine.
All numbers below come from the outputs the tests printed on these machines.

## Feature tests: `tests/test_live.py` (10 of 10 passed)

| Test | Result |
|---|---|
| hardware, predict, kv, priority, hedge | PASS. The detailed lines of this run were not kept. |
| drain | PASS. An operator key drained the PC, and 3 requests went to the Mac. The PC was undrained afterwards. |
| rbac | PASS. user 403 / viewer 200 on the dashboard; viewer cannot drain (403), operator can (200); operator cannot invite (403); no key 401; a user key can chat (200). A rotated key worked alongside the old one, and a revoked key got 401. |
| metrics | PASS. 220 metric lines with none missing; SLO availability 1.0; TTFT p50 0.033 s, p95 3.93 s over 21 requests; /readyz 200 |
| autoscale | PASS. `qwen` went from 1 to 2 copies under 6 concurrent users. |
| persist-save / persist-check | PASS. After a router restart, all 4 model copies still had their learned prefill speed, so none fell back to the defaults: PC 50→52, Mac qwen3b 507→413, gemma 254→233, qwen 961→919 tok/s. The router kept learning after the snapshot, which explains the small changes. |
| offline (guided) | PASS. The PC's Wi‑Fi was switched off mid-answer. The router marked the PC offline after 1 s. The answer moved to the Mac and finished: 246 words, 17 s, 0 doubled words. During the outage, 6 other requests were all answered with 0 errors. The PC was serving again 40 s after Wi‑Fi came back. |

Measured prefill (prompt reading) speed with the same 3B model: Mac about 400–800 tok/s, PC about 30–50 tok/s.

## Failover quality: `tests/test_recovery.py --live` (5 random crash points)

| | |
|---|---|
| switched to the other machine | 5/5 |
| completed | 5/5 |
| text repeated at the join | 0 in all 5 |
| identical to the crash-free answer | 1/5 (mean similarity 97.5%) |

The text after the join is written by the other machine, which continues from the words already sent. The KV cache is not transferred, so the wording can differ from the crash-free answer. The earlier the crash, the bigger the difference: a crash at token 16 gave 91.5% similarity, and a crash at token 105 gave an identical answer.

## Owner hand-back: `tests/test_fleet.py 10`

The PC was in use (owner active), so all 10 requests went to the Mac and none waited on the PC. All 10 finished in 3.8 s.

## Benchmark: `tools/bench.py --live`, qwen3b, every prompt different

| users at once | throughput tok/s | TTFT p50 s | latency p50 s | machines used |
|---|---|---|---|---|
| 1 | 47.7 | 0.24 | 1.34 | Mac |
| 4 | 105.8 | 0.88 | 2.38 | Mac |
| 8 | 89.0 | 3.93 | 5.69 | Mac |
| 12 | 62.7 | 9.21 | 12.28 | Mac |

- The router never used the PC for qwen3b because each request was predicted to finish sooner even in the Mac's queue. With 12 users a request took about 12 s on the Mac; on the PC the same request would take about 17 s (prompt reading at about 32 tok/s plus writing at about 6 tok/s). For this model the PC is backup capacity, not extra speed.
- Throughput fell after 4 users. The fanless Mac was also running two other models, and it reported health 0.85 (85% of its best speed) after the tests. That points to heat throttling, but it has not been confirmed.
- An earlier run that sent the same prompt every time measured 0.02 s TTFT, because cached prompts were reused. That is a best case only. bench.py now makes every prompt different by default.
