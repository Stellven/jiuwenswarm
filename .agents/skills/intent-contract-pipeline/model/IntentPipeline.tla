---- MODULE IntentPipeline ----
\* Formal statechart model of the Intent Compiler -> Stage-0 / Ground / Verify -> M2 Planner admission pipeline.
\* Every action, variable, and invariant maps 1-to-1 to repository code
\* (see .agents/skills/intent-contract-pipeline/SKILL.md for the exact file:line coverage table).

EXTENDS Naturals

VARIABLES
    phase,                      \* "init" | "stage0_plan" | "stage0_locked" | "entered" | "ground_failed" | "clarified" | "grounded" | "llm_ready" | "verified" | "tampered" | "admitted" | "refused"
    entry,                      \* "none" | "gui_stage0" | "http_direct" | "python_api" | "cli_ground"
    req_case,                   \* "none" | "run1_iq2xs" | "run2_short_parent" | "run3_multipack_dict" | "ambig_mimo" | "misbind_muse" | "misbind_pro" | "digest_tamper" | "planner_finding" | "grounding_finding"
    stage0_state,               \* "none" | "AWAIT_CONFIRMATION" | "READY_TO_LOCK" | "HANDOFF_TO_STAGE1_COMPILER"
    params_preserved,           \* BOOLEAN: all Run 1/2/3 grounding/delivery/pack params survived into ground.yaml
    misbound,                   \* BOOLEAN: request resolved to a conflicting/mismatched catalog target
    llm_invoked,                \* BOOLEAN: LLM / decision authoring step executed
    has_stock_ref,              \* BOOLEAN: measurement.stock_report_ref grounded
    has_stock_policy,           \* BOOLEAN: measurement.shared_stock_policy grounded
    delivery_mode,              \* "none" | "source_only" | "built"
    has_build_obligation,       \* BOOLEAN: contract emits deliverable.kind = "build"
    has_short_parent_mismatch,  \* BOOLEAN: short >=7-char parent.commit != 40-char engine.revision (rev_matches TRUE, != TRUE)
    n_baseline_unmet,           \* BOOLEAN: open.needs N-baseline emitted with met = FALSE blocking verification
    contract_state,             \* "none" | "draft" | "accepted" | "resolved"
    contract_disposition,       \* "none" | "resolved" | "clarification_required"
    status_state,               \* "none" | "pending" | "running" | "clarification_required" | "succeeded" | "failed"
    compiler_verified,          \* BOOLEAN: intent_compile.py verify (assemble_core + check_core) exited 0
    planner_compatible,         \* BOOLEAN: req.problems() = [] /\ req.grounding_problems() = []
    digest_valid,               \* BOOLEAN: handoff contract_sha256 / raw_yaml untampered
    planner_admitted,           \* BOOLEAN: ai_planner.admit_contract() returned admitted = TRUE
    planner_source_only         \* BOOLEAN: requirements.to_contract() projected scope.source_only = TRUE

vars == <<
    phase, entry, req_case, stage0_state, params_preserved, misbound, llm_invoked,
    has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
    has_short_parent_mismatch, n_baseline_unmet, contract_state, contract_disposition,
    status_state, compiler_verified, planner_compatible, digest_valid,
    planner_admitted, planner_source_only
>>

ReqCases == {
    "run1_iq2xs",
    "run2_short_parent",
    "run3_multipack_dict",
    "ambig_mimo",
    "misbind_muse",
    "misbind_pro",
    "digest_tamper",
    "planner_finding",
    "grounding_finding"
}

\* Requests that fail closed during target/pack binding (so_binding / so_packs / _resolve_target_binding)
FailsBinding(r) == r \in {"ambig_mimo", "misbind_muse", "misbind_pro"}

Init ==
    /\ phase = "init"
    /\ entry = "none"
    /\ req_case = "none"
    /\ stage0_state = "none"
    /\ params_preserved = TRUE
    /\ misbound = FALSE
    /\ llm_invoked = FALSE
    /\ has_stock_ref = FALSE
    /\ has_stock_policy = FALSE
    /\ delivery_mode = "none"
    /\ has_build_obligation = FALSE
    /\ has_short_parent_mismatch = FALSE
    /\ n_baseline_unmet = FALSE
    /\ contract_state = "none"
    /\ contract_disposition = "none"
    /\ status_state = "none"
    /\ compiler_verified = FALSE
    /\ planner_compatible = FALSE
    /\ digest_valid = TRUE
    /\ planner_admitted = FALSE
    /\ planner_source_only = FALSE

\* ---------------------------------------------------------------------------
\* 1. Entry Actions
\* ---------------------------------------------------------------------------

\* Stage-0 HTTP: POST /api/factory/intent/stage0/plan (factory_intent_http.py:584, stage0.py:444, so_stage0.py:584)
EnterGuiStage0 ==
    /\ phase = "init"
    /\ \E r \in ReqCases \ {"digest_tamper"} :
        /\ entry' = "gui_stage0"
        /\ req_case' = r
        /\ phase' = "stage0_plan"
        /\ stage0_state' = IF FailsBinding(r)
                           THEN "AWAIT_CONFIRMATION"
                           ELSE "READY_TO_LOCK"
        /\ params_preserved' = TRUE
        /\ status_state' = "none"
        /\ UNCHANGED <<misbound, llm_invoked, has_stock_ref, has_stock_policy, delivery_mode,
                       has_build_obligation, has_short_parent_mismatch, n_baseline_unmet,
                       contract_state, contract_disposition, compiler_verified,
                       planner_compatible, digest_valid, planner_admitted, planner_source_only>>

\* Direct HTTP: POST /api/factory/intent/runs (factory_intent_http.py:481-548, 634-638)
EnterHttpDirect ==
    /\ phase = "init"
    /\ \E r \in ReqCases \ {"digest_tamper"} :
        /\ entry' = "http_direct"
        /\ req_case' = r
        /\ phase' = "entered"
        /\ stage0_state' = "none"
        /\ params_preserved' = TRUE
        /\ status_state' = "running"
        /\ UNCHANGED <<misbound, llm_invoked, has_stock_ref, has_stock_policy, delivery_mode,
                       has_build_obligation, has_short_parent_mismatch, n_baseline_unmet,
                       contract_state, contract_disposition, compiler_verified,
                       planner_compatible, digest_valid, planner_admitted, planner_source_only>>

\* Python API: intent_compiler.compile_intent(...) (intent_compiler.py:1243-1394)
EnterPythonApi ==
    /\ phase = "init"
    /\ \E r \in ReqCases :
        /\ entry' = "python_api"
        /\ req_case' = r
        /\ phase' = "entered"
        /\ stage0_state' = "none"
        /\ params_preserved' = TRUE
        /\ status_state' = "running"
        /\ UNCHANGED <<misbound, llm_invoked, has_stock_ref, has_stock_policy, delivery_mode,
                       has_build_obligation, has_short_parent_mismatch, n_baseline_unmet,
                       contract_state, contract_disposition, compiler_verified,
                       planner_compatible, digest_valid, planner_admitted, planner_source_only>>

\* CLI Ground: system-ontology/compiler/intent_compile.py ground (intent_compile.py:454-564)
\* Preserves all CLI flags and structured --input JSON fields (including dict pack arm bindings).
EnterCliGround ==
    /\ phase = "init"
    /\ \E r \in ReqCases :
        /\ entry' = "cli_ground"
        /\ req_case' = r
        /\ phase' = "entered"
        /\ stage0_state' = "none"
        /\ params_preserved' = TRUE
        /\ status_state' = "running"
        /\ UNCHANGED <<misbound, llm_invoked, has_stock_ref, has_stock_policy, delivery_mode,
                       has_build_obligation, has_short_parent_mismatch, n_baseline_unmet,
                       contract_state, contract_disposition, compiler_verified,
                       planner_compatible, digest_valid, planner_admitted, planner_source_only>>

\* ---------------------------------------------------------------------------
\* 2. Stage-0 Confirmation Gate & Overlay Lock (stage0.py, so_stage0.py)
\* ---------------------------------------------------------------------------

\* Stage-0 confirm(lock=True) when blocking questions remain -> HTTP 409 Stage0GateError (stage0.py:573-577)
Stage0ConfirmBlocked ==
    /\ phase = "stage0_plan"
    /\ stage0_state = "AWAIT_CONFIRMATION"
    /\ phase' = "clarified"
    /\ contract_disposition' = "clarification_required"
    /\ status_state' = "clarification_required"
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, misbound, llm_invoked,
                   has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
                   has_short_parent_mismatch, n_baseline_unmet, contract_state,
                   compiler_verified, planner_compatible, digest_valid,
                   planner_admitted, planner_source_only>>

\* Stage-0 confirm(lock=True) when READY_TO_LOCK -> lock_and_materialize (stage0.py:580-619, so_stage0.py:834-894)
Stage0LockAndMaterialize ==
    /\ phase = "stage0_plan"
    /\ stage0_state = "READY_TO_LOCK"
    /\ phase' = "stage0_locked"
    /\ stage0_state' = "HANDOFF_TO_STAGE1_COMPILER"
    /\ UNCHANGED <<entry, req_case, params_preserved, misbound, llm_invoked,
                   has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
                   has_short_parent_mismatch, n_baseline_unmet, contract_state,
                   contract_disposition, status_state, compiler_verified,
                   planner_compatible, digest_valid, planner_admitted, planner_source_only>>

\* POST /stage0/{id}/compile -> prepare_compile_handoff + _launch_compile (factory_intent_http.py:334-392, stage0.py:621-707)
Stage0LaunchCompile ==
    /\ phase = "stage0_locked"
    /\ phase' = "entered"
    /\ status_state' = "running"
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, misbound, llm_invoked,
                   has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
                   has_short_parent_mismatch, n_baseline_unmet, contract_state,
                   contract_disposition, compiler_verified, planner_compatible,
                   digest_valid, planner_admitted, planner_source_only>>

\* ---------------------------------------------------------------------------
\* 3. Grounding & Binding (intent_compile.py:199-564, so_binding.py, so_packs.py)
\* ---------------------------------------------------------------------------

\* Ground exits 2 with JSON clarification -> compile_intent stops BEFORE LLM (intent_compiler.py:1397-1426)
GroundFailClosedClarification ==
    /\ phase = "entered"
    /\ FailsBinding(req_case)
    /\ phase' = "clarified"
    /\ contract_disposition' = "clarification_required"
    /\ status_state' = "clarification_required"
    /\ planner_compatible' = FALSE
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, misbound, llm_invoked,
                   has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
                   has_short_parent_mismatch, n_baseline_unmet, contract_state,
                   compiler_verified, digest_valid, planner_admitted, planner_source_only>>

\* An explicit parent prefix disagrees with the pinned non-stock revision.
GroundRejectParent ==
    /\ phase = "entered"
    /\ req_case = "run2_short_parent"
    /\ phase' = "ground_failed"
    /\ status_state' = "failed"
    /\ has_short_parent_mismatch' = TRUE
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, llm_invoked, misbound,
                   has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
                   n_baseline_unmet, contract_state, contract_disposition, compiler_verified,
                   planner_compatible, digest_valid, planner_admitted, planner_source_only>>

\* Ground exits 0 and writes request.json, meta.json, ground.yaml (intent_compile.py:535-564)
GroundSuccess ==
    /\ phase = "entered"
    /\ ~FailsBinding(req_case)
    /\ req_case /= "run2_short_parent"
    /\ phase' = "grounded"
    /\ misbound' = FALSE
    /\ has_stock_ref' = (req_case \in {"run1_iq2xs", "run3_multipack_dict"})
    /\ has_stock_policy' = (req_case = "run3_multipack_dict")
    /\ delivery_mode' = IF req_case \in {"run1_iq2xs", "run3_multipack_dict"} THEN "source_only" ELSE "built"
    /\ has_short_parent_mismatch' = FALSE
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, llm_invoked,
                   has_build_obligation, n_baseline_unmet, contract_state,
                   contract_disposition, status_state, compiler_verified,
                   planner_compatible, digest_valid, planner_admitted, planner_source_only>>

\* ---------------------------------------------------------------------------
\* 4. LLM Decision Authoring (intent_compiler.py:1503-1610)
\* ---------------------------------------------------------------------------

\* LLM authors decision.yaml. On Run 1 prompt ("Build it and run..."), emits O2 deliverable.kind = build
\* even when delivery_mode = "source_only" (live step1-run1-source-only/contract.yaml:119-126,255).
AuthorDecision ==
    /\ phase = "grounded"
    /\ phase' = "llm_ready"
    /\ llm_invoked' = TRUE
    /\ has_build_obligation' = (req_case \in {"run1_iq2xs", "digest_tamper"})
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, misbound,
                   has_stock_ref, has_stock_policy, delivery_mode,
                   has_short_parent_mismatch, n_baseline_unmet, contract_state,
                   contract_disposition, status_state, compiler_verified,
                   planner_compatible, digest_valid, planner_admitted, planner_source_only>>

\* ---------------------------------------------------------------------------
\* 5. Verify (assemble_core + check_core) & status.json (intent_compile.py:830-885, intent_compiler.py:1640-1785)
\* ---------------------------------------------------------------------------

\* Assembly supplies a default policy when a stock report is present.
\* Either intake check can return findings after independent compiler verification.
VerifyAndEmitStatus ==
    /\ phase = "llm_ready"
    /\ phase' = "verified"
    /\ contract_state' = "accepted"
    /\ contract_disposition' = "resolved"
    /\ has_stock_policy' = (has_stock_policy \/ has_stock_ref)
    /\ n_baseline_unmet' = (has_stock_ref /\ ~has_stock_policy')
    /\ compiler_verified' = TRUE
    /\ planner_compatible' = (req_case \notin {"planner_finding", "grounding_finding"})
    /\ status_state' = IF planner_compatible' THEN "succeeded" ELSE "failed"
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, misbound, llm_invoked,
                   has_stock_ref, delivery_mode, has_build_obligation,
                   has_short_parent_mismatch, digest_valid, planner_admitted, planner_source_only>>

\* Fault injection / transport tamper between verify and Planner admission (requirements.py:1426-1456)
TamperHandoffDigest ==
    /\ phase = "verified"
    /\ req_case = "digest_tamper"
    /\ digest_valid = TRUE
    /\ phase' = "tampered"
    /\ digest_valid' = FALSE
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, misbound, llm_invoked,
                   has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
                   has_short_parent_mismatch, n_baseline_unmet, contract_state,
                   contract_disposition, status_state, compiler_verified,
                   planner_compatible, planner_admitted, planner_source_only>>

\* ---------------------------------------------------------------------------
\* 6. M2 Planner Admission & Projection (ai_planner.py:788-881, requirements.py:61-62,1390-2269)
\* ---------------------------------------------------------------------------

\* ai_planner.admit_contract() admits when digest_valid /\ ~has_short_parent_mismatch.
\* requirements.py:61-62 (_is_source_only) ignores delivery.mode="source_only" when measurement is present,
\* so to_contract() sets scope.source_only = FALSE even on source_only contracts!
PlannerAdmit ==
    /\ phase = "verified"
    /\ planner_compatible
    /\ digest_valid = TRUE
    /\ ~has_short_parent_mismatch
    /\ req_case /= "digest_tamper"
    /\ phase' = "admitted"
    /\ planner_admitted' = TRUE
    /\ planner_source_only' = FALSE
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, misbound, llm_invoked,
                   has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
                   has_short_parent_mismatch, n_baseline_unmet, contract_state,
                   contract_disposition, status_state, compiler_verified,
                   planner_compatible, digest_valid>>

\* ai_planner.admit_contract() refuses on digest_mismatch (phase="tampered") or contradictory_provenance_binding (short parent_commit)
PlannerRefuse ==
    /\ (phase = "tampered" \/ (phase = "verified" /\ has_short_parent_mismatch))
    /\ phase' = "refused"
    /\ planner_admitted' = FALSE
    /\ UNCHANGED <<entry, req_case, stage0_state, params_preserved, misbound, llm_invoked,
                   has_stock_ref, has_stock_policy, delivery_mode, has_build_obligation,
                   has_short_parent_mismatch, n_baseline_unmet, contract_state,
                   contract_disposition, status_state, compiler_verified,
                   planner_compatible, digest_valid, planner_source_only>>

\* Terminal stuttering so CHECK_DEADLOCK passes cleanly
Done ==
    /\ (phase \in {"clarified", "ground_failed", "admitted", "refused"} \/ (phase = "verified" /\ ~planner_compatible))
    /\ UNCHANGED vars

Next ==
    \/ EnterGuiStage0
    \/ EnterHttpDirect
    \/ EnterPythonApi
    \/ EnterCliGround
    \/ Stage0ConfirmBlocked
    \/ Stage0LockAndMaterialize
    \/ Stage0LaunchCompile
    \/ GroundFailClosedClarification
    \/ GroundRejectParent
    \/ GroundSuccess
    \/ AuthorDecision
    \/ VerifyAndEmitStatus
    \/ TamperHandoffDigest
    \/ PlannerAdmit
    \/ PlannerRefuse
    \/ Done

\* ---------------------------------------------------------------------------
\* Invariants (Unweakened Promises)
\* ---------------------------------------------------------------------------

NoSilentMisbinding ==
    (phase \in {"grounded", "llm_ready", "verified", "tampered", "admitted", "refused"})
        => (~misbound /\ ~FailsBinding(req_case))

ClarificationStopsBeforeLLM ==
    /\ (phase = "clarified") => ~llm_invoked
    /\ FailsBinding(req_case) => ~llm_invoked

DigestMatchesAtAdmission ==
    (phase = "admitted") => digest_valid

EntryParamPreservation ==
    (phase = "grounded") => params_preserved

BaselineEvidenceConsistent ==
    (phase = "verified" /\ has_stock_ref) => ~n_baseline_unmet

DeliveryObligationConsistent ==
    /\ (phase = "verified" /\ delivery_mode = "source_only") => ~has_build_obligation
    /\ (phase = "admitted" /\ delivery_mode = "source_only") => planner_source_only

ResolvedStateConsistent ==
    (phase = "verified" /\ contract_disposition = "resolved") => (contract_state /= "draft")

SucceededImpliesPlannerCompatible ==
    (phase = "verified" /\ status_state = "succeeded") => planner_compatible

CompilerPlannerAgreement ==
    (phase = "refused" /\ digest_valid) => ~compiler_verified

====
