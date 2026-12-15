# Work and evidence

| Work | Acceptance | Evidence |
| --- | --- | --- |
| Resolve active traits and keep greedy parity on ordinary paths | AC-001 | Matrix, Scheduler, selector, dispatcher and Cockpit regressions |
| Pin both launches, the exact panel and limits before measuring | AC-002 | IFBench archive tests, native release admission and paired accuracy tests |
| Recompute the receipt from both reports and restrict carryover | AC-003 | Store and engineering report tests, raw sample replay and direct tool checks |
| Schedule quality after a qualifying Stage 2B result | AC-004 | Native Granite Stage 2B collection, automatic paired quality, receipt replay and next-wave dispatch |

## Bluezone finalist verification on 2026-12-15

An isolated single-host run started at Stage 2A with Granite 4.0 H Tiny Q4_K_M and a sealed BigJump combined runtime. The reference performance launch used the same GGUF. The Stage 2A speed ratio was 1.160×. Stage 2B used 512, 2,048 and 8,192 input tokens, five repeats per length and 256 generated tokens. The candidate achieved 339.99 tokens/s with a paired speed ratio of 1.163×. The Manager collected the real Lab report and automatically dispatched the Q8_0 and Q4_K_M quality requests. This run covers finalist evaluation. It leaves the historical Stage 1 outcome unchanged.

Both arms used the pinned 400-case panel and 4,080 scored corpus positions below. Each server and its paired perplexity process loaded the intended CUDA backend. The two builds have the same server executable digest and different CUDA backend digests.

| Arm | Correct | Accuracy | Perplexity |
| --- | --- | --- | --- |
| Q8_0 reference | 248/400 | 62.00% | 7.1573 |
| Q4_K_M candidate | 223/400 | 55.75% | 7.3999 |

The candidate lost 6.25 percentage points (95% interval 1.36–11.09), exceeding the one-point margin. The perplexity ratio of 1.034× was within the provisional 1.05× limit. The sealed verdict was `fail`. Replaying both logs and rescoring all 800 responses reproduced the verdict. Recovery reused both original requests. The Pareto view excluded this candidate. Automatic and explicit selection and direct dispatch all refused carryover, including a replay with a legacy performance winner. The next wave sealed stock as its control.

- Plan SHA-256 `363e241ad5cc4a06fa5b94d21432ad75008fe203ee34d78e23065d82e3218b9d`
- Manager receipt SHA-256 `06aafd2a45c8f702182071a872a48ad1f182f949c02f0d3163dfb50818f29657`

## Earlier standalone comparisons on 2026-12-15

These earlier archives predate the runtime mapping requirement and are retained for analysis only.

On an RTX 4080 SUPER, the native worker ran two independent comparisons against Granite 4.0 H Tiny Q8_0. Each used 400 paired GSM8K questions and 4,080 scored perplexity positions. Both reference runs scored 241/400 (60.25%) with perplexity 7.1573. The accuracy margin was 1 percentage point. The 1.05× perplexity cap was provisional for this validation only. There is no product default for it.

| BigJump combined build | Correct | Accuracy change | PPL ratio | Gate | Selector / dispatch |
| --- | --- | --- | --- | --- | --- |
| Q2_K | 47/400 | −48.50 pp | 1.200× | Fail | Both blocked |
| Q4_K_M | 231/400 | −2.50 pp | 1.034× | Inconclusive | Both blocked |

The Q4_K_M 95% interval for accuracy **loss** was [−2.53, 7.51] pp. It crosses the allowed loss. All 1,600 responses were rescored against the pinned split. Both reconstructed receipts matched the original reports.

For Q2_K, the corresponding loss interval was [42.75, 53.73] pp. The historical BigJump leaderboard marked both builds `stage1_ok=false`. These standalone quality checks kept that result unchanged. Neither build was promoted. Measurements compare whole launches, so the differences cannot be attributed to quantization alone.

The earlier standalone comparisons used an isolated Store. Separate fixture tests exercise the screening handoff, interruption, retries, missing evidence, mismatched runtime libraries, untrusted control changes and receipt tampering.

## Standalone comparison pins

- Both comparisons used `llama-server` SHA-256 `8f00f68dace4f1975ea4e813d92eb05f1f577d80bfa7d32da63cbeaaf0e42f7c` with `-ngl 99 -c 4096`. The Q8_0 reference used no tuning switches. The candidates used the original ten runtime switches from `bj_all_combined__q2_k` and `bj_all_combined__q4_k_m`. Their common launch SHA-256 was `eaad3659d649dcffa476686179d2fac14a64dacae1682ab6113aa5f8b189a364`.
- The canonical GSM8K test split had SHA-256 `3730d312f6e3440559ace48831e51066acaca737f6eabec99bccb9e4b3c39d14`. Zero-shot greedy scoring used indices 900 through 1299 inclusive, seed 0 and a maximum of 192 generated tokens. Strict matching counts missing answer markers as incorrect.
- The corpus used only the questions at indices 650 through 849 inclusive, joined with two newlines and one final newline. SHA-256 was `3ea929756389079a61e89330014e2ab4282981236bc26afbcb7f1d53c0e71c2d`. The pinned `llama-perplexity` binary `98b9c6e00b522fc2b27d3e0471ee55181955ca17229579a04503d863ecc14a41` scored 16 chunks at context and batch 512 with one sequence.
- Tests covered the original five failures, including both roles of a failed mandatory check, unsupported parents on each CC path, context and Jinja changes, a forged comparison role and the managed IFBench budget probe. Factory CI includes the four dedicated suites.

| Pair | Plan SHA-256 | Manager receipt SHA-256 |
| --- | --- | --- |
| Q2_K | `64747662ca80b4e15dd61a3dddf03b75daba0a2535a16b8e4aad7384d7063b81` | `6aead118576a345905f980ac98c27d676c0c9a8d0027da515e4a2af0165f1552` |
| Q4_K_M | `2d9492cb7ddc5c2b13c8deee77d5ef88cc1e8acf479d5e14bc80d173cbeb5f21` | `ee685d1b2c059dd34acc6e74747358bfe9cf4e8b867f0e013f8b41b92db09db1` |

The [operator guide](../../../../../deploy/lab_agent/held-out-quality.md) explains profile registration, the independent worker and replay. A passing quality result does not confer performance winner status.
