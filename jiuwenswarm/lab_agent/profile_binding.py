"""Binding and receiving-side verification for a separately authorized Nsight Systems pass."""
import json
from pathlib import Path
import re
import shutil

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
    launches = task.get("constraints", {}).get("max_gpu_launches")
    require(type(launches) is int and launches == 1 and isinstance(budget, dict)
            and all(type(budget.get(k)) is int and budget[k] > 0
                    for k in ("diagnostic_s", "total_s", "evidence_bytes", "scratch_bytes", "transfer_s")),
            "Missing explicit one-launch capture or execution/evidence budget")


def export_kernel_count(trace, directory, scratch_bytes, timeout):
    """Keep the receiving directory untouched; both parsers run in a disposable sandbox."""
    from .docker_backend import CommandError, _command

    require(all(type(value) is int and value > 0 for value in (scratch_bytes, timeout)),
            "Manager trace verification needs positive scratch and transfer budgets")
    trace = Path(trace).resolve(strict=True)
    nsys = shutil.which("nsys")
    require(nsys is not None, "Manager requires an installed Nsight Systems exporter")
    exe = Path(nsys).resolve(strict=True)
    vendor = [Path("/opt/nvidia/nsight-systems"), Path("/opt/nvidia/nsight-systems-cli")]
    # The CUDA toolkit also ships a small shell launcher alongside its other binaries.
    cuda = re.fullmatch(r"/usr/local/(cuda(?:-[\d.]+)?)/bin/nsys", str(exe))
    require(cuda or exe.parent == Path("/usr/bin") or any(exe.is_relative_to(p) for p in vendor),
            "Manager requires a system-installed Nsight Systems exporter")
    paths = [Path("/usr/bin"), Path("/usr/lib"), Path("/usr/lib64"), Path("/lib"), Path("/lib64"),
             Path("/bin"), Path("/etc/ld.so.cache"), Path("/etc/os-release"), *vendor]
    if cuda:
        paths.extend([exe, *exe.parent.parent.glob("nsight-systems-*")])
    limits = ["/usr/bin/prlimit", f"--fsize={scratch_bytes}", f"--cpu={timeout}", "--core=0",
              "--as=4294967296", "--nofile=256", "--nproc=256", "--"]
    sandbox = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--unshare-net", "--disable-userns",
               "--new-session", "--die-with-parent", "--cap-drop", "ALL", "--clearenv",
               "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp", "--setenv", "TMPDIR", "/tmp"]
    for path in paths:
        if path.exists():
            sandbox.extend(["--ro-bind", str(path), str(path)])
    sandbox.extend(["--dev", "/dev", "--remount-ro", "/dev", "--proc", "/proc", "--remount-ro", "/proc",
                    "--ro-bind", str(trace), "/input/trace.nsys-rep", "--size", str(scratch_bytes), "--tmpfs", "/tmp",
                    "--chdir", "/tmp", "--remount-ro", "/", "--", "/usr/bin/python3", "-I", "-c", _EXPORT, str(exe)])
    try:
        output = _command([*limits, *sandbox], timeout=timeout, limit=4096)
    except (OSError, CommandError, ValueError):
        # The only protocol output is a count. Never expose parser-controlled diagnostics or
        # silently parse the trace in the Manager process if containment is unavailable.
        raise ValueError("Isolated Manager Nsight export unavailable or failed") from None
    require(re.fullmatch(rb"[1-9][0-9]{0,18}\n", output), "Manager found no verified CUDA kernels in the stored trace")
    return int(output)


_EXPORT = """\
import sqlite3, subprocess, sys
subprocess.run([sys.argv[1], "export", "--type", "sqlite", "--output", "/tmp/capture.sqlite",
                "/input/trace.nsys-rep"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
db = sqlite3.connect("file:/tmp/capture.sqlite?mode=ro&immutable=1", uri=True)
db.execute("PRAGMA trusted_schema=OFF")
table = db.execute("SELECT type FROM sqlite_master WHERE name='CUPTI_ACTIVITY_KIND_KERNEL'").fetchone()
if table != ("table",):
    raise SystemExit(1)
print(db.execute("SELECT COUNT(*) FROM CUPTI_ACTIVITY_KIND_KERNEL").fetchone()[0])
"""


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
            and type(capture.get("profiled_engine_pid")) is int and capture["profiled_engine_pid"] > 1
            and sha(capture.get("profiled_object")), "Stored diagnostic target differs from its sealed binding")
    count = export_kernel_count(objects / trace["sha256"], directory, request["budgets"]["scratch_bytes"],
                                request["budgets"]["transfer_s"])
    require(type(capture.get("cuda_kernels")) is int and capture["cuda_kernels"] == count, "Stored trace kernel count differs from the Agent capture")
    return dict(trace_sha256=trace["sha256"], cuda_kernels=count, engine_executable_sha256=binding["executable_sha256"])
