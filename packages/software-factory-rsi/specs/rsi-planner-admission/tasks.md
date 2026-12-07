# Verification

For a systemd deployment, exercise the private compile socket from the hardened admission namespace on both the reproduced case and its control. Compare each full compiled result to the trusted stock compiler output before enabling the timer. Verify the timer's working directory, the socket's owner and mode, and the admission and activation receipts after a timer tick.

Run `python -m pytest tests/factory/test_rsi_planner_admission.py tests/factory/test_ai_planner.py` on the Linux Factory host with Node 24, bubblewrap, Java and TLC. The integration creates distinct Studio plans from fixed replies, then records a scheduler correction from eight turns to four. It exercises both a pinned Git change and a recorded proposer response through the RSI service. Assertions cover the control graph, activation, Studio selection, restart deduplication, the scheduler handoff pin and automatic rollback after a later correction. A separate test uses the Factory replay engine to reconstruct a scheduler dependency change.

The historical delivery run retained the original graph, request, reason and resulting contract revision. The available catalog differed from the accepted catalog. A separate reconstructed delivery case reached the current TLC verifier and failed its workspace assumption. Neither case supplied a passing historical admission.
