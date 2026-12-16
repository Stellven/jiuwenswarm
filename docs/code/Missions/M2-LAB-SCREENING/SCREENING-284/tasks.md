# Decode screen work and evidence

| Work | Acceptance | Observed result |
| --- | --- | --- |
| B01 · Seal the registered gate | AC-001 | The Manager rejected unregistered checks, a shortened request budget, changed pins, incompatible targets and a disabled candidate launch. A request for parity alone retained the required activation, opt-out and prefix checks. |
| B02 · Verify three launches | AC-002 | A simulated HTTP engine passed both streamed and single-chunk output. Inert, leaking, divergent, truncated and missing-hook variants failed. The Agent enforced the 90-second budget against a 600-second configured timeout. Replayed evidence with mismatched tokens, launch settings, logs, counters or timing failed verification. |
| B03 · Verify the receipt and lifecycle | AC-003, AC-004 | The scoped Lab Client dispatched the request and the receipt checker reconstructed the product from Store. LabControl recorded no reusable measurements, returned `PROMOTION_REQUIRES_ACCEPTANCE` and left the baseline unpinned. |
| B04 · Time the initial target | AC-004 | Both independent GB10 runs below returned verified reports. |

## Local checks on December 15, 2026

Based on M2 `030ff9ef6`. The focused suite uses Python 3.12, a real local mailbox and simulated Docker and llama-server processes.

```bash
PYTHONPATH=. python -m pytest -o addopts='' -q tests/unit_tests/lab_agent/test_decode_screen_284.py
```

All 25 focused tests passed. Local execution of the two [Factory CI jobs](../../../../../.github/workflows/factory-ci.yml) passed 196 Factory tests and four deterministic replay tests. The live Bluezone frontend check remained disabled as configured by the workflow. The production Cockpit build succeeded with Node 22.

The broader selection below passed 605 tests including the focused suite. Two failures and six setup errors reproduced with identical diagnostics on unmodified M2. The release fixture looks up an obsolete request ID, the protocol examples lack the RSI diagnosis advisory, and six x86 cases use a mock library that fails ELF validation.

```bash
PYTHONPATH=.:jiuwenbox/src python -m pytest -o addopts='' -q --tb=short -ra \
  tests/factory/test_{lab_control_*,lab_manager,lab_delivery_queue,lab_release,lab_protocol_schemas,lab_http,lab_evidence,lab_compiled_delivery,lab_report*,lab_observed_report}.py \
  tests/unit_tests/lab_agent/test_{activation_parity_prefix_141,warmed_promotion_206,x86_local_lab_adapter,decode_screen_284}.py \
  tests/unit/test_ifbench_lab_control_adapter.py
```

## Measured GB10 comparison

One real run per configuration used llama.cpp, Qwen2.5-1.5B-Instruct Q8_0 and the candidate's `LLAMA_LOG_PREFIX_REUSE` activation hook. The timings describe this prefix-reuse workload. A specialized arithmetic kernel, Bluezone and promotion eligibility were outside the measurement.

| Request | Inside adapter | Agent command | Send through verified report |
| --- | ---: | ---: | ---: |
| 16-token screen · `labreq-ef264165dcb9a6cfb31011f7` | 11.864 s | 12.013 s | 13.746 s |
| Full paired and warmed benchmark · `labreq-b1ca6fc30141ff49f0d4fde2` | 25.887 s | 26.041 s | 26.117 s |

The wall time starts after release preparation and includes mailbox admission, three separate launches and Manager verification. The full run used a separate contract without the decode screen, 128 tokens per prompt in all three arms and the existing `promote_warmed_on_smoke_pass` benchmark option. Its candidate then completed three fresh/extended pairs with confirmed slot resets and 4,096-token context. The paired phase took 16.502 s and the warmed phase 9.385 s. The first attempt without slot storage returned HTTP 501 on reset. Both timed configurations above enabled container-local slot storage.

To repeat, follow the [mailbox instructions](../../../../../deploy/lab_agent/README.md#short-decode-screen-on-spark-gb10) with the pins below. Use `-m {pack}/qwen2.5-1.5b-instruct-q8_0.gguf -ngl 99 -c 2048 -np 1 -lv 3 --no-warmup --offline --slot-save-path /tmp`. Set seed 42 and temperature zero. Use `uncached` with “Continue listing the positive integers separated by commas: 1, 2, 3, 4,” and `extended` with “ 5, 6,” appended. Require activation, opt-out and greedy token parity. The screen budget was 90 seconds.

| Identity | SHA-256 |
| --- | --- |
| Stock OCI configuration | `c5d228b18cc60e95c32dad09fe1d0cd53de99609cfcf5d999a9bb5655594db32` |
| Candidate OCI configuration | `6d153daeb4fea0f28e5ece6331b32995988b5b418f4d0521e4a491016ea38355` |
| Model pack | `075f0c6007a53217b9246a28d97bf04f48342063228961eb2a530f9d7d3f09ce` |
| Screen plan | `b2864fba15abfef5e9d5e9e4a28932503ea3326a69ab8534fdc5ee0c784203bc` |
| Verified screen report | `6be74212ff44e7e7d74571ca31ec5c61a394375730bfaeec5350110c8f096af7` |
| Verified benchmark report | `e6409f84ab9ccd6745ee07429a103d38cba9de92cb5b04d7930413137eeeaf86` |
