# engine.ssd_streaming_lab checker

**Job:** Produce bounded positional read ranges, a modeled schedule or byte-exact reads from the owned fixture.

**Rules:**

1. For a plan or estimate, check the original offsets and lengths against the coalesced intervals, permitted gap and maximum read length. Preserve duplicate input ranges for reconstruction and label estimated lane costs as modeled.
2. For a read_fixture claim use its actual returned hex slices and peak in-flight count. Decode and compare each slice in input order with the corresponding UTF-8 source bytes and check the bounded worker count.

**Planted faults:**

- Silently drop a duplicated range when returning the reads. Rule 2 compares every requested position.
- Report a modeled lane schedule as completed reads. Rule 2 requires the fixture's returned bytes.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Check requested slices in order against the original bytes, or reconstruct the range plan and schedule. Supported capsule checks are `read_fixture` (`fixture_slices`), `plan` (`range_coverage`), `evaluate` (`modeled_schedule`).
