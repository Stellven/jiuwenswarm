# IFB-283 · Verification

[Task](TASK.md) · [Spec](spec.md) · [Plan](plan.md) · Revision 1 · 2026-12-15

The candidate used M2 `3f4c70d38748e468ed0edfd356a4acf59c4f8593` and IFBench
subtree `f438af3ca4e03f29f196a1b85ee119d9b4de7d82`. Checks ran locally on
Linux aarch64 with Python 3.12.3, using the dependencies listed in Factory CI.

| Scope | Verification | Result |
|---|---|---|
| AC1 | Dedicated CLI set and synthetic one-slot HTTP endpoint | All five cases retained the requested order, exact token lengths and output budget. The standard speed probe did not run. |
| AC2 | Negative and streaming fixtures | Interrupted streams, wrong answers, bad counts and late traffic could not pass. Missing counters remained distinct from measured zero. |
| AC3 | Dedicated local engine and offline bundle verification | All 13 requests answered correctly. The raw stream and workload logs agreed on IDs and cached counts. All 46 bundle files verified. |

## Pinned CPU comparison

Run `20261215T145915Z-cache_retention` on `gn100-730a`, llama.cpp
`b1-ba3c05f`, Qwen2.5-1.5B-Instruct Q8_0. The GGUF supplied the tokenizer.
[The CPU template](../../../../../benchmarks/ifbench/configs/cache-retention.toml)
selected six threads, one slot, no separate RAM prompt cache, a 4096-token
context, seed 1234, temperature zero and a two-token output limit. A warm-up
preceded five cold primes. The pressure arm placed two unrelated 512-token
requests inside the same 12-second interval as the idle arm.

| Follow-up | Input tokens | Cached | TTFT (ms) | End to end (ms) | Answer |
|---|---:|---:|---:|---:|---|
| Unrelated | 523 | 0 | 3895.2 | 3917.2 | 7 |
| Immediate | 523 | 512 | 106.6 | 129.9 | 7 |
| Idle | 523 | 512 | 104.1 | 126.3 | 7 |
| Pressure | 523 | 0 | 3899.5 | 3922.4 | 7 |
| Rewrite | 30 | 0 | 232.7 | 255.4 | 7 |

The idle request retained all 512 prefix tokens. Same-slot traffic displaced
the prefix on this configuration. Rewriting saved 493 input tokens and cost
126.1 ms more time to first text than immediate reuse. All five follow-ups
returned two tokens and sampled peak engine RSS rounded to 2.162 GiB each.
These are single observations on one CPU host. They do not establish a general
eviction mechanism, a statistically significant speedup or GPU performance.

| Input or output | SHA-256 |
|---|---|
| Engine executable | `93104a3f1294288c66cd857c138cdd03c9a74db3d09cde1e0c2c06c9a99b7197` |
| GGUF | `d7efb072e7724d25048a4fda0a3e10b04bdef5d06b1403a1c93bd9f1240a63c8` |
| Fixture token sequences | `79591ac66de6e8c2c3145611a90eb12611ad89261d90b263d704f590675c8ef6` |
| Run report | `36ef441e6902cc2cdd3fdc038cb95a49da8af43dd51afb6efcc398ac0cc24dc5` |

## Reproduction and regressions

Use the [run instructions](../../../../../benchmarks/ifbench/README.md#measuring-prompt-cache-retention)
with the pinned executable and checkpoint. The measured run also set
`CUDA_VISIBLE_DEVICES=""` and `--min-mem-available-gib 8`. Use `ifbench pack`
and `ifbench verify` for the resulting folder. Keep raw model and host files
outside the repository.

M2’s Factory CI test command passed 175 tests locally. The separate command
below passed 428 tests from a clean export, including 26 new retention tests.
Run it explicitly to cover retention. Recheck after changes to the workload,
client, fixture or measurement settings. Hosted CI and live GPU runs were
outside this local check.

```bash
PYTHONPATH=. python -m pytest -o addopts='' -o log_cli=false -q --tb=short \
  tests/unit/test_ifbench*.py tests/factory/test_prefix_reuse_cpu_fixture.py
```
