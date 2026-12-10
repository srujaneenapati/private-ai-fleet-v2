# Simulated scaling benchmark (apple machines)

Router and agent code are the real ones; machines and models are simulated with speeds
calibrated on the first real fleet. The numbers show how the ROUTER scales and schedules;
they are not a claim about real model speed. Run `--live` against your fleet for that.
Energy is MODELLED: 25 W per busy apple machine for the whole run (assumption, not measured).
All benchmark processes share one computer, so very large sizes are also limited by that computer.

| machines | clients | requests | errors | throughput_tok_s | ttft_p50_s | ttft_p95_s | tpot_p50_s | latency_p50_s | latency_p99_s | efficiency | modelled_joules_per_token | energy_cost_per_1m_tokens |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 4 | 20 | 0 | 54.0 | 0.1126 | 0.1197 | 0.0735 | 4.7404 | 4.7504 | 100% | 0.463 | 0.0129 |
| 2 | 8 | 38 | 0 | 101.9 | 0.1115 | 0.1286 | 0.0715 | 4.8757 | 5.4004 | 94% | 0.491 | 0.0136 |
| 5 | 20 | 93 | 0 | 242.6 | 0.1121 | 0.1508 | 0.0732 | 4.74 | 5.7521 | 90% | 0.515 | 0.0143 |
| 10 | 40 | 191 | 0 | 491.2 | 0.1195 | 0.2356 | 0.0732 | 4.747 | 5.9032 | 91% | 0.509 | 0.0141 |
| 20 | 80 | 385 | 0 | 1003.0 | 0.1799 | 0.374 | 0.0732 | 4.8054 | 5.8213 | 93% | 0.498 | 0.0138 |
