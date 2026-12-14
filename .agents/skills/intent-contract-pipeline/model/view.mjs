export const title = "Intent Compiler -> Stage-0 / Ground / Verify -> M2 Planner Admission";

export const colors = {
  entry: "blue",
  stage0: "teal",
  ground: "purple",
  verify: "yellow",
  handoff: "tan",
  ok: "teal",
  stop: "orange",
  refuse: "pink",
};

export const state = (v) => {
  switch (v.phase) {
    case "init":
      return "Start";
    case "stage0_plan":
      return v.stage0_state === "AWAIT_CONFIRMATION"
        ? "Stage-0 Plan (Awaiting)"
        : "Stage-0 Plan (Ready)";
    case "stage0_locked":
      return "Stage-0 Locked";
    case "entered":
      return "Entered Compile";
    case "clarified":
      return "Clarification Required (Before LLM)";
    case "ground_failed":
      return "Grounding Failed (Parent Revision)";
    case "grounded":
      return v.params_preserved
        ? "Grounded (Params Intact)"
        : "Grounded (Params Dropped)";
    case "llm_ready":
      return "Decision Authored (LLM)";
    case "verified":
      return v.planner_compatible ? "Verified (Accepted)" : "Verification Complete (Intake Failed)";
    case "tampered":
      return "Handoff Digest Tampered";
    case "admitted":
      return v.delivery_mode === "source_only" && !v.planner_source_only
        ? "Planner Admitted (Lost source_only)"
        : "Planner Admitted";
    case "refused":
      return v.digest_valid
        ? "Planner Refused (Compiler Verified)"
        : "Planner Refused (Digest Mismatch)";
    default:
      return v.phase;
  }
};

export const group = (v) => {
  switch (v.phase) {
    case "init":
    case "entered":
      return "entry";
    case "stage0_plan":
    case "stage0_locked":
      return "stage0";
    case "grounded":
    case "llm_ready":
      return "ground";
    case "verified":
      return "verify";
    case "tampered":
      return "handoff";
    case "admitted":
      return "ok";
    case "clarified":
    case "ground_failed":
      return "stop";
    case "refused":
      return "refuse";
    default:
      return undefined;
  }
};

export const step = (action, from, to) => {
  switch (action) {
    case "EnterGuiStage0":
      return to.stage0_state === "AWAIT_CONFIRMATION"
        ? "Stage-0 plan [awaiting]"
        : "Stage-0 plan [ready]";
    case "EnterHttpDirect":
      return "HTTP direct /runs";
    case "EnterPythonApi":
      return "Python compile_intent";
    case "EnterCliGround":
      return "CLI ground";
    case "Stage0ConfirmBlocked":
      return "Stage-0 gate blocks (409)";
    case "Stage0LockAndMaterialize":
      return "confirm and lock overlay";
    case "Stage0LaunchCompile":
      return "Stage-0 launch compile";
    case "GroundFailClosedClarification":
      return "ground exits 2 (clarification)";
    case "GroundRejectParent":
      return "ground rejects conflicting parent revision";
    case "GroundSuccess":
      return to.params_preserved
        ? "ground exits 0 (preserved)"
        : "ground exits 0 (dropped)";
    case "AuthorDecision":
      return "LLM authors decision";
    case "VerifyAndEmitStatus":
      if (!to.planner_compatible) {
        return "status failed at Planner intake";
      }
      if (to.delivery_mode === "source_only" && to.has_build_obligation) {
        return "verify ok [Run 1 gaps]";
      }
      return "verify ok [accepted, resolved]";
    case "TamperHandoffDigest":
      return "tamper contract/digest";
    case "PlannerAdmit":
      return to.delivery_mode === "source_only"
        ? "admit [drops source_only]"
        : "Planner admits";
    case "PlannerRefuse":
      return to.digest_valid
        ? "Planner refuses [short parent]"
        : "Planner refuses [digest]";
    case "Done":
      return "done";
    default:
      return action;
  }
};
