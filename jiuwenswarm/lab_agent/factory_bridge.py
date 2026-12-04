"""Factory-side compatibility functions for an explicitly prepared Spark single-arm package.

The authenticated factory owns its native schema, immutable contract bytes, workload
selection and acceptance. These pure functions neither authorize work nor post mail.
"""

from __future__ import annotations

import hashlib
from importlib.util import find_spec
import json
import math
from statistics import fmean

from .adapters import BENCHY_METRICS, HTTP_METRICS, native_token_errors
from .assets import exact, require, sha, valid_id
from .control_plan import CONTROL, REPORT_FILE, REPORT_SECTIONS, validate_probe_control
from .docker_backend import engine_command
from .evidence import MAX_METADATA, manifest_digest, validate_manifest
from .journal import canonical
from .policy import asset_digests, pinned_image
from . import gsm8k, probe_contract

EXTENSION = "spark.agent-v1"
# The native report retains the numerator definition for each of these factory ratios.
FACTORY_STATISTICS = {"fraction_correct": "ratio", "fraction_identical_to_first": "ratio"}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _has_readable_reports():
    """The pinned, pre-M2 Factory has neither receiving-side validation nor a Markdown renderer."""
    if find_spec("jiuwenswarm.factory.lab_report_markdown") is not None:
        return True
    from jiuwenswarm.factory import lab_manager

    require(not hasattr(lab_manager, "return_problems"), "Current Factory installation is missing its report renderer")
    return False


def dispatch_ids(package, idempotency_key):
    """Reproduce the identifiers assigned by LabManager.compose and LabManager.send."""
    package_id = "labpkg-" + _digest(canonical({k: v for k, v in package.items() if k != "package_id"}))[:32]
    identity = f"{package['origin']['task_id']}\0{package_id}\0{idempotency_key}".encode()
    request_id = "labreq-" + _digest(identity)[:24]
    return package_id, request_id


def _native_plan(package, message, contract_bytes, idempotency_key):
    """Bind reference factory lab-package/1 + request message to spark.lab-request/1.

    Manager invokes its existing schema and semantic checks before calling this
    adapter. Unsupported factory task features are rejected, never silently waived.
    """
    if (
        package["schema"] != "factory.lab-package/1"
        or message["schema"] != "factory.lab-message/1"
        or message["sender"] != "factory"
        or message["type"] != "request"
        or message["seq"] != 1
        or message["id"] != "factory-000001"
    ):
        raise ValueError("expected an initial factory request")
    task, ref = package["lab_task"], package["contract"]
    if (
        task["schema"] != "factory.lab-task/1"
        or ref["format"] != 2
        or ref["document"]["schema"] != "factory.contract/2"
    ):
        raise ValueError("unsupported factory task or measurement contract")
    contract_sha = _digest(contract_bytes)
    doc = json.loads(contract_bytes)
    if (
        ref["sha256"] != contract_sha
        or ref["document"] != doc
        or ref["id"] != doc["contract_id"]
        or task["contract"] != {"id": ref["id"], "sha256": contract_sha}
    ):
        raise ValueError("pinned factory contract mismatch")
    package_id, request_id = dispatch_ids(package, idempotency_key)
    body = message["body"]
    if (
        package_id != package["package_id"]
        or package_id != body["package_id"]
        or body["lab_task_id"] != task["lab_task_id"]
        or body["purpose"] != task["purpose"]
        or message["request_id"] != request_id
        or not idempotency_key
    ):
        raise ValueError("factory package or request identity mismatch")
    ext = task.get("extensions", {}).get(EXTENSION)
    required = {
        "attempt_id",
        "target",
        "policy_id",
        "policy_sha256",
        "arms",
        "cases",
        "budgets",
        "required_features",
        "authorization",
    }
    if not isinstance(ext, dict) or set(ext) != required:
        raise ValueError("missing or incompatible explicit Spark plan in task extensions")
    controlled = CONTROL in task["extensions"]
    if controlled:
        validate_probe_control(package, message, ext)
    constraints = task.get("constraints", {})
    if (
        ext["target"] != body["lab_profile"]
        or ext["target"] != doc["target"]["profile"]
        or ext["target"] != constraints.get("lab_profile", ext["target"])
    ):
        raise ValueError("factory target mismatch")
    released = "release" in package
    supported = (
        {"wall_clock_s", "lab_profile", "max_gpu_launches"} if released else {"wall_clock_s", "lab_profile"}
    )
    if (
        set(constraints) - supported
        or (
            released
            and constraints.get("max_gpu_launches", 1) < 1
            and any(case["adapter"] != probe_contract.ADAPTER for case in ext["cases"])
        )
        or ext["budgets"]["total_s"] > constraints.get("wall_clock_s", float("inf"))
        or (not controlled and (message.get("files")
            or any(s.get("transfer", "none") != "none" for s in package["subjects"].values())))
    ):
        raise ValueError("unsupported factory constraint or attached payload")
    if len(ext["arms"]) != 1 or len(task["arms"]) != 1:
        raise ValueError("factory bridge supports an explicit single-arm task")
    arm = ext["arms"][0]
    subject_link = task["arms"].get(arm["id"], {})
    if set(subject_link) != {"subject"}:
        raise ValueError("cannot translate factory arm args, environment or unknown arm")
    subject = package["subjects"][subject_link["subject"]]
    identity = subject["identity"]
    # Muk uses identity.id for a build receipt's Docker config ID. The sealed-image
    # check below binds it to the actual platform image resolved on this Spark.
    config_id_only = released and "engine_image" not in identity and "id" in identity
    if not controlled and (
        subject["kind"] != "container_image"
        or identity != task["subjects"][subject_link["subject"]]["identity"]
        or (identity.get("engine_image") != arm["engine_image"] and not config_id_only)
    ):
        raise ValueError("factory engine image differs from Spark plan")
    wanted = task.get("deliverables", {})
    if controlled:
        require(
            set(wanted.get("sections", [])) == REPORT_SECTIONS and wanted.get("raw_samples") is True
            and [row["name"] for row in wanted.get("files", [])] == [REPORT_FILE],
            "Unsupported v0.4 evidence deliverables",
        )
    else:
        unknown_sections = set(wanted.get("sections", [])) - REPORT_SECTIONS
        require(not unknown_sections, f"lab_task/deliverables/sections: unsupported {sorted(unknown_sections)}")
        for row in wanted.get("files", []):
            require(row["name"] in ("spark-report.json", "spark-manifest.json", "report.md"),
                    f"lab_task/deliverables/files: unsupported file {row['name']!r}")
            allowed = ("text/markdown", "text/plain") if row["name"] == "report.md" else ("application/json",)
            media = row.get("media_type", allowed[0])
            require(isinstance(media, str) and media.lower() in allowed,
                    f"lab_task/deliverables/files/{row['name']}/media_type: expected {' or '.join(allowed)}")
            if row["name"] == "report.md":
                require(_has_readable_reports(), "The approved Markdown deliverable requires the M2 reporting modules")
    cases = ext["cases"]
    if len(task["tests"]) != len(cases):
        raise ValueError("incomplete test plan")
    for test, case in zip(task["tests"], cases, strict=True):
        if (
            test["id"] != case["id"]
            or test["arms"] != [case["arm"]]
            or arm["id"] != case["arm"]
            or test.get("measure", []) != case["metrics"]
            or case["required"] is not True
            or ([test["check"]] if "check" in test else []) != case["checks"]
            or test.get("repeats", 1) != 1
            or (test.get("requests") and not (released and test["requests"] == [case["id"]]))
            or test.get("compare")
        ):
            raise ValueError("factory task coverage differs from Spark plan")
    return native_request_from_package(package, request_id, idempotency_key)


def native_request_from_package(package, request_id, idempotency_key):
    """Reconstruct the exact request from a verified package and its dispatch identity."""
    return dict(
        package["lab_task"]["extensions"][EXTENSION],
        schema="spark.lab-request/1",
        request_id=request_id,
        idempotency_key=idempotency_key,
        contract_sha256=package["contract"]["sha256"],
        package_sha256=_digest(canonical(package)),
    )


def _sealed_file(row):
    return row["name"], row["size"], row["sha256"]


def _check_release_assets(document, request, policy):
    arm = request["arms"][0]
    model = policy.cache.manifest(arm["model"])
    pack = document["pack"]
    require("manifest" not in pack, "Auxiliary pack-manifest transfer is unsupported")
    require(
        model["kind"] == "model"
        and pack["members"]
        and pack["first"] == policy.config["docker"]["model_file"]
        and pack["first"] == pack["members"][0]["name"]
        and list(map(_sealed_file, pack["members"])) == list(map(_sealed_file, model["files"]))
        and all(row.get("role", "shard") == "shard" for row in pack["members"])
        and pack["bytes"] == sum(row["size"] for row in model["files"]),
        "Sealed model pack differs from the verified Spark asset",
    )
    files = []
    for key in asset_digests(request):
        if key != arm["model"]:
            files.extend(policy.cache.manifest(key)["files"])
    declared = document["workload"]["assets"]
    require(
        sorted(map(_sealed_file, files)) == sorted(map(_sealed_file, declared))
        and len({row["name"] for row in declared}) == len(declared)
        and all(row.get("role", "workload") == "workload" for row in declared),
        "Sealed workload differs from the verified Spark tokenizer, template or case inputs",
    )


def _check_contract(contract, request, document, *, probe=False):
    arm, cases = request["arms"][0], request["cases"]
    workload = contract["workload"]
    protocol = contract["measurement"]["protocol"]
    correctness = contract["correctness"]
    require(
        contract["subject"]["engine"]["revision"] == arm["engine_image" if probe else "engine_revision"]
        and [row["id"] for row in contract["arms"]] == [arm["id"]]
        and not contract["target"].get("requires")
        and contract["execution"].get("lab_profile", request["target"]) == request["target"]
        and not contract.get("inputs")
        and all(case["adapter"] == workload["tool"] for case in cases)
        and not workload["argv"]
        and not workload.get("env")
        and workload["requests"] == [{"id": c["id"], "params": c["config"]} for c in cases],
        "Factory engine, target or workload does not match the explicit single-arm Spark plan",
    )
    if "model" in contract["subject"]:
        require(not probe, "An infrastructure probe cannot specify a model")
        expected = [
            dict(name=row["name"], size=row["size"], sha256=row["sha256"])
            for row in document["pack"]["members"]
        ]
        require(
            contract["subject"]["model"]["files"] == expected, "Contract model differs from the sealed pack"
        )
    units = {
        **HTTP_METRICS,
        **{metric: unit for metric, (_, unit) in BENCHY_METRICS.items()},
        "accuracy": "fraction",
        "determinism_score": "fraction",
    }
    if probe:
        units = {"output_bytes": "bytes"}
    metrics = contract["measurement"]["metrics"]
    require(
        protocol == {"order": "sequential", "repeats": 1}
        and not contract["measurement"].get("derived")
        and set(metrics) == {m for case in cases for m in case["metrics"]}
        and all(metric in units and spec["unit"] == units[metric] for metric, spec in metrics.items())
        and correctness["equivalence"] == "not_required"
        and not correctness.get("reference")
        and {c["id"] for c in correctness["checks"]} == {check for case in cases for check in case["checks"]},
        "Unsupported measurement protocol, metrics, or cross-arm correctness requirements",
    )
    limits, budget = contract.get("limits", {}), request["budgets"]
    require(
        set(limits) <= {"gpu_launches", "start_available_bytes", "watchdog_available_bytes", "wall_clock_s"}
        and limits.get("gpu_launches", 1) >= (0 if probe else 1)
        and max(limits.get("start_available_bytes", 0), limits.get("watchdog_available_bytes", 0))
        <= budget["mem_available_floor_bytes"]
        and budget["total_s"] <= limits.get("wall_clock_s", budget["total_s"]),
        "Contract-wide limits are unsupported or exceed the Spark worker's guarantees",
    )


def _check_release(package, message, request, policy):
    envelope = package["release"]
    document = envelope["document"]
    arm = request["arms"][0]
    docker = policy.config["docker"]
    probe = docker.get("mode") == probe_contract.MODE
    task = package["lab_task"]
    controlled = CONTROL in task["extensions"]
    sections = {"schema", "engine", "workload", "launch", "contract"}
    if "run_record" in document:
        # Current M2 seals provenance as a regular release blob. The worker's
        # existing admit(verify=True) checks its bytes before native submission.
        record = document["run_record"]
        exact(record, "name role media_type sha256 size", "factory run record")
        require(
            record["name"] == "run-record.json"
            and record["role"] == "run-record"
            and record["media_type"] == "application/vnd.factory.run-record+json"
            and sha(record["sha256"])
            and type(record["size"]) is int and record["size"] > 0,
            "Invalid factory run record descriptor",
        )
        sections.add("run_record")
    from . import profile_binding
    extensions = {EXTENSION}
    diagnostic = any(case["adapter"] == "nsys" for case in request["cases"])
    if diagnostic:
        require(not probe and not controlled, "Infrastructure probes cannot authorize an engine capture")
        profile_binding.validate(task, request, docker)
        extensions.add(profile_binding.EXTENSION)
    if controlled:
        require(probe, "v0.4 fast screening requires the CPU infrastructure profile")
        sections.add("source")
        extensions.add(CONTROL)
    if not probe:
        sections.add("pack")
    require(
        set(document) == sections
        and document["schema"] == "factory.release/1"
        and envelope.get("fetch") == {"blobs": "lab-manager"}
        and envelope["digest"] == _digest(canonical(document)) == message["body"].get("release_digest")
        and document["contract"] == task["contract"]
        and set(package["subjects"]) == set(task["subjects"]) == {task["arms"][arm["id"]]["subject"]}
        and not task.get("steps")
        and set(task["extensions"]) == extensions,
        "Expected a sealed single-engine release with explicit Spark tests and no additional build or capture",
    )
    engine = document["engine"]
    image = arm["engine_image"]
    local_id = probe and probe_contract.local_image_id(image)
    require(
        (pinned_image(image) or local_id) and image == docker["engine_image"],
        "Spark operator image pin mismatch",
    )
    config_digest = engine.get("config", {}).get("digest")
    index_digest = engine.get("index_digest")
    if "index_digest" in engine:
        require(
            not local_id
            and probe_contract.local_image_id(index_digest)
            and index_digest not in (config_digest, engine.get("manifest", {}).get("digest")),
            "An OCI index must have a distinct digest and a separately pinned platform manifest",
        )
    if local_id:
        require(
            config_digest == image and "manifest" not in engine and "repository" not in engine,
            "Infrastructure image config digest differs from the local image ID",
        )
    else:
        repo, manifest = image.split("@")
        require(
            engine.get("manifest", {}).get("digest") == manifest and engine.get("repository", repo) == repo,
            "Sealed engine manifest/repository differs from the Spark image pin",
        )
    subject = task["subjects"][task["arms"][arm["id"]]["subject"]]["identity"]
    requires = engine.get("requires", {})
    if probe:
        from .docker_probe import PROBE_ENTRYPOINT

        entrypoint = [PROBE_ENTRYPOINT]
    else:
        entrypoint = ["llama-server"]
    platform = engine["platform"]
    require(engine.get("layers", []) == [], "Shipped OCI layers require a separate image-loading plan")
    require("executable" not in engine, "This launch cannot attest a separately pinned executable file")
    require(
        set(engine) <= {
            "manifest", "config", "repository", "index_digest", "layers", "platform", "requires", "entrypoint"
        }
        and set(platform) <= {"os", "architecture", "variant"}
        and platform.get("os") == "linux"
        and platform.get("architecture") == (probe_contract.probe_architecture(docker) if probe else "arm64")
        and ("variant" not in platform or valid_id(platform["variant"]))
        and engine.get("entrypoint", None if probe else entrypoint) == entrypoint
        and set(requires) <= ({"profile"} if probe else {"profile", "cuda", "sm"})
        and requires.get("profile", request["target"]) == request["target"]
        and (not (set(requires) & {"cuda", "sm"}) or request["target"] == "spark-gb10")
        and (controlled or subject.keys() <= {"engine_image", "id"})
        and ("id" not in subject or config_digest is not None and subject["id"] == config_digest),
        "Sealed engine identity, platform or entrypoint is incompatible with the Spark worker",
    )
    launch = document["launch"]
    require(
        set(launch["arms"]) == {arm["id"]} and launch["digest"] == _digest(canonical(launch["arms"])),
        "Sealed launch is for another arm or has a different digest",
    )
    spec = launch["arms"][arm["id"]]
    if probe:
        require(
            set(arm) == {"id", "engine_image", "input"}
            and request["cases"] == [probe_contract.probe_case(arm["id"])]
            and spec == probe_contract.probe_launch(docker),
            "Infrastructure probe differs from the registered launch, input or test plan",
        )
        native_input = policy.cache.manifest(arm["input"])
        declared = document["workload"]["assets"]
        require(
            native_input["kind"] == "dataset"
            and native_input["files"] == [probe_contract.INPUT_FILE]
            and len(declared) == 1
            and declared[0].get("role", "workload") == "workload"
            and _sealed_file(declared[0]) == _sealed_file(probe_contract.INPUT_FILE),
            "Sealed workload differs from the registered infrastructure input",
        )
        _check_contract(package["contract"]["document"], request, document, probe=True)
        return
    argv = [
        arg.replace("{pack}/", "/model/", 1) if arg.startswith("{pack}/") else arg for arg in spec["argv"]
    ]
    enforced = {"cpus": docker["cpus"], "memory_bytes": docker["memory_bytes"], "gpus": 1, "swap_bytes": 0}
    require(
        set(spec) <= {"argv", "env", "mounts", "limits"}
        and argv == engine_command(docker["model_file"])[1:]
        and not spec.get("env")
        and spec.get("mounts") == [{"role": "pack", "target": "/model", "readonly": True}]
        and all(k in enforced and v == enforced[k] for k, v in spec.get("limits", {}).items()),
        "Sealed launch arguments, mounts, environment or resource limits differ from the Spark worker",
    )
    _check_release_assets(document, request, policy)
    _check_contract(package["contract"]["document"], request, document)


def prepare_agent_request(package, message, contract_bytes, *, idempotency_key, policy):
    """Compute the exact native grant subject before fetching any release blobs.

    Local verified Spark manifests and the operator's Docker configuration establish
    whether this worker can honor a sealed release. This is a preflight, not admission.
    """
    request = _native_plan(package, message, contract_bytes, idempotency_key)
    require(
        package["lab_task"].get("questions", {}).get("allowed", True),
        "Factory request must allow a mailbox question to confirm evidence custody",
    )
    if "release" in package:
        require(policy is not None, "Sealed factory requests require the local Spark policy")
        _check_release(package, message, request, policy)
    else:
        require("release_digest" not in message["body"], "Request names a missing release")
    return request


def to_agent_request(package, message, contract_bytes, *, idempotency_key, admission=None, policy=None):
    """Translate an unsealed package or bind a sealed package to a local Muk admission.

    The sealed path expects the receipt returned by the trusted mailbox agent's
    admit(verify=True), never a receipt supplied by the incoming factory request.
    Native exact-request authorization is still required by the Spark service.
    """
    if "release" not in package:
        require(
            admission is None and "release_digest" not in message["body"], "Request names a missing release"
        )
        return _native_plan(package, message, contract_bytes, idempotency_key)
    request = prepare_agent_request(
        package, message, contract_bytes, idempotency_key=idempotency_key, policy=policy
    )
    release = package["release"]
    doc = release["document"]
    require(isinstance(admission, dict), "Sealed factory request requires a locally verified admission")
    expected = {
        "schema": "factory.admission/1",
        "decision": "admitted",
        "problems": [],
        "profile": request["target"],
        "request_id": request["request_id"],
        "package_id": package["package_id"],
        "contract_sha256": request["contract_sha256"],
        "release_digest": release["digest"],
        "launch_digest": doc["launch"]["digest"],
    }
    require(
        all(admission.get(key) == value for key, value in expected.items()),
        "Factory release admission mismatch",
    )
    if CONTROL in package["lab_task"]["extensions"]:
        source = doc["source"]
        require(admission.get("source") == {
            "head_tree": source["head_tree"], "base_commit": source["base_commit"],
            "patch_sha256": source["patch"]["sha256"],
        }, "Factory source admission differs from the sealed v0.4 candidate")
    image = admission["image"]
    config = doc["engine"].get("config", {}).get("digest")
    require(
        image.get("delivery") == "reference"
        and image.get("resolved") is True
        and image.get("platform") == doc["engine"]["platform"]
        and image.get("manifest_digest") == doc["engine"].get("manifest", {}).get("digest")
        and image.get("config_digest") == config
        and (not config or image.get("local_id") == config)
        and (
            admission.get("pack", {}).get("sha256") == _digest(canonical(doc["pack"]["members"]))
            if "pack" in doc
            else "pack" not in admission
        )
        and admission.get("workload")
        == [{"name": row["name"], "sha256": row["sha256"]} for row in doc["workload"]["assets"]],
        "Admitted image, pack or workload differs from the release",
    )
    return request


def native_token_problems(report, package, read_file):
    """Verify native per-token claims on receipt, even when raw metric samples weren't requested."""
    task = package["lab_task"]
    problems = []
    claimed = [row for row in report["checks"] if row["check"] == "tokens_present" and row["verdict"] != "not_run"]
    if not claimed:
        return problems  # Ordinary contract validation checks explicit incomplete/failed coverage.
    try:
        cases = {case["id"]: case for case in task["extensions"][EXTENSION]["cases"]}
        specs = {item["id"]: item for item in package["contract"]["document"]["workload"]["requests"]}
        attempt_id = task["extensions"][EXTENSION]["attempt_id"]
        manifest = json.loads(read_file("spark-manifest.json", MAX_METADATA))
        inventory = validate_manifest(manifest, attempt_id)
        data = read_file("spark-report.json", MAX_METADATA)
        native = json.loads(data)
        require(_digest(data) == inventory["report.json"]["sha256"] and len(data) == inventory["report.json"]["size"]
                and native.get("schema") == "spark-agent.report/1" and native.get("report_validity") == "valid"
                and native.get("request_id") == report["request_id"] and native.get("attempt_id") == attempt_id
                and native.get("package_sha256") == _digest(canonical(package))
                and native.get("contract_sha256") == package["contract"]["sha256"],
                "tokens_present: native report differs from the sealed request or manifest")
        positions = {row["name"]: (i, row) for i, row in enumerate(manifest["artifacts"])}
        for claim in claimed:
            case = cases[claim["test_id"]]
            arm, config = case["arm"], case["config"]
            spec = specs[case["id"]]
            require(case["adapter"] == "smoke" and "tokens_present" in case["checks"]
                    and arm == claim.get("arm") and spec["params"] == config,
                    "tokens_present: case, request or arm differs from the sealed smoke")
            index, ref = positions[f"{arm}/{case['id']}/response.json"]
            data = read_file(f"artifact-{index:04d}", 1 << 20)
            require(len(data) == ref["size"] and _digest(data) == ref["sha256"],
                    "tokens_present: response differs from its native manifest entry")
            errors = native_token_errors(json.loads(data), config,
                                         exact_count=spec.get("expect", {}).get("generated_tokens"))
            if errors:
                problems.extend(f"checks/{case['id']}/tokens_present: {error}" for error in errors)
            elif claim["verdict"] != "pass":
                problems.append(f"checks/{case['id']}/tokens_present: native evidence supports pass")
    except ValueError as exc:
        problems.append(f"checks/tokens_present: {exc}")
    except (KeyError, AttributeError, OSError, TypeError, IndexError, RecursionError) as exc:
        problems.append(f"checks/tokens_present: native response evidence unavailable ({type(exc).__name__})")
    return problems


def _model_samples(case, inventory, open_artifact):
    """Recover ordered observations from the sealed files the native scorers used."""
    adapter = case["adapter"]
    filename = {
        "smoke": "response.json", "nsys": "response.json", "llama-benchy": "benchy.json",
        "infer-check": "determinism.json", "gsm8k": "gsm8k.jsonl", probe_contract.ADAPTER: "output.txt",
    }.get(adapter)
    location = f"{case['arm']}/{case['id']}/{filename}"
    where = f"results/{case['id']}/samples"
    ref = inventory.get(location)
    require(filename and ref, f"{where}: missing sealed sample source for {adapter}")
    if adapter == probe_contract.ADAPTER:
        return location, {"output_bytes": [ref["size"]]}
    limit = gsm8k.MAX_ROWS * 65536 if adapter == "gsm8k" else 1 << 20
    require(ref["size"] <= limit and open_artifact is not None, f"{where}: raw file oversized or unavailable")
    with open_artifact(ref) as stream:
        data = stream.read(ref["size"] + 1)
    require(len(data) == ref["size"] and _digest(data) == ref["sha256"], f"{where}: raw file size or digest mismatch")
    try:
        if adapter == "gsm8k":
            lines = data.split(b"\n", gsm8k.MAX_ROWS + 1)
            if lines[-1] == b"":
                lines.pop()
            require(len(lines) == len(case["config"]["samples"]), "wrong number of GSM8K records")
            records = [json.loads(line) for line in lines]
            gsm8k.score(records, case["config"])  # Validate row identities, ordering and stored per-example scores.
            return location, {"accuracy": [int(row["score"]["correct"]) for row in records]}
        content = json.loads(data)
        if adapter == "llama-benchy":
            run, = content["benchmarks"]
            return location, {
                metric: run[BENCHY_METRICS[metric][0]]["values"] for metric in case["metrics"]
            }
        if adapter == "infer-check":
            texts = [sample["text"] for sample in content["samples"]]
            require(texts and all(isinstance(text, str) and text for text in texts), "missing repeated response")
            return location, {"determinism_score": [int(text == texts[0]) for text in texts]}
        response = content["response"]
        return location, {
            "input_tokens": [response["tokens_evaluated"]], "output_tokens": [response["tokens_predicted"]],
            "latency_s": [content["latency_s"]],
        }
    except (TypeError, ValueError, KeyError, IndexError, OverflowError, RecursionError) as exc:
        raise ValueError(f"{where}: malformed {filename} for {adapter}") from exc


def _model_sections(wanted, request, native, body):
    sections = {}
    if "setup" in wanted:
        engines = ", ".join(f"{arm['id']} image {arm['engine_image']}, model asset {arm.get('model', 'not requested')}"
                            for arm in request["arms"])
        runtime = native.get("runtime", {})
        require(isinstance(runtime, dict), "sections/setup: invalid native runtime record")
        backend = runtime.get("backend") or "unavailable"
        sections["setup"] = (
            f"Target {request['target']}. Attempt {request['attempt_id']}. Requested arms: {engines}. "
            f"Reported backend: {backend}. See spark-report.json for verified inputs, runtime and budgets."
        )
    if "results" in wanted:
        sections["results"] = (
            f"Execution {native['execution_outcome']}. Returned {len(body['results'])} metric rows and "
            f"{len(body['checks'])} check verdicts. spark-manifest.json names each native file. "
            "Its artifact index identifies the corresponding numbered attachment."
        )
    if "deviations" in wanted:
        deviations = [native["reason"]] if native.get("reason") else []
        deviations.extend(f"{row['test_id']}: {row['reason']}" for row in body["not_run"])
        deviations.extend(f"{row['test_id']}: {row['check']} failed." for row in body["checks"] if row["verdict"] == "fail")
        if native["execution_outcome"] != "completed":
            deviations.append(f"Execution outcome: {native['execution_outcome']}.")
        if native.get("cleanup_status") != "clean" or native.get("machine_readiness") != "ready":
            deviations.append(f"Cleanup: {native.get('cleanup_status', 'unavailable')}. "
                              f"Machine readiness: {native.get('machine_readiness', 'unavailable')}.")
        sections["deviations"] = " ".join(deviations) or "No deviation recorded in the native report."
    return sections


def _match_samples(row, case, source, series):
    """Match native coverage, units of aggregation and value to the same submitted case."""
    samples = series.get(row["metric"])
    config = case["config"]
    expected_count = len(config["samples"]) if case["adapter"] == "gsm8k" else config.get("runs", 1)
    aggregate = {
        "gsm8k": "fraction_correct", "infer-check": "fraction_identical_to_first", "llama-benchy": "mean",
    }.get(case["adapter"], "single")
    where = f"results/{case['id']}/{row['metric']}/samples"
    require(
        row.get("raw_artifact") == source and row["arm"] == case["arm"] and row["aggregation"] == aggregate
        and type(row.get("sample_count")) is int and isinstance(samples, list) and bool(samples)
        and len(samples) == row["sample_count"] == expected_count,
        f"{where}: source, aggregation or sample count differs from native observation or request",
    )
    try:
        valid = all(type(value) in (int, float) and math.isfinite(value) for value in samples)
        if aggregate == "single":
            valid = valid and samples[0] == row["value"]
        else:
            valid = valid and math.isclose(fmean(samples), row["value"], rel_tol=1e-12)
    except (TypeError, OverflowError):
        valid = False
    require(valid, f"{where}: saved samples differ from the native observation")
    return samples


def native_markdown_media(package, request):
    """Use a readable document for sealed model runs and explicitly requested deliverables."""
    task = package["lab_task"]
    if CONTROL in task.get("extensions", {}):
        return None
    for ref in task.get("deliverables", {}).get("files", []):
        if ref["name"] == "report.md":
            return ref.get("media_type", "text/markdown")
    if package.get("release") and request["cases"][0]["adapter"] != probe_contract.ADAPTER and _has_readable_reports():
        return "text/markdown"
    return None


def native_markdown(body, package, native, manifest, open_artifact):
    """Render the sender's view from the completed Factory envelope and native evidence."""
    from jiuwenswarm.factory.lab_report_markdown import native_response_reader, render

    files = {"spark-manifest.json": canonical(manifest), "spark-report.json": canonical(native)}
    reader = native_response_reader(manifest, body["files"], lambda _, ref: open_artifact(ref), received=False)
    return render(body, package, files, native_response=reader).encode("utf-8")


def factory_report(package, native_request, report, manifest, *, control_evidence=None, open_artifact=None):
    """Project a verified native report onto factory.lab-report/1; retain exact native bytes as attachments.

    Attachment artifact-NNNN uses that zero-based position in the native manifest.
    Caller uploads all named bytes using its authenticated factory mailbox before posting.
    """
    attempt = native_request["attempt_id"]
    inventory = validate_manifest(manifest, attempt)
    if (
        native_request["package_sha256"] != _digest(canonical(package))
        or report.get("schema") != "spark-agent.report/1"
        or report.get("report_validity") != "valid"
        or report.get("request_sha256") != _digest(canonical(native_request))
        or report.get("attempt_id") != attempt
        or report.get("request_id") != native_request["request_id"]
    ):
        raise ValueError("unverified native report or inconsistent request")
    if _digest(canonical(report)) != inventory["report.json"]["sha256"]:
        raise ValueError("native report differs from manifest")
    files = []
    for index, item in enumerate(manifest["artifacts"]):
        label = "spark-report.json" if item["name"] == "report.json" else f"artifact-{index:04d}"
        files.append(dict(name=label, sha256=item["sha256"], size=item["size"]))
    files.append(
        dict(name="spark-manifest.json", sha256=manifest_digest(manifest), size=len(canonical(manifest)))
    )
    task = package["lab_task"]
    controlled = CONTROL in task.get("extensions", {})
    wanted = task.get("deliverables", {})
    model_details = not controlled and (wanted.get("sections") or wanted.get("raw_samples"))
    cases = {case["id"]: case for case in native_request["cases"]}
    tests = {test["id"]: test for test in task["tests"]} if model_details else {}
    sample_sets = {}
    results = []
    for row in report["observations"]:
        if row["status"] == "available":
            metric = package["contract"]["document"]["measurement"]["metrics"].get(row["metric"])
            if not metric or metric["unit"] != row["unit"]:
                raise ValueError("unknown factory metric or unit mismatch")
            results.append(
                dict(
                    test_id=row["case"],
                    arm=row["arm"],
                    metric=row["metric"],
                    unit=row["unit"],
                    value=row["value"],
                    statistic=FACTORY_STATISTICS.get(row["aggregation"], row["aggregation"]),
                )
            )
            if not controlled and wanted.get("raw_samples"):
                case = cases[row["case"]]
                if case["id"] not in sample_sets:
                    sample_sets[case["id"]] = _model_samples(case, inventory, open_artifact)
                results[-1]["samples"] = _match_samples(row, case, *sample_sets[case["id"]])
            if model_details:
                requests = tests[row["case"]].get("requests", [])
                if requests:
                    require(requests == [row["case"]], "Model observation differs from assigned request")
                    results[-1]["request"] = requests[0]
    checks = [
        dict(test_id=row["case"], check=row["check"], arm=row["arm"], verdict=row["status"])
        for row in report["checks"]
        if row["status"] in ("pass", "fail")
    ]
    not_run = {r["case"]: "See native missing inventory." for r in report["missing"]}
    for row in report["missing"]:
        if row.get("kind") == "check" and row["name"] == "tokens_present" and row.get("reason"):
            not_run[row["case"]] = row["reason"]
    if not controlled and wanted.get("sections"):
        for row in report["missing"]:
            if row.get("reason"):
                not_run[row["case"]] = f"{row['kind']} {row['name']}: {row['reason']}"
    # Native case IDs are unique across the admitted request. A failed case can
    # still have its requested raw file in the manifest, even if scoring failed.
    for case in native_request["cases"]:
        reason = report.get("case_errors", {}).get(case["arm"], {}).get(case["id"])
        if reason:
            not_run[case["id"]] = reason
    native_outcome = report["execution_outcome"]
    outcome = "partial" if not_run and native_outcome == "completed" else native_outcome
    summary = f"Spark attempt {attempt}: {native_outcome}."
    if (
        outcome == "completed"
        and native_request["cases"][0]["adapter"] == probe_contract.ADAPTER
        and (report["cleanup_status"] != "clean" or report["machine_readiness"] != "ready")
    ):
        outcome = "partial"
        summary += f" Cleanup is {report['cleanup_status']} and the worker is {report['machine_readiness']}."
    if outcome not in ("completed", "partial", "failed"):
        outcome = "failed"
    body = dict(
        schema="factory.lab-report/1",
        request_id=native_request["request_id"],
        package_id=package["package_id"],
        lab_task_id=package["lab_task"]["lab_task_id"],
        contract=package["lab_task"]["contract"],
        lab=dict(name=native_request["target"], kind="external", version="1"),
        outcome=outcome,
        results=results,
        checks=checks,
        not_run=[dict(test_id=c, reason=not_run[c]) for c in sorted(not_run)],
        summary=summary,
        files=files,
        limits=[
            "Execution outcome, machine readiness, timing and coverage details are in spark-report.json."
        ],
    )
    from .control_evidence import FILENAME, plan_of

    if plan_of(package) is not None:
        if native_outcome == "cancelled" and report["cleanup_status"] == "clean":
            body["outcome"] = "partial"
        require(isinstance(control_evidence, bytes), "Control report requires evidence derived from native records")
        files.append(dict(name=FILENAME, sha256=_digest(control_evidence), size=len(control_evidence)))
        for result in results:
            require(result["metric"] == "output_bytes" and result["statistic"] == "single",
                    "Control probe requires a single observed file size")
            result["samples"] = [result["value"]]
            requests = package["lab_task"]["tests"][0].get("requests", [])
            if requests:
                require(requests == [result["test_id"]], "Probe report cannot assign an unrelated request")
                result["request"] = requests[0]
        body["sections"] = {
            "setup": "Registered single-arm CPU Docker infrastructure probe.",
            "results": summary,
            "deviations": report.get("reason") or "No deviation recorded.",
        }
    elif wanted.get("sections"):
        body["sections"] = _model_sections(wanted["sections"], native_request, report, body)
    return body
