# Verification

| Acceptance | Evidence |
| --- | --- |
| 1 | `integrations/m2/assess.test.mjs` and `adapter.test.mjs` exercise throughput, latency, sampled memory, existing TTFT mappings, and rejected comparisons. `test_reproduction_host.py` exercises two different primary metrics through the same CLI and HTTP Lab Manager. |
| 2 | `reproduction.test.mjs` exercises the lost acknowledgement, authoritative absence, ambiguous outcomes, reserved costs and late evidence. `test_reproduction_bridge.py` exercises concurrent same-key native sends and interrupted delivery. |
| 3 | `test_reproduction_host.py` submits a decode request, stops the controller, posts a report while it is offline, restarts the controller and observer, and recovers the same assessment after another restart. A TTFT reproduction with a failed decode guard keeps the opportunity closed. |
| 4 | The CLI fixture checks native Lab messages, budget, observer report count, durable evidence and status. The adapter tests cover exclusion of diagnostic runs. The deployment overlay and observer entry point use their existing read-only setup. |

From the package root run `node --test rsi/tests/*.test.js integrations/m2/*.test.mjs` and `node scripts/verify-policy.mjs`. On Linux with M2 Python dependencies installed and Node 24 on PATH, run `python -B -m unittest discover -s integrations/m2 -p "test_*.py" -v`.

The local review build passed 133 Node tests and all 15 Linux integration tests. The manifest verified 32 policy and skill files. The Linux tests used authenticated loopback HTTP, native Factory and Lab Manager writers, a Lab agent and separate controller and observer processes.

For installation acceptance, use the documented [producer command](../../integrations/m2/reproduction.md) with the real Spark, deployed benchmark, and approved package and human budget. Stop RSI after the Lab accepts the request. Allow the Spark to finish while RSI is offline. Restart using its frozen key, verify one native request and execution, and resolve the report digest, guard results, budget charge and final assessment. Fixture timings are synthetic; installation verification requires the returned Spark measurements.
