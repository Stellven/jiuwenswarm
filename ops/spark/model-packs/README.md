# Toronto Spark model pack inventory

On December 9, 2026, the authenticated mailbox on `tpc-spark-001` reported every sealed model shard present across the seven MiMo-V2.6-Flash-MOPD packs requested in #104. About 85 GiB was available on the internal SSD. The manifests list the ordered shard filenames, sizes in bytes, and SHA-256 digests. [Staging issue #104](https://github.com/Stellven/jiuwenswarm/issues/104)

| Native inventory ID and manifest | Sealed staging request | Source model revision |
| --- | --- | --- |
| [`uniform-iq2-xs`](uniform-iq2-xs/pack-manifest.json) | `labreq-7b5eaf25c449361298c13dc2` | Unrecorded |
| [`headroom-gate-up-mxfp4`](headroom-gate-up-mxfp4/pack-manifest.json) | `labreq-33b56b72b8443db8da33a72e` | Unrecorded |
| [`bpw25`](bpw25/pack-manifest.json) | `labreq-3167a776baf3f8b642e08625` | Unrecorded |
| [`headroom-down-iq3`](headroom-down-iq3/pack-manifest.json) | `labreq-8a9aa0d71428a7e6fe9c7b7b` | Unrecorded |
| [`asymmetric`](asymmetric/pack-manifest.json) | `labreq-e4ffdcb78fce45cfeac5a084` | `fa1fa132b750e66281864dc378d15aac2cf6bf1d` |
| [`headroom-gate-up-mxfp4-100gb`](headroom-gate-up-mxfp4-100gb/pack-manifest.json) | `labreq-77025768b636e2d43c9a96db` | `fa1fa132b750e66281864dc378d15aac2cf6bf1d` |
| [`q2k-gate-up-iq2-xs-down`](q2k-gate-up-iq2-xs-down/pack-manifest.json) | `labreq-fce4366c06765ac9f37b682f` | `fa1fa132b750e66281864dc378d15aac2cf6bf1d` |

The recorded revisions refer to `ggml-org/MiMo-V2.6-Flash-MOPD-GGUF`. Unrecorded entries have exact shard pins and need producer records to recover their source revisions. Six manifests match the standalone manifest pins in their sealed requests. The Uniform manifest was generated from the two shard pins in its sealed request.

For native deliveries, use the inventory ID as the contract's model name and pin the shard identities from its manifest. The Agent resolves the ID through `~/.config/lab-loop/models.json`. The mailbox can reuse the verified weight blobs for sealed releases that pin them. The worker's full inventory with local paths is at `~/.local/state/lab-loop/models/issue-104-status.json`.

The retained MXFP4 baseline remains readable at `~/ifbench/mimo-probe-20261202/converted/MiMo-V2.6-Flash-MOPD-MXFP4-BF16-text.gguf`. It is 172,932,488,384 bytes with SHA-256 `f06fc86d87c45203ab3e4924dca47cf96cb1d54e946794ea46926f9e86621fe6`, sourced from `XiaomiMiMo/MiMo-V2.6-Flash-MOPD` at `a4e75e0c97f418be3bca40d6371c3a09638c0b94`.

The same Uniform IQ2_XS shards passed a live inference smoke on Toronto and passed the Agent's preflight for the sealed Run 1 request. The existing Run 1 receipt #48 awaits operator release. [Registration and smoke evidence](uniform-iq2-xs/README.md)
