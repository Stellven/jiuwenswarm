"""Binding and receiving-side verification for a separately authorized Nsight Systems pass."""
import json
from pathlib import Path
import sqlite3
import subprocess

from .assets import exact, require, sha
from .policy import pinned_image

EXTENSION = "spark.profile-nsys-v1"


def validate(task, request, docker):
    binding = task["extensions"].get(EXTENSION)
    cases = request["cases"]
    require(isinstance(binding, dict), "Sealed diagnostic capture requires an explicit profiling binding")
    exact(binding, "case engine_image client_image profile_image executable_sha256 nsys_version", EXTENSION)
    require(len(cases) == 1 and cases[0]["adapter"] == "nsys" and cases[0]["version"] == "1"
            and cases[0]["id"] == binding["case"] and cases[0]["required"] is True
            and {"response.json", "trace.nsys-rep"} == set(cases[0]["artifacts"])
            and "separate-diagnostics/1" in request["required_features"],
            "Expected one required, separately budgeted engine diagnostic")
    require(all(pinned_image(binding[k]) and binding[k] == docker.get(k)
                for k in ("engine_image", "client_image", "profile_image"))
            and binding["engine_image"] == request["arms"][0]["engine_image"] == binding["profile_image"]
            and sha(binding["executable_sha256"]) and binding["executable_sha256"] == docker.get("profile_engine_sha256")
            and binding["nsys_version"] and binding["nsys_version"] == docker.get("nsight_version"),
            "Sealed capture requires the admitted engine image with the pinned profiler and executable")
    budget = request["budgets"]
    require(task.get("constraints", {}).get("max_gpu_launches") == 1
            and all(type(budget[k]) is int and budget[k] > 0 for k in ("diagnostic_s", "total_s", "evidence_bytes", "scratch_bytes")),
            "Missing explicit one-launch capture or execution/evidence budget")


def export_kernel_count(trace, directory, scratch_bytes, timeout):
    """Parse the received report offline in bounded temporary storage. No profiling takes place."""
    directory = Path(directory)
    linked = directory / "received.nsys-rep"
    linked.symlink_to(Path(trace).resolve(strict=True))
    db = directory / "capture.sqlite"
    result = subprocess.run(
        ["prlimit", f"--fsize={scratch_bytes}:{scratch_bytes}", "--", "nsys", "export", "--type", "sqlite",
         "--output", str(db), str(linked)], cwd=directory, timeout=timeout, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    require(result.returncode == 0 and db.is_file(), "Manager could not export the stored Nsight Systems trace")
    import contextlib
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        count, = connection.execute("SELECT COUNT(*) FROM CUPTI_ACTIVITY_KIND_KERNEL").fetchone()
    require(count > 0, "Manager found no CUDA kernels in the stored trace")
    return count


def verify_capture(binding, request, manifest, objects, directory):
    prefix = request["arms"][0]["id"] + "/" + binding["case"] + "/"
    inventory = {ref["name"]: ref for ref in manifest["artifacts"]}
    side = inventory.get(prefix + "capture.json")
    trace = inventory.get(prefix + "trace.nsys-rep")
    require(side and side["size"] < 65536 and trace, "Missing sealed capture evidence")
    capture = json.loads((objects / side["sha256"]).read_bytes())
    require(capture.get("engine_image") == binding["engine_image"]
            and capture.get("engine_executable_sha256") == binding["executable_sha256"]
            and capture.get("profiler_version") == binding["nsys_version"]
            and sha(capture.get("profiled_object")), "Stored diagnostic target differs from its sealed binding")
    count = export_kernel_count(objects / trace["sha256"], directory, request["budgets"]["scratch_bytes"],
                                request["budgets"]["transfer_s"])
    require(capture.get("cuda_kernels") == count, "Stored trace kernel count differs from the Agent capture")
    return dict(trace_sha256=trace["sha256"], cuda_kernels=count, engine_executable_sha256=binding["executable_sha256"])
