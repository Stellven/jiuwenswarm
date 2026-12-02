## Official demo hardware

| Role | Hardware | Workload |
|---|---|---|
| Software Factory | Intel PC server with 192 GB RAM and two 16 GB RTX 4080 Ti GPUs, as listed in the hardware plan | Run the Software Factory and compile inference engines |
| Test Lab | One DGX Spark | Test delivered inference engines and run LLM inference |

The team may connect two DGX Sparks later to increase available GPU memory in the Test Lab.

## Demo runs

| Demo | What it proves | How to run from the checkout | Mode |
|---|---|---|---|
| Scheduler | Exercises finalization, dispatch, capsule check feedback, node verifier failure and revision, error retry, pause and replan requests, parallel nodes, and the Muse scheduler brief. | `python scripts/factory/demos.py --only scheduler` | Offline |
| Repair drill | A real checker tool rejects the scripted actor’s recipe. The actor corrects the recipe under the same final. A scripted node verifier failure then exercises scheduler revision and a second actor attempt. | `python scripts/factory/demos.py --only repair` | Offline |
| Muse revision 8 example | Validates the migrated format-2 contract and verifies that the derived task and plan match the checked-in files. | `python scripts/factory/demos.py --only muse` | Offline |
| Delivery loopback | The HTTP mailbox receives a full pack, reuses it on resend, accepts a one-shard update and refuses corrupt bytes. The lab verifies and admits all three releases. | `python scripts/factory/demos.py --only delivery` | Offline |
| Pack resend | The first send moves both shards. A resend moves zero bytes, a metadata edit moves only the changed headers, and an interrupted upload resumes from its acknowledged offset. The lab verifies each release. | `python scripts/factory/demos.py --only pack-resend` | Offline |
| Live repair drill | A Jiuwen scheduler uses the configured model API to finalize the contract and issue the repair brief. The actor and reviewer replies are scripted and use the synthetic pack and checker tool from the offline drill. | `python scripts/factory/demos.py --live --only repair-live` | Live |

Run the scheduler smoke directly to retain its store for inspection:

```bash
python scripts/factory/smoke_scheduler.py --keep
```

The first line prints the scratch `FACTORY_HOME`. With that home, run
`jiuwenswarm-factory show s1` to read the first scenario's simulated decisions
and evidence.
