"""Prepare an isolated full-matrix qualification from an operator's measured subject catalog."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
from contextlib import closing

from jiuwenswarm.factory.matrix_prediction import handle
from jiuwenswarm.factory.release import digest_of


def document(file, expected=None):
    raw = Path(file).read_bytes()
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"Digest changed for {Path(file).name}")
    return json.loads(raw)


def store_document(home, task, artifact):
    root = Path(home).resolve(strict=True)
    with closing(sqlite3.connect((root / "factory.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        ref = db.execute("SELECT location,sha256 FROM artifacts WHERE task_id=? AND artifact_id=? AND complete=1",
                         (task, artifact)).fetchone()
    if not ref:
        raise ValueError("Referenced Factory artifact is unavailable")
    path = (root / ref[0]).resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError("Artifact outside its retained Factory store")
    return document(path, ref[1]), ref[1]


def history_row(record, candidate, binding, runtime, comparison):
    envelope, digest = store_document(record["factory_home"], record["task_id"], record["request_id"] + ":report.json")
    body = envelope["body"]
    if (digest != record["report_sha256"] or envelope["sender"] != "lab" or body["outcome"] != "completed"
            or body["request_id"] != record["request_id"] or body["package_id"] != record["package_id"]):
        raise ValueError("Archived outcome differs from the native Lab report")
    files = {row["name"]: row for row in envelope["files"]}
    response = document(record["response_path"], files["engine-experiment-response.json"]["sha256"])
    measured = json.loads(response["report_json"])
    if (hashlib.sha256(response["report_json"].encode()).hexdigest() != response["report_sha256"]
            or measured["model_sha256"] != binding["subject"]["model_sha256"]
            or measured["workloads_sha256"] != binding["workloads_sha256"]
            or measured["reference_sha256"] != binding["reference_sha256"]
            or response["build"]["executable_sha256"] != binding["subject"]["executable_sha256"]
            or response["request"]["recipe"] != runtime["recipe"] or response["request"]["job_id"] != record["job_id"]):
        raise ValueError("Historical selection differs from the scored subject or quality protocol")
    speeds = [row["value"] for row in body["results"] if row.get("test_id") == "aggregate"
              and row.get("metric") == "decode_tokens_per_second" and row.get("unit") == "tokens/s"]
    if len(speeds) != 1 or abs(speeds[0] - measured["tok_s"]) > 1e-6:
        raise ValueError("Measurement differs from native aggregate")
    return {"candidate": candidate, "receipt_digest": digest, "comparison_digest": comparison,
            "status": "measured", "speed": speeds[0], "parity": measured["parity"] and measured["stable"]}


def performance_enrollment(args, manifest, context):
    plan_file = getattr(args, "study_plan", None)
    if not plan_file:
        return {}
    plan = document(plan_file)
    limits = plan["performance_study"]
    keys = {"default_waves", "search_job_limit", "max_lab_jobs", "confirmation_jobs"}
    if (set(limits) != keys or any(type(limits[key]) is not int or limits[key] < 1 for key in keys)
            or plan["study_id"] != args.campaign or context["methods"] != ["stock"]
            or not isinstance(plan["objective"], str) or not plan["objective"].strip()
            or len(plan["objective"]) > 4096):
        raise ValueError("The initial study requires a named objective, a bounded allocation and native stock ranking")
    fixed = plan["reference_jobs"]
    if (type(fixed) is not int or fixed < 1 or fixed + limits["default_waves"] > limits["search_job_limit"]
            or args.waves != limits["search_job_limit"]
            or limits["search_job_limit"] + limits["confirmation_jobs"] > limits["max_lab_jobs"]):
        raise ValueError("Reference, default, search and confirmation jobs exceed the enrolled allocation")
    refs = [row for row in manifest["history"] if row["report_sha256"] == plan["reference_report_sha256"]
            and row["choices"] == manifest["stock"] and row.get("parity") and row.get("stable")]
    if len(refs) != 1:
        raise ValueError("The fixed reference requires one verified passing historical stock report")
    return {"study_id": plan["study_id"], "performance_study": limits, "objective": plan["objective"],
            "fixed_control": {"count": fixed, "choices": {"compute": "stock", "data": "stock", "runtime": "stock"},
                              "source_catalog": str(args.subjects.resolve(strict=True)),
                              "source_catalog_sha256": hashlib.sha256(args.subjects.read_bytes()).hexdigest(),
                              "source_report_sha256": refs[0]["report_sha256"], "source_job_id": refs[0]["job_id"]}}


def prepare(args):
    stock_only = getattr(args, "stock_only", False)
    compare_generated = getattr(args, "compare_generated", False)
    generated_candidate = getattr(args, "generated_candidate", None)
    if stock_only and generated_candidate or compare_generated and not generated_candidate:
        raise ValueError("Stock-only preparation excludes generated candidates. Comparison requires a candidate.")
    manifest = document(args.subjects)
    stock = manifest["stock"]
    def name(axis, value):
        return "stock" if value == stock[axis] else value

    runtime = [{"name": name("R", row["name"]), "recipe": row["recipe"]} for row in manifest["runtime_options"]]
    options = {"compute": {}, "data": {}, "runtime": {}}
    bindings = []
    workload = set()
    source_base = set()
    standards = set()
    for item in manifest["bindings"]:
        config = document(item["config"], item["config_sha256"])
        build = document(item["build_receipt"], item["build_receipt_sha256"])
        subject = item["subject"]
        if (config["model_sha256"] != subject["model_sha256"] or config["head_tree"] != subject["head_tree"]
                or config["reference_sha256"] != item["reference_sha256"] or build["build_key"] != subject["build_key"]
                or build["executable_sha256"] != subject["executable_sha256"]):
            raise ValueError("Changed worker, executable, reference or data pack")
        workload.add(config["workloads_sha256"])
        source_base.add(build["base_commit"])
        standards.add((config["gpu_uuid"], config["timing"], config["repeats"]))
        c, d = name("C", item["choices"]["C"]), name("D", item["choices"]["D"])
        compute = {"name": c, "matrix_identity": {k: subject[k] for k in ("head_tree", "executable_sha256", "build_key")}}
        share = {"pack_sha256": subject["model_sha256"], "model_id": args.model_id,
                 "format": item["choices"]["D"], "reference_sha256": config["reference_sha256"]}
        data = {"name": d, "matrix_identity": share, "launch_flags": {"-m": item["model"]},
                "prediction_inputs": {"pack": {"id": subject["model_sha256"], "size_gb": item["model_bytes"] / 1e9}}}
        for slot, label, value in (("compute", c, compute), ("data", d, data)):
            if options[slot].setdefault(label, value) != value:
                raise ValueError("An axis option resolves to multiple physical identities")
        bindings.append({"choices": {"compute": c, "data": d}, "config_sha256": item["config_sha256"], "config": item["config"],
                         "workloads_sha256": item["workloads_sha256"], "reference_sha256": item["reference_sha256"],
                         "subject": subject})
    if len(workload) != 1 or len(source_base) != 1 or len(standards) != 1:
        raise ValueError("Qualification requires comparable workload, hardware, source base and measurement protocol")
    for row in runtime:
        option = {"name": row["name"], "matrix_identity": {"recipe": row["recipe"]},
                  "launch_flags": {"-fa": "on" if row["recipe"]["flash_attention"] else "off"}}
        if row["name"] in options["runtime"]:
            raise ValueError("Repeated runtime choice")
        options["runtime"][row["name"]] = option
    physical_options = {
        "compute": [row["matrix_identity"]["executable_sha256"] for row in options["compute"].values()],
        "data": [row["matrix_identity"]["pack_sha256"] for row in options["data"].values()],
        "runtime": [digest_of(row["recipe"]) for row in runtime],
    }
    if any(len(ids) < 2 or len(ids) != len(set(ids)) for ids in physical_options.values()):
        raise ValueError("Qualification needs distinct executable bytes, weight packs and runtime recipes")
    pairs = [(row["choices"]["compute"], row["choices"]["data"]) for row in bindings]
    expected_pairs = {(compute, data) for compute in options["compute"] for data in options["data"]}
    if len(pairs) != len(set(pairs)) or set(pairs) != expected_pairs:
        raise ValueError("Every compute and data pair needs exactly one physical worker configuration")
    slots = [{"name": k, "dimension": dim, "options": list(options[k].values())}
             for k, dim in (("compute", "C"), ("data", "D"), ("runtime", "R"))]
    selection = {"slots": slots, "target_profile": args.target, "base_commit": source_base.pop(),
                 "model_id": args.model_id, "max_combos": 2, "ranking_mode": "post_cartesian",
                 "dimension_shape": {row["dimension"]: len(row["options"]) for row in slots}}
    context = {"database": str(args.output.parent / "matrix.sqlite"), "scope": args.campaign,
               "case_id": manifest["case_id"], "campaign_id": args.campaign, "boundary_number": 1,
               "approval_start_boundary": 1, "approval_end_boundary": args.waves, "max_new_dispatch": args.waves,
               "seed": args.seed, "workload_digest": digest_of({"suite": next(iter(workload)), "model": args.model_id,
                   "protocol": list(standards.pop()), "quality": "independent same-format greedy tokens, text, stop, stable"}),
               "methods": ["stock"] if stock_only else ["additive", "stock"],
               "incumbent_method": "stock" if stock_only else "additive", "history": []}
    def inspect():
        return handle({"action": "prepare", "selection": dict(selection, wave_id=args.campaign+"-wave-1"),
                       "prediction_context": context})
    menu = inspect()["cdr_report"]["prediction"]["boundary"]
    for row in manifest["history"]:
        choices = {k: name(axis, row["choices"][axis]) for k, axis in (("compute", "C"), ("data", "D"), ("runtime", "R"))}
        candidate = next(item["candidate"] for item in menu["menu"] if item["choices"] == choices)
        match = next(item for item in bindings if all(choices[k] == v for k,v in item["choices"].items()))
        setting = next(item for item in runtime if item["name"] == choices["runtime"])
        obs = history_row(row, candidate, match, setting, menu["comparison_digest"])
        if any(old["candidate"]["id"] == candidate["id"] for old in context["history"]):
            raise ValueError("Repeated training candidate in frozen starting evidence")
        context["history"].append(obs)
    if generated_candidate:
        context["generated_candidate"] = document(generated_candidate)
        if compare_generated:
            context["methods"] = ["additive", "rsi_generated", "stock"]
        else:
            context.update(methods=["rsi_generated", "stock"], incumbent_method="rsi_generated")
    prepared = inspect()
    context["expected_policy"] = prepared["policy"]
    return {"schema": "rsi.matrix-qualification/1", "factory_id": manifest["factory_id"], "case_id": manifest["case_id"],
            "max_jobs": args.waves, "factory_task_home": str(args.output.parent / "matrix-factory"),
            "factory_home": manifest["factory_home"], "worker_root": manifest["worker_root"], "runtime_slot": "runtime",
            "manager_url": args.manager_url, "manager_config": str(args.manager_config),
            "seed": {"request_id": args.seed_request, "report_sha256": args.seed_report},
            "workloads_sha256": next(iter(workload)), "bindings": bindings, "runtime_options": runtime,
            "selection": selection, "prediction_context": context, "approval_subject": prepared["subject_sha256"],
            "allowed_actions": args.actions, "capabilities": document(args.capabilities) if args.capabilities else {},
            "objective": (f"Qualify {args.waves} consecutive autonomous matrix decisions for {args.model_id} under the enrolled budget. "
                          "Investigate the measurement boundary and available Factory capabilities before choosing a "
                          "strategy. The qualification requires independent confirmation of timing semantics from Lab QA and "
                          "the released inventory from Factory QA. Retrieve the missing items using their actual QA tools. "
                          "Use the approved public technical search for relevant research, and cite actual returned sources. "
                          "Explain the prior report's effect on the next decision. Judge output quality independently."),
            **performance_enrollment(args, manifest, context)}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--generated-candidate", type=Path,
                     help="Sealed prediction CC candidate for a separately approved isolated trial")
    policy = cli.add_mutually_exclusive_group()
    policy.add_argument("--stock-only", action="store_true",
                        help="Retain native ranking with no statistical predictor")
    policy.add_argument("--compare-generated", action="store_true",
                        help="Require a generated candidate to outperform incumbent Additive on released folds")
    cli.add_argument("--subjects", type=Path, required=True)
    cli.add_argument("--study-plan", type=Path, help="Isolated stock-first performance objective and job allocation")
    cli.add_argument("--capabilities", type=Path, help="Operator-enrolled isolated capability owner routes")
    cli.add_argument("--actions", nargs="+", choices=["predict", "profile", "retrieve_evidence", "source",
                     "cc_create", "cc_repair", "scheduler_change", "planner_change", "prediction_cc"],
                     default=["predict", "profile", "retrieve_evidence"])
    cli.add_argument("--campaign", required=True)
    cli.add_argument("--model-id", required=True)
    cli.add_argument("--target", required=True)
    cli.add_argument("--waves", type=int, default=2)
    cli.add_argument("--seed", type=int, default=0)
    cli.add_argument("--seed-request", required=True)
    cli.add_argument("--seed-report", required=True)
    cli.add_argument("--manager-url", required=True)
    cli.add_argument("--manager-config", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    args.output = args.output.resolve()
    record = prepare(args)
    if args.output.exists():
        if digest_of(document(args.output)) != digest_of(record):
            raise ValueError("Existing qualification enrollment differs")
    else:
        with args.output.open("x", encoding="utf-8") as fh:
            json.dump(record, fh, sort_keys=True, indent=2)
    print(json.dumps({"approval_subject": record["approval_subject"], "policy": record["prediction_context"]["expected_policy"],
                      "starting_observations": len(record["prediction_context"]["history"]), "max_jobs": record["max_jobs"]}))
