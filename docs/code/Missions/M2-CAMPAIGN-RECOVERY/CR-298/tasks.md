# CR-298 work and evidence

[TASK](TASK.md) · [Spec](spec.md) · [Runbook](plan.md)

| Work | Block and check | Evidence |
| --- | --- | --- |
| T001 | B01/V01, AC-001 | The smallest normal-path retry failed before implementation with `FileExistsError` from `WaveExecutor.run`. The legacy Planner-ID fixture now passes. An unrelated verified graph identity and changes to graph or contract bytes are refused. |
| T002 | B02/V02, AC-002 | An offline retained batch resumes in the original Controller store. A pre-existing certified result is consumed once. A fresh result is built and finalized through the managed stages in a reduced-budget five-iteration fixture. An interruption after wave 1 re-enters at the original pending iteration, with the certified parent, all four later iterations and exactly nine previously unadmitted batch submissions across the schedule. The fixture uses real Factory persistence and local source custody, with synthetic model, build and Lab calls. |
| T003 | B03/V03, AC-003 | Dry-run and rollback preview preserve byte hashes. Root, Factory and physical lease conflicts, a Factory pause, a stale checkpoint and ambiguous unadmitted or partially built stages prevent execution. The fixture's physical UUID lock names refer to ordinary scratch files. |
| T004 | Integrated live acceptance | Blocked. The approved combined reviewer environment and compatible legacy Lab adapter require separately authorized qualification. Live diagnostics provide retained identity and protocol evidence. |
| T005 | #319, AC-001 and AC-002 | Offline ASGI and native Scheduler fixtures cover the ordinary re-pause, both retained release formats, exact repair, immutable first receipt, authorization and drift refusals, permanent and missing review evidence, and a fresh bounded retry through a passing check. |

## Candidate, commands and results

The checkout is `codex/20261214-campaign-recovery` from M2 `3f4c70d38748e468ed0edfd356a4acf59c4f8593`. The batch recovery boundary is commit `419870af5`; the next local commit contains schedule continuation and the runbook.

- The original failing command was `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/factory -p test_gui_campaign_recovery.py -v` against the initial single regression at the M2 base. The transcript is `/home/tcpuser01/logs/20261214-m2-worker/campaign-recovery/red.log`.
- The exact focused command is in `/home/tcpuser01/logs/20261214-m2-worker/campaign-recovery/verify-final-candidate.sh`. It uses Python 3.12 from the existing environment, a scrubbed process environment, home-backed `TMPDIR` and `--basetemp`, and a blank CUDA device list. The focused result is 45 passed with zero skips. The transcript and JUnit file are `final-candidate-focused.log` and `final-candidate-focused.xml` in the same log directory.
- The exact read-only commands are in `/home/tcpuser01/logs/20261214-m2-worker/campaign-recovery/diagnose-candidate-readonly.sh`. Both use the original retained root with no apply flag and a scrubbed process environment. The batch diagnostic verified the original task and returned `resume_batch`. The continuation diagnostic returned `lab_compatibility_blocked` with the legacy Q4_K_M suite, 4 admitted deliveries, 124 unadmitted deliveries and four original iterations after the current wave. Bounded outputs are in `live-candidate-batch-diagnostic.log` and `live-candidate-continuation-diagnostic.log`.
- The related sanitized historical observation is `/home/tcpuser01/logs/20261214-m2-worker/frontend-truthfulness/live-observation.log`. It shows the original worker had the reviewer endpoint configured and lacked the reviewer model. The scrubbed diagnostic environment independently reports reviewer readiness as false.

For T005, the candidate is the local patch on `47a7d6d94`. Run in a scrubbed environment with a private home-backed `TMPDIR`, private pytest base directory, and no GPU devices. The fixtures use temporary Factory stores, file leases, synthetic reviewers and in-process HTTP.

```sh
~/jiuwenswarm-m2/.venv/bin/python -m pytest -q --tb=short -o addopts='' -o log_cli=false \
  -p no:cacheprovider --basetemp "$TMPDIR/pytest" \
  tests/factory/test_gui_campaign_recovery.py tests/factory/test_node_verifier_retry.py \
  -k 'operator_repair or transport_repair'
```

The focused run passed 5 tests. The broader CPU selection of the same files (`-k 'not operator_recovery and not continuation_runs_only_remaining_batches_and_iterations'`) passed 24 tests with 5 deselected. The inherited HTTP and full-wave fixtures rely on event-loop wakeups unavailable in this sandbox. Browser and live Q4 qualification were outside these runs.
