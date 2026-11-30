# Node level: how a node is defined, and why

This page explains the logic of the node (component) level: what counts as a node, where its boundary is drawn,
which questions its description answers, and what is fact and what is our judgement. Worked examples are in
`EXAMPLE.md`; every field is specified in `ontology/schema-reference.md`.

## 1. What a node is

A node is a part of an engine with **one responsibility**, described independently of any machine. The system
level says which nodes an engine has and what passes between them. The node level says what each one guarantees.

Two rules keep the levels apart:

- **A node file holds only what is true on every machine.** It may say it needs fast memory; it may not name a
  memory pool or an amount. What a node occupies on one machine, and whether it has anything to do there, is
  written in that machine's engine spec. So one set of nodes serves several machines.
- **What passes between nodes is declared once, at system level**, as a flow with a sender, a receiver, what it
  carries and when. A node does not list its own inputs and outputs. This removes the case where two ends of a
  connection disagree.

## 2. Where the boundary is drawn

Source code does not come divided into nodes. Dividing it is a judgement, so the format constrains it.

**A leaf node must do at least one of these:**

1. own a piece of run state;
2. run a policy (a rule by which the engine changes its own behaviour while running);
3. perform an operation of the model;
4. carry out a stage of a request;
5. sit on the engine's outer boundary (a flow to or from outside the engine);
6. send a plan or control flow to another node.

A unit that does none of these is not a node. It is folded into the node it serves and mentioned there. This
stops a decomposition of one node per source file, and it gives every node a reason to exist that can be checked.
The checker reports any leaf that fails the rule.

Further rules the checker enforces:

- every state has exactly one owning node;
- every operation of the model is performed by some node (unless the target does not serve that input kind);
- every stage and every policy of a target's spec is carried by some node;
- both ends of every flow exist;
- a subsystem lists its parts, and each part names it as parent.

**What this means for Strata.** The 51 nodes are our division of its code, made under these rules. "Adaptive
tier", for example, is a passage inside one large source file, not a module of that name. The facts inside each
node (numbers, rules, line references) are from the code. The boundaries are ours, and a different author could
draw some of them differently while still passing every check.

## 3. What a node description answers

A blank node description. Only five fields are required; the rest are filled when they apply.

| Field | | The question it answers |
|---|---|---|
| `parent` |  | Which component is it a part of? |
| `parts` |  | Which components does it consist of? |
| `role` | required | What kind of job is it? From a fixed list, so components of different engines can be compared. |
| `responsibility` | required | What is the one thing it guarantees? |
| `not_responsible_for` |  | What is easily mistaken for its job but belongs elsewhere? |
| `runs` | required | When does it work: at startup, per request, per step, in the background? |
| `implements_stages` |  | Which stages of a request does it carry out? |
| `performs` |  | Which operations of the model does it compute? |
| `state` |  | Which run state does it own, read or write? Every state has exactly one owner. |
| `needs_resources` |  | What kinds of resource does it need, without naming a machine? |
| `policies` |  | Which run-time policies does it execute? |
| `decisions` |  | Which choices shape its behaviour, and when is each fixed: at design, at startup, or while running? |
| `invariants` |  | Which rules must it never break? |
| `calls` |  | What can other components ask of it? |
| `verification` |  | How can it be checked on its own? |
| `observation_points` |  | What does it expose for measurement? |
| `equivalence` |  | Can it change the model's output, and under which condition? |
| `costs` |  | What is its stated cost in time, memory or data moved? |
| `claims` |  | What results does the source project state about it? |
| `mechanisms` |  | Which reusable optimisation hypotheses does it implement? |
| `sources` | required | What was the description written from: code, a header comment, documents, or a proposal? |
| `not_read` |  | What did the author not read? |
| `derived_from` |  | For a designed engine: which existing component was it reused or adapted from, and what changed? |

Roles available: `subsystem`, `file_reader`, `model_preparer`, `weight_loader`, `memory_planner`, `memory_governor`, `data_source`, `cache`, `assigner`, `executor`, `policy_runner`, `data_mover`, `host_loop`, `kernel_set`, `graph_runner`, `state_manager`, `table_reader`, `tokenizer`, `sampler`, `drafter`, `speculation_controller`, `draft_verifier`, `prompt_reader`, `conversation_store`, `scheduler`, `distributed_coordinator`, `api_server`, `supervisor`, `configuration`, `telemetry`.

A minimal node:

```yaml
kind: component
id: comp/<engine>/<name>
system: sys/<engine>
role: cache
responsibility: "Keep the most used experts in memory and answer whether a given expert is there."
runs: [startup, per_step]
state:
  owns: [residency_table]
invariants:
  - {id: inv/read-ready, text: "An expert is reported as present only after its weights have fully arrived."}
sources:
  - {ref: "src/cache.cpp:120-310", basis: code}
```

## 4. Why these fields

Each group exists because something downstream needs it.

| Group | Fields | Who needs it, and for what |
|---|---|---|
| Identity and job | `role`, `responsibility`, `not_responsible_for` | Anyone deciding which node a change belongs to; comparing engines |
| Behaviour over time | `runs`, `implements_stages`, `performs` | Checking that every stage and model operation is covered |
| State | `state`, `invariants` | Correctness: who may change what, and what must always hold |
| Choices | `policies`, `decisions` | The factory's search space: an undecided choice is something it may vary |
| Resources | `needs_resources` | Matching a node to a machine without tying the node to it |
| Effect on output | `equivalence` | Whether using it needs the requester's permission |
| Checkability | `verification`, `observation_points` | Testing a node alone; attributing measurements to a node |
| Trust | `sources`, `not_read`, `claims`, `costs` | Knowing how far each statement can be relied on |
| Reuse | `derived_from` | Building a new engine from an existing one, node by node |

## 5. How far each statement can be trusted

Every value that is a fact about the world carries how it is known, from weakest to strongest: `assumed`,
`simulated`, `derived`, `proposed`, `reported`, `vendor_stated`, `measured`. Every node carries what it was written
from: `code` (the implementation was read), `header_comment`, `docs`, or `proposal` (no implementation exists).

For Strata, all 43 leaf nodes cite the implementation, with file and line. Nothing was built or run. For the Muse
design, every node is a proposal and names the existing node it came from.

## 6. From one engine to another

A new engine is derived node by node (`tools/so_derive.py`). Each node of the existing engine is either:

- **reused**: same responsibility and behaviour. Numbers tuned for the old model are removed and become open
  choices again;
- **adapted**: same job, changed for the new model or hardware. The change and its cause must be stated;
- **not carried**, as *does not apply* or *postponed*, with the reason.

The checker refuses a derivation in which any leaf node of the main source engine is unaccounted for. For the
Muse design from Strata: 10 reused, 19 adapted, 9 do not apply, 6 postponed.

## 7. Known gaps in the node level

Found while writing Strata, not yet addressed. The main ones:

- `needs_resources` cannot distinguish pageable, page-locked and GPU-registered host memory;
- a feature that is off by default has no marker of its own;
- a policy can only control placement or execution, so admission and routing policies fit loosely;
- there is no timing value for "each draft step within a window" or "each launch";
- no role fits a node that only carries requests across a process boundary.
