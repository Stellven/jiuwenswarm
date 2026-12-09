# Uniform IQ2_XS on Toronto Spark

MiMo-V2.6-Flash-MOPD Uniform IQ2_XS is registered as `uniform-iq2-xs` on `tpc-spark-001`. The native inventory at `~/.config/lab-loop/models.json` also carries the full model name as an alias, matching the sealed Run 1 contract. Both shards were already in the mailbox blob store. The worker opens them under their sealed filenames in the read-only view at `~/.local/state/lab-loop/mailbox/blobs/views/pack-3431d7eb703e7b10aa6c3f8d9561c1fc`.

The [pack manifest](pack-manifest.json) pins both shard names, sizes and SHA-256 digests from `labreq-7b5eaf25c449361298c13dc2`. It covers 94,036,254,336 bytes. The manifest file SHA-256 is `ad4bbce706df1599a65247a6f958b192532c1b86ae356c210e56a57513ec248c`. The verified pack identity is `9ab7b33b10433cd246c2e93d8166a4be069deefada82126971bcdbf895cacc18`. The retained producer metadata did not record a source revision for these exact shards.

## Register or verify on another Lab worker

1. Use the manifest to check which sharded weights are already present and stage only missing files. Expose the verified files in one service-readable directory under the names in the manifest.
2. Add `uniform-iq2-xs` to the worker’s model inventory with the full model name as its alias. Use the staged directory as `root`, the copied manifest path as `manifest`, and `MiMo-MOPD-uniform-iq2-xs-00001-of-00002.gguf` as `entrypoint`. Preserve the target’s local launch settings. [Lab Agent inventory instructions](../../../../deploy/lab_agent/README.md#asynchronous-m2-mailbox)
3. Use the Agent’s Python environment to run the existing verifier. If the worker just gained an inventory, point `FACTORY_LAB_MODELS_MANIFEST` at it in `worker.env` and restart the idle Agent. With the inventory active, preflight can verify the sealed request before the operator releases its queue entry.

```bash
LAB_MODELS="$HOME/.config/lab-loop/models.json"
python -m jiuwenswarm.factory.lab_source_models uniform-iq2-xs --manifest "$LAB_MODELS"
```

## Recorded checks

- The deployed Agent passed preflight for `labreq-d27d24e981e797b80ae48e4c` using the service environment. Both names and digests matched the live Run 1 request. Receipt #48 still carried its earlier `waiting_prep` hold at verification time. [Run 1 custody](https://github.com/Stellven/jiuwenswarm/issues/158#issuecomment-7565560632)
- The same two shards passed an earlier live inference smoke on Toronto under `labreq-b8f7defe8bf3b86e776e7dce`. The validated report SHA-256 is `e78ebac83717963e91b5c3f6f0475a81d4d540ed69c6875bf2d2a92710881696`.
- Staging and verification for the remaining requested quantizations are tracked in [#104](https://github.com/Stellven/jiuwenswarm/issues/104).
