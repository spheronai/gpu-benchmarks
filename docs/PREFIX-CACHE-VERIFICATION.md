# Prefix-Cache and KV-Preemption Verification (1x RTX 4090)

Live verification runs on Spheron MS (`1x NVIDIA GeForce RTX 4090`, 23,028 MiB, driver `570.195.03`, AMD EPYC 7543 12 vCPU, 70 GB RAM, `$0.72/hr`) recorded on `2026-12-17` with `vLLM 0.27.1` (`--max-model-len 4096`), following [issue #5](https://github.com/spheronai/gpu-benchmarks/issues/5) and incorporating methodology from [@qaisermehdi3-coder](https://github.com/qaisermehdi3-coder) ([qvunex](https://github.com/qaisermehdi3-coder/qvunex)).

All runs below are kept separate from the immutable `historical-catalog-v1` CSV/JSON files in [data/](../data).

## 1. Llama-3.1-8B-Instruct: Unique vs. Shared-Prefix vs. Repeated (`benchmark.py`)

Served `unsloth/Meta-Llama-3.1-8B-Instruct` with `vllm serve --port 8000 --max-model-len 4096` after one warm restart (first boot KV cache pool: `32,944` tokens / `4.02 GiB`; warm-restarted KV cache pool: `39,424` tokens / `4.81 GiB`). Measured with [benchmark.py](../benchmark.py) using `--metrics-url http://127.0.0.1:8000/metrics --gpu-hourly-rate 0.72 --requests 64 --warmup-requests 4`.

Every concurrency level across all five arms (17/17 levels) completed with `0` errors and exact client-vs-server `/metrics` reconciliation (`reconciled_exact: true`).

### Short prompts (`--input-words 160 --max-tokens 256`)

Matches the workload shape of Dedicated Endpoints rows 238-242 (`~210-238` prompt tokens, `256` max output tokens). The `shared-prefix` arm uses `135` shared prefix words plus a `25`-word unique tail per request.

| Concurrency | Mode | Out tok/s | vs. unique | TTFT p50 (ms) | TTFT p95 (ms) | TPOT p50 (ms) | Prefix cache hit | KV peak | Preemptions | At-load USD / 1M out |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | `unique` | 53.1 | 0.0% | 35.4 | 38.1 | 18.78 | 12.9% | 1.3% | 0 | $3.7687 |
| 1 | `shared-prefix` | 53.1 | 0.0% | 31.2 | 34.1 | 18.78 | 68.4% | 1.3% | 0 | $3.7653 |
| 1 | `repeated` | 53.2 | +0.2% | 28.6 | 31.0 | 18.77 | 99.0% | 1.2% | 0 | $3.7627 |
| 4 | `unique` | 201.5 | 0.0% | 96.1 | 110.3 | 19.53 | 13.4% | 4.8% | 0 | $0.9928 |
| 4 | `shared-prefix` | 203.3 | +0.9% | 68.0 | 70.9 | 19.48 | 68.4% | 3.5% | 0 | $0.9838 |
| 4 | `repeated` | 204.7 | +1.6% | 42.7 | 45.5 | 19.45 | 99.0% | 3.0% | 0 | $0.9773 |
| 8 | `unique` | 386.2 | 0.0% | 162.0 | 177.6 | 19.86 | 13.9% | 9.5% | 0 | $0.5179 |
| 8 | `shared-prefix` | 399.4 | +3.4% | 79.7 | 108.9 | 19.76 | 69.3% | 7.2% | 0 | $0.5007 |
| 8 | `repeated` | 403.3 | +4.4% | 58.0 | 62.1 | 19.69 | 99.0% | 5.8% | 0 | $0.4960 |
| 16 | `unique` | 731.1 | 0.0% | 295.4 | 324.6 | 20.47 | 13.0% | 18.4% | 0 | $0.2736 |
| 16 | `shared-prefix` | 770.6 | +5.4% | 142.5 | 164.8 | 20.26 | 68.6% | 13.7% | 0 | $0.2595 |
| 16 | `repeated` | 787.9 | +7.8% | 73.0 | 82.6 | 20.07 | 99.0% | 10.9% | 0 | $0.2538 |
| 32 | `unique` | 1,226.0 | 0.0% | 407.3 | 594.8 | 24.03 | 13.2% | 36.1% | 0 | $0.1631 |
| 32 | `shared-prefix` | 1,333.5 | +8.8% | 244.2 | 272.4 | 23.07 | 69.0% | 27.6% | 0 | $0.1500 |
| 32 | `repeated` | 1,385.4 | +13.0% | 89.4 | 105.1 | 22.74 | 99.0% | 20.0% | 0 | $0.1444 |

Key takeaways on short prompts at concurrency 32:

- Repeating a single prompt lifted throughput by **+13.0%** (`1,385.4` vs. `1,226.0` out tok/s) and reduced median TTFT by **4.6x** (`89.4 ms` vs. `407.3 ms`), closely matching both `@qaisermehdi3-coder`'s +12% to +14% measurement and Spheron Dedicated Endpoints row 242 (`1,422` tok/s, `87 ms` TTFT).
- The `shared-prefix` arm (69.0% prefix cache hit rate) sits cleanly in between: **+8.8%** throughput (`1,333.5` out tok/s) and `244.2 ms` median TTFT.

### Long prompts (`--input-words 880 --max-tokens 1000`, concurrency 32)

At `~930-950` prompt tokens and up to `1,000` output tokens, unique prompts saturate the 24 GB RTX 4090's KV cache (`39,424` tokens) and trigger heavy request preemption, whereas repeated prompts share cached prefix blocks and avoid preemption entirely:

| Mode | In / Out tok each | Out tok/s | vs. unique | TTFT p50 (ms) | TTFT p95 (ms) | Prefix cache hit | KV peak / p95 / mean | Samples >= 90% KV | Preemptions | At-load USD / 1M out |
|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|
| `unique` | 950.3 / 929.8 | 720.0 | 0.0% | 1,672.4 | 11,677.4 | 3.1% | 100.0% / 99.6% / 77.0% | 64.2% (81 samples) | 30 | $0.2778 |
| `repeated` | 930.0 / 997.3 | 1,230.4 | +70.9% | 100.4 | 131.0 | 99.8% | 82.0% / 80.3% / 44.9% | 0.0% (51 samples) | 0 | $0.1625 |

- Throughput gap widens to **+70.9%** (`1,230.4` vs. `720.0` out tok/s).
- Median TTFT drops **16.7x** (`100.4 ms` vs. `1,672.4 ms`), and p95 TTFT drops **89x** (`131.0 ms` vs. `11,677.4 ms`).
- Unique prompts spent `64.2%` of active 1 Hz samples at `>= 90%` KV cache utilization and suffered `30` preemptions; repeated prompts peaked at `82.0%` KV utilization with `0` preemptions.

## 2. Qwen2.5-7B-Instruct Corpus Run (`qvunex` `planb.sh`)

Executed an audited, commit-pinned copy of `qvunex/planb.sh` (commit `f8d6eff`, `qvunex_single.py` md5 `5b49a0fa`) on the same Spheron MS `1x RTX 4090` (`$0.72/hr`, `vLLM 0.27.1`, `--max-model-len 4096`, `GPU KV cache size: 68,768 tokens`, start-up `135.3 s`). Workload: unique prompts (`~512` input tokens, `256` output tokens with `ignore_eos: true`, 60 s per level).

| Concurrency | Window (s) | Requests done | Errors | Out tok/s | Latency p50 / p95 (s) | Server TTFT mean (s) | Prefix cache hit | Reconciled | USD / request | USD / 1M out |
|---:|---:|---:|---:|---:|---|---:|---:|---|---:|---:|
| 1 | 64.8 | 14 | 0 | 55 | 4.57 / 4.83 | 0.077 | 0.0% | exact (+0) | $0.000926 | $3.618 |
| 4 | 65.3 | 52 | 0 | 204 | 4.98 / 5.00 | 0.158 | 0.0% | exact (+0) | $0.000251 | $0.980 |
| 16 | 62.7 | 176 | 0 | 719 | 5.64 / 5.76 | 0.379 | 0.0% | exact (+0) | $0.000071 | $0.278 |
| 64 | 64.7 | 448 | 0 | 1,772 | 9.11 / 10.50 | 0.697 | 0.0% | exact (+0) | $0.000029 | $0.113 |

Cold start-up cost if scaled to zero: `135.3 s x $0.72/hr = $0.0271` per wake before serving the first request. All costs above assume a continuously busy window and exclude idle time between bursts.

### `corpus-rows.csv` (for `qvunex` public corpus)

```csv
run_date,gpu,gpu_mem_mib,driver,host,usd_per_hour,engine,engine_version,model,extra_flags,prompt_tokens_approx,output_tokens,ignore_eos,concurrency,window_s,requests_done,errors,output_tok_per_s,latency_p50_s,latency_p95_s,ttft_mean_s,prefix_cache_hit_pct,usd_per_request,usd_per_1m_output_tokens,meter_matches_server,startup_s,source
2026-12-17,NVIDIA GeForce RTX 4090,23028,570.195.03,Spheron MS,0.72,vllm,0.27.1,Qwen/Qwen2.5-7B-Instruct,--max-model-len 4096,512,256,true,1,64.8,14,0,55,4.57,4.83,0.077,0.0,0.000926,3.618,yes,135.3,https://app.spheron.ai
2026-12-17,NVIDIA GeForce RTX 4090,23028,570.195.03,Spheron MS,0.72,vllm,0.27.1,Qwen/Qwen2.5-7B-Instruct,--max-model-len 4096,512,256,true,4,65.3,52,0,204,4.98,5.00,0.158,0.0,0.000251,0.980,yes,135.3,https://app.spheron.ai
2026-12-17,NVIDIA GeForce RTX 4090,23028,570.195.03,Spheron MS,0.72,vllm,0.27.1,Qwen/Qwen2.5-7B-Instruct,--max-model-len 4096,512,256,true,16,62.7,176,0,719,5.64,5.76,0.379,0.0,0.000071,0.278,yes,135.3,https://app.spheron.ai
2026-12-17,NVIDIA GeForce RTX 4090,23028,570.195.03,Spheron MS,0.72,vllm,0.27.1,Qwen/Qwen2.5-7B-Instruct,--max-model-len 4096,512,256,true,64,64.7,448,0,1772,9.11,10.50,0.697,0.0,0.000029,0.113,yes,135.3,https://app.spheron.ai
```
