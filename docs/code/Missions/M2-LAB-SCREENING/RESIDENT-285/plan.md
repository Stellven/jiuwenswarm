# Implementation and verification

| Block | Procedure |
| --- | --- |
| B01 | Check Manager policy, Lab Client selection, target and identical admissions before queue submission. Test refusal and idempotent replay. |
| B02 | Use the existing recorder, lease and cleanup guardian. Compare the same llama.cpp context sequence in resident and isolated modes on GB10. |
| B03 | Replay the collected evidence on the Manager. Exercise partial logs, output changes, timing drift, missing activation, failed cleanup, retry and promotion barriers. |
| B04 | Run focused Factory CI, ordinary A/B regression tests and the optional decode screen against the separate #284 implementation. |
