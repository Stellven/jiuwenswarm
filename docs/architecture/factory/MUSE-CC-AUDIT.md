# Muse capsule checks and node verification

Each row describes one node attempt. Tools named together in a CC cell are mandatory checks from the authored Muse revision. Each CC signs once. The node verifier reads all submitted outputs, traces, host measurements and signed release identities together.

## Muse 2-bit demo revision 9

| Node | Responsible CC and checker work | Node verifier's decision |
|---|---|---|
| pin_inputs | Muse NVFP4 reader checks scale layout. Engine inspector checks the pinned stock commit in the clean checkout. | Do the checkpoint and checkout pins cover the requested inputs and resources? |
| ingest_nvfp4 | Muse reader checks converter code with the tiny runtime fixture and checks the generated pack against checkpoint headers. Source workbench checks patch applicability. Capped runner checks the conversion replay. | Do the converter, pack and production evidence identify the same candidate? |
| wire_expert_scales | Scale wiring checks scope, compilation, parity and numerical fixtures. Source workbench checks patch ownership. Capped runner checks the fixture receipt against that patch. | Does the complete change meet the wiring contract under both gate settings? |
| build_base_engine | Capped runner checks the executable against the build receipt and checks the capped smoke run against that executable. The host validates the source bundle. | Do source, executable, memory evidence and cold response agree? |
| requant_2bit | Weight pack compiler checks the recipe and pack census. Capped runner checks the quantization replay and the eight-request smoke evidence. | Does the produced pack meet the target type, size, provenance and run criteria? |
| size_prefill_batch | Prefill sizer checks the paired measurements and buffer accounting. Capped runner checks both sets of retained observations and attempt keys. | Do the measurements support the chosen batch size within the budget? |
| build_image | Builder checks the executable, image, build record and startup receipt. The host checks image provenance. | Do both arm configurations identify the accepted image, pack and prefill parameters? |
| deliver_to_lab | Lab manager checks its handoff. The host checks the sent package, origin, contract digest and workload coverage. | Does the delivery contain the requested subjects, arms, checks and metrics? |

## Muse Q2 TTFT revision 2

| Node | Responsible CC and checker work | Node verifier's decision |
|---|---|---|
| pin_inputs | Muse reader checks both scale planes. Engine inspector checks the clean stock checkout. | Are the shard, prompt, checkout and disk pins established? |
| ingest_nvfp4 | Muse reader checks the converter fixture and the fresh pack. Source workbench checks the converter patch. | Do conversion receipts, cap and manifest identify the same fresh output? |
| wire_expert_scales | Scale wiring checks compilation, parity and numeric evidence. Source workbench checks the same patch. | Does the wiring change meet the gate and runtime criteria? |
| build_base_engine | Builder checks the E0 build receipt, source identity, executable digest and SM121 flags. The host validates the bundle. | Does the cold baseline response match the built subject and memory evidence? |
| requant_q2 | Weight pack compiler checks the Q2_K recipe and the resulting pack. | Does the evidence establish precision, the 250–320 GB range, held-out agreement and disk usage? |
| record_profile | Runtime event recorder checks the emitted profile against its checker rules. | Do phase counts, trace consistency, calibration digest and prompt separation satisfy the contract? |
| port_ttft_cache | Expert weight cache checks the gated feature. Source workbench checks the same patch. | Do the measured gate-off parity and gate-on seed hits meet the requested stage? |
| build_candidate | Builder checks the node-owned E1 build receipt. The host verifies the stored E0 and E1 source bundles. | Does the cold E1 smoke evidence show the requested response and activation? |
| deliver_to_lab | Lab manager checks its handoff. The host validates the sent package and workload coverage. | Does the delivery identify the proper baseline, candidate and test work? |

## Tool policies

The reader, pack compiler and capped runner use separate rows in `checker.tools` for their different outputs and policies. For example, the capped runner checks the build receipt before it checks the smoke evidence against the built executable. The capsule checker agent runs once after its mandatory tool invocations pass. A failed tool stops that capsule check. The node verifier uses the resulting sign-offs for the same candidate.

## Staged Muse revisions

| Revision | Node count | CC sign-offs | Tool checks by output | Checker boundary |
|---|---:|---:|---:|---|
| R8 rev9 | 8 | 15 | 18 | Retained conversion and quantization evidence, capped smoke and offline image startup |
| Q2 TTFT rev2 | 9 | 13 | 13 | The TTFT cache CPU fixture reaches compilation. Runtime acceptance still needs target evidence. |
| R9 nodes2 | 6 | 6 | 4 | Pinned inputs, prefix plan and build seal precede hardware measurement. The runtime checker delegates to the existing demo adjudicator. |
| R10 nodes2 | 5 | 5 | 2 | Named trace and fixture seals come from the GPU kernel lab checker. |
| R11 nodes2 | 6 | 6 | 2 | The cache checker evaluates the seeding premise and candidate patch. The host gate supplies fixture evidence. |

The wiring runtime checks require the operator model-run grant and fixture inputs. Contract loading, plan validation and CPU fixtures verify the boundaries in this table. Acceptance for target measurements requires the corresponding run evidence.
