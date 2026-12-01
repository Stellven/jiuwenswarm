# Decision register

This register implements M0. The supplied policy and source documents remain unchanged. An owner below is a named responsibility, not a claim that a person has accepted it. Unresolved decisions block only operations that depend on them. Nothing here grants RSI authority to change policy, scoring, custody or budgets.

Runtime configuration lives in `rsi/profiles/runtime-profile.json`. It copies the proposed starter values and adds explicit, proposed local resource bounds. Target profiles must separately freeze calibrated margins, guards, split handles and limits. The budget is supplied by the human. Domain vocabulary belongs to the domain profile and future adapter, not the controller.

| Question | Configuration or named owner | Implementation disposition |
|---|---|---|
| 1 | Factory schema owner; adapter mapping manifest | Use CC, verifier and Planner as the factory target kinds; native schema extension and write authority must be verified by the future adapter. |
| 2 | Factory schema owner; attribution mapping | Internal routing supports implementation, verifier and binding/composition; missing capability stays an author request. Unknown native enums block dependent actions. |
| 3 | Factory schema owner | Must confirm the meaning of binding_composition in the mapping; do not infer a native mapping from its name. |
| 4 | Contract owner | Report infeasibility. A change to the input contract requires human approval under section 5. |
| 5 | opportunity.min_runs, opportunity.min_distinct_tasks, factory_confirmation.min_fresh_tasks | Proposed thresholds remain configurable before a session freezes them. |
| 6 | Custodian; split handles in target profile | Labelled good and bad outputs stay in independent custody. No hidden cases enter proposer context. |
| 7 | Lab owner; operation capability manifest | Lab must establish halted-candidate retention. Missing labelled evidence blocks verifier qualification. |
| 8 | Domain playbook owner | Playbook is versioned separately and can only evolve through an improver session. Owner must authorize its mutable paths. |
| 9 | Lab owner; read capability authorization | Evidence bundles can be read only through authorized capabilities; no guessed service access. |
| 10 | Lab owner; manifest/readiness per operation | Each collector, scheduling and recovery capability is declared and independently checked; missing returns remain unavailable. |
| 11 | cost_for_gain.measure; scoring owner | Starter measure is median total tokens; duration remains separately reported. The accepted metric must be frozen in the target profile. |
| 12 | Scoring owner; open_decisions.scoring_extensions | Default is unresolved. Owner must accept/freeze cost rule, lineage floor and guards before qualification. RSI cannot approve its own scoring rule. |
| 13 | Critic service owner; proposer/critic identities | Critic uses a separate context and identity. No built-in model service is assumed or called. |
| 14 | Verifier owner and custodian | Owner supplies hardened verifier; custodian holds it. Missing probe blocks live promotion. |
| 15 | Store owner | Local SQLite event journal and immutable content-addressed records; future native mapping may retain the same envelope. Prior entries cannot be revised. |
| 16 | experiment, critic, ledger, guards and cost_for_gain profile sections | All copied numeric thresholds remain proposed. No measured effectiveness is claimed. |
| 17 | Factory schema and authorization owners | Native records must permit authenticated RSI selection, session start, admission and standing changes; human only supplies budget/ceiling. |
| 18 | Domain vocabulary owner | Keep ambiguous aliases in the domain mapping, never hardcode a scheduler/cache interpretation in the core. |
| 19 | Domain vocabulary owner | Adapter maps throughput/generation terminology to the contract quantity only after confirmation. |
| 20 | Lab interface owner | Proposed lab component names are not assumed to be callable APIs. Logical interfaces and readiness checks are supplied. |
| 21 | Lab and referee owners | Lab measurements and independent parent/child qualification are separate capabilities; neither a candidate nor the proposer can attest its own result. |
| 22 | Human budget; experiment.run_size | Frozen request and budget determine permitted work. No lab or factory execution is performed by this build. |
| 23 | Lab collector owner; required_returns and capability manifest | Null/unavailable stays distinct from measured zero, candidate failure and infrastructure failure. |
| 24 | Artifact delivery owner | Kernel sources are not presumed available. Adapter reports delivered artifact inventory. |
| 25 | Contract/scoring owner; target profile margins and guards | Unset margins/guards prevent session start; no after-result defaults. |
| 26 | Lab measurement owner; open_decisions.metrics_switch_scored_runs | Unresolved by default. Owner must freeze whether this switch is allowed, with paired settings and measured overhead. |
| 27 | Factory instrumentation owner; open_decisions.diagnostic_image_authority | Null/unset authority blocks requesting a diagnostic build. Diagnostic artifacts never become delivered-image speed evidence. |
| 28 | Lab interface owner | Supply the missing proposed interface document or an authoritative replacement. No claims are made about its contents. |
| 29 | Human; budget.autonomy_level_ceiling | New factories start A0. Starter suggests A2 but cannot set or raise the human ceiling. |
| 30 | autonomy.a2_needs_sound_diagnoses, a3_needs_clean_admissions, a4_needs_clean_promotions | Proposed counts remain configurable; one-step ascent, fault descent and irreversible prohibition are fixed policy. |
| 31 | Custodian; improver.min_closed_opportunities and min_recurring_sessions | Custodian supplies replay set and outcome provenance. Proposed counts do not establish replay validity. |
| 32 | Adapter maintainer and independent verification owner | No factory adapter is shipped. Per-operation verification must establish environment, identity, containment and idempotency. |
| 33 | Policy owner | Sections 1–10 override the portable package and older native records. No legacy human approval gates are imported. |

## Additional ambiguities and precedence

* The Planner owns workflow selection and its library. Source attribution requires evidence from the adapter. Historical `workflow` target records map to `planner` when read into memory.
* Section 4's one-image rule applies to engine experiments. Factory experiments may produce distinct images, as `spec/RECORDS.md` rule 6 clarifies. All other frozen controls must match.
* Missing telemetry is null/unavailable; a candidate-caused missing trial is failure in the full denominator; a lab failure is invalid; unknown causality stays unresolved. These are separate states.
* Section 6 proposes scoring extensions while question 12 says they are not in force until accepted. Scoring-owner acceptance must be explicit in a frozen target profile. The builder cannot accept them on the owner's behalf.
* Section 6 expresses cost allowance as a rate times pass-rate gain, while the starter names a cost per additional pass. `open_decisions.cost_rate_units` remains unresolved. The scoring owner must freeze units and the exact formula; the controller does not rescore referee evidence.
* The policy has no attestation expiry interval or permitted clock skew. `attestation.maxAgeMs` and `attestation.clockSkewMs` default to null; the custodian must set them before signature verification can authorize a result.
* Inspection is required at A0 and A0 requires a budget, although the example `init` command omits a budget argument. The CLI supports budget setup before inspection; no budget is silently invented.
* Section 5's deterministic prohibition on scoring terms can conflict with legitimate verifier edits. The frozen target's protected paths and review inputs remain authoritative; the critic may conservatively reject such a change. The policy owner must clarify exceptions rather than the builder weakening the rule.
* The record visibility rule is enforceable at the context boundary, but process/file-system isolation is an adapter deployment requirement. A role string is not an operating-system identity. Hidden raw data and signing private keys must not be placed in the RSI worker workspace.
* SQLite and the event journal are intended for one trusted controller process. Agents receive bounded data contexts and no direct store, filesystem, budget or dispatch capability. OS-level custody and credential separation require deployment verification.

## Implementation choices

Node.js 24, ESM and built-in SQLite/crypto/test modules provide an offline, dependency-free implementation on the supplied Windows host. No language was mandated by the specification. The directory layout follows the build plan, with separate `workflow/` and `critic/` modules.

The JSON runtime profile supports all configuration shapes. A strict data-only YAML subset handles the supplied starter/budget shapes; advanced YAML tags, aliases, merge keys and executable constructors are rejected. Local inspection resource bounds and loop bounds are configurable proposed values, not calibrated facts.
