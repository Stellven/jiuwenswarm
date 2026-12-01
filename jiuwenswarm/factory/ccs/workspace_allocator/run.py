"""Static verification of a workspace allocator builder diff."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from helpers.workspace_budget import check_budget, parse_compute_buffers
from helpers.capsule_checks import check_safety
from helpers.verify_churn import signature_changes
from helpers.verify_gate import gate_silence, read_source


ENV_GATE = "LLAMA_WORKSPACE_BUDGET"
MARKER_PREFIX = "workspace_allocator:"
LOG_MACROS = ('LLAMA_LOG_INFO',)
STATS_FIELDS = ('reserved_bytes', 'peak_bytes', 'n_ubatch_requested', 'n_ubatch_admitted', 'reserves', 'alloc_failures')
HOT_PATH = False
ALLOWED_PATHS = {
    "src/CMakeLists.txt",
    "src/llama-context.cpp",
    "src/llama-context.h",
    "src/llama-workspace-ledger.cpp",
    "src/llama-workspace-ledger.h",
}
# Paths the component must not edit even when a work order is broad.
PROTECTED = re.compile(r"^(?:src/llama-(?:kv-cache|kv-cells|memory|graph|sampler|model|moe-cache|mmap|quant|batch)[^/]*$|src/models/|ggml/|tools/|common/|include/)")
SOURCE_SUFFIXES = {".c", ".cc", ".cpp", ".cu", ".cuh", ".h", ".hpp"}
SYNTAX_SUFFIXES = {'.cpp', '.h'}
INCLUDE_DIRS = ("src", "include", "ggml/include", "ggml/src", "common", "tools/server", "vendor")
STATIC = "native CC execution"


def git(checkout, *args, patch=None, accepted=(0,), env=None):
    command = ["git", "--no-optional-locks", "-C", str(checkout), *args]
    result = subprocess.run(command, input=patch, capture_output=True, env=env)
    if result.returncode not in accepted:
        detail = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise ValueError(f"git {args[0]} exited {result.returncode}: {detail}")
    return result.stdout


def working_diff(checkout):
    options = ("--binary", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--src-prefix=a/", "--dst-prefix=b/")
    patch = git(checkout, "diff", *options, "HEAD", "--")
    for path in git(checkout, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
        if path:
            patch += git(checkout, "diff", "--no-index", *options, "--", "/dev/null",
                         os.fsdecode(path), accepted=(0, 1))
    return patch


def patch_paths(checkout, patch):
    stats = git(checkout, "apply", "--numstat", "-z", "-", patch=patch)
    paths = set()
    for record in stats.split(b"\0")[:-1]:
        added, removed, path = record.split(b"\t", 2)
        if not path or added == b"-" or removed == b"-":
            raise ValueError("Expected a text patch with regular source paths")
        paths.add(os.fsdecode(path))
    if not paths:
        raise ValueError("Expected a nonempty patch")
    unsafe = rb"^(?:rename |copy |old mode |new mode |deleted file mode |new file mode (?!100644$))"
    if re.search(unsafe, patch, re.MULTILINE):
        raise ValueError("Expected text edits and regular file additions only")
    return paths


def added_hunks(patch):
    """Yield contiguous source additions, masking comments in the visible context."""
    source = False
    in_hunk = False
    postimage = []
    added = []
    for line in patch.decode(errors="replace").splitlines():
        if in_hunk and line[:1] in {"+", " ", "-", "\\"}:
            if source and line[0] in {"+", " "}:
                postimage.append(line[1:])
                added.append(line[0] == "+")
            continue
        if postimage:
            yield from source_additions(postimage, added)
            postimage, added = [], []
        if line.startswith("diff --git "):
            source = False
            in_hunk = False
        elif line.startswith("+++ "):
            source = Path(line[4:].split("\t", 1)[0]).suffix in SOURCE_SUFFIXES
        elif line.startswith("@@ "):
            in_hunk = True
    if postimage:
        yield from source_additions(postimage, added)


def source_additions(postimage, added):
    literals_or_comments = r"""\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|/\*.*?(?:\*/|\Z)|//[^\n]*"""

    def mask(match):
        value = match[0]
        if value.startswith("/"):
            return re.sub(r"[^\n]", " ", value)
        return value

    code = re.sub(literals_or_comments, mask, "\n".join(postimage), flags=re.DOTALL)
    run = []
    for line, is_added in zip(code.split("\n"), added):
        if is_added:
            run.append(line)
        elif run:
            yield "\n".join(run)
            run = []
    if run:
        yield "\n".join(run)


GATE_DECLARATION = (
    r'^[ \t]*(?:static[ \t]+)?(?:const[ \t]+char[ \t]*\*(?:[ \t]*const)?|auto[ \t]*\*?)[ \t]*(\w+)[ \t]*=[ \t]*'
    r'(?:std::)?getenv[ \t]*\([ \t]*"{gate}"[ \t]*\)[ \t]*;'
    r'[ \t]*\n[ \t]*(?:static[ \t]+)?const[ \t]+bool[ \t]+\w+[ \t]*=[ \t]*\1[ \t]*!=[ \t]*nullptr[ \t]*&&[ \t]*'
    r'(?:std::)?strcmp[ \t]*\([ \t]*\1[ \t]*,[ \t]*"1"[ \t]*\)[ \t]*==[ \t]*0[ \t]*;'
)


def default_off(hunks, env_gate):
    pattern = GATE_DECLARATION.replace("{gate}", re.escape(env_gate))
    return any(re.search(pattern, hunk, re.MULTILINE) for hunk in hunks)


def gate_reads(hunks, env_gate):
    """Classify each added read of the gate as cached (static) or a plain local."""
    pattern = rf'^[ \t]*(static[ \t]+)?[^\n=;]*=[ \t]*(?:std::)?getenv[ \t]*\([ \t]*"{re.escape(env_gate)}"'
    reads = [match for hunk in hunks for match in re.finditer(pattern, hunk, re.MULTILINE)]
    cached = sum(1 for match in reads if match[1])
    if not reads:
        return "fail", "No added read of the gate"
    if cached == len(reads):
        return "pass", f"{cached} read(s) of {env_gate} are static, evaluated once"
    detail = (f"{len(reads) - cached} read(s) of {env_gate} are plain locals. Confirm each runs once at "
              "construction and never on a per-operation path")
    return ("fail" if HOT_PATH else "info"), detail


def added_marker(hunks, marker):
    macros = "|".join(LOG_MACROS)
    pattern = rf'^\s*(?:{macros})\s*\(\s*"{re.escape(marker)}'
    return any(re.search(pattern, hunk, re.MULTILINE) for hunk in hunks)


def missing_stats_fields(hunks):
    """Return stats fields absent from the added stats marker literal."""
    macros = "|".join(LOG_MACROS)
    pattern = rf'(?:{macros})\s*\(\s*"{re.escape(MARKER_PREFIX)} stats[^;]*;'
    for hunk in hunks:
        found = re.search(pattern, hunk, re.DOTALL)
        if found:
            return [field for field in STATS_FIELDS if not re.search(rf"\b{field}=", found[0])]
    return list(STATS_FIELDS)


def materialize(scratch, checkout, paths, patch, from_head):
    git(scratch, "init", "-q", "--template=")
    new_paths = []
    for name in sorted(paths):
        dest = scratch / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        source = checkout / name
        if from_head:
            if not git(checkout, "ls-tree", "HEAD", "--", name):
                new_paths.append(name)
                continue
            dest.write_bytes(git(checkout, "show", "HEAD:" + name))
        elif source.is_file():
            shutil.copyfile(source, dest)
        else:
            new_paths.append(name)

    git(scratch, "apply", "--check", "-", patch=patch)
    git(scratch, "apply", "-", patch=patch)
    return new_paths


# Classify the driver diagnostic separately from preprocessor include failures.
def missing_compiler_tool(stderr):
    match = re.search(
        r"^[^:\n]+: (?:fatal )?error: (?:cannot execute ['‘]([^'’\n]+)['’]: "
        r"(?:exec\w*: )?No such file or directory|cannot find ['‘]([^'’\n]+)['’])$",
        stderr, re.MULTILINE,
    )
    return Path(match[1] or match[2]).name if match else None


def missing_include(stderr):
    errors = [line for line in stderr.splitlines() if "error:" in line]
    if len(errors) == 1:
        return re.fullmatch(r".+:\d+:\d+: fatal error: (.+): No such file or directory", errors[0])
    return None


def syntax_check(scratch, checkout, paths, record):
    units = [name for name in paths if Path(name).suffix in SYNTAX_SUFFIXES]
    if not units:
        record("new_files_syntax", "skipped", "No new C++ units or headers")
        return
    compiler = shutil.which("g++")
    if compiler is None:
        record("new_files_syntax", "skipped", "C++ syntax checking requires g++.", missing_tool="g++")
        return

    includes = [scratch / "src", *(scratch / name for name in INCLUDE_DIRS[1:]),
                *(checkout / name for name in INCLUDE_DIRS)]
    options = ["-std=c++17", "-fsyntax-only", *(f"-I{path}" for path in includes)]
    failures, skips, passed = [], [], []
    for name in units:
        # Compile headers via an include to avoid treating them as primary source files.
        cmd = [compiler, *options, "-x", "c++", "-"]
        source = f'#include "{(scratch / name).as_posix()}"\n'
        if name.endswith(".cpp"):
            cmd = [compiler, *options, str(scratch / name)]
            source = None
        result = subprocess.run(cmd, cwd=scratch, input=source, text=True, capture_output=True,
                                env={**os.environ, "LC_ALL": "C"}, errors="replace")
        if result.returncode == 0:
            passed.append(name)
        elif tool := missing_compiler_tool(result.stderr):
            detail = {"passed": passed, "missing_headers": skips, "errors": failures, "tool_error": result.stderr.strip()}
            record("new_files_syntax", "fail" if failures else "skipped", detail, missing_tool=tool)
            return
        elif missing_include(result.stderr):
            skips.append(f"{name}: {result.stderr.strip()}")
        else:
            failures.append(f"{name}: {result.stderr.strip()}")
    detail = {"passed": passed, "missing_headers": skips, "errors": failures}
    if failures:
        record("new_files_syntax", "fail", detail, "compile")
    elif skips:
        record("new_files_syntax", "skipped", detail)
    else:
        record("new_files_syntax", "pass", detail, "compile")


def check_unset_capture(capture, patch):
    """Verify the supplied bytes; the capsule checker checks their run receipts and source trace."""
    if capture["diff_sha256"] != hashlib.sha256(patch).hexdigest():
        raise ValueError("gate-unset evidence names a different candidate diff")
    stock, unset, log = (Path(capture[key]) for key in ("stock_output", "unset_output", "unset_log"))
    if not all(path.is_file() and path.stat().st_size for path in (stock, unset, log)):
        raise ValueError("gate-unset evidence requires three nonempty regular files")
    if stock.samefile(unset) or stock.samefile(log) or unset.samefile(log):
        raise ValueError("gate-unset evidence requires distinct runs, nonempty output and a nonempty log")
    with stock.open("rb") as baseline, unset.open("rb") as candidate:
        while chunk := baseline.read(1024 * 1024):
            if chunk != candidate.read(len(chunk)):
                raise ValueError(f"{unset}: gate-unset output differs from stock")
        if candidate.read(1):
            raise ValueError(f"{unset}: gate-unset output is longer than stock")
    prefix = re.compile(rb"(?<![\w.])" + re.escape(MARKER_PREFIX.encode()))
    with log.open("rb") as stream:
        for line_number, line in enumerate(stream, 1):
            if prefix.search(line):
                raise ValueError(f"{log}:{line_number}: component marker in gate-unset log")
    return "Stock and unset output bytes match; gate-unset log is silent."


def verify(inputs):
    checks = []

    def record(name, status, detail, stage=STATIC, *, missing_tool=None):
        row = dict(name=name, status=status, detail=detail, stage=stage)
        if missing_tool is not None:
            row["missing_tool"] = missing_tool
        checks.append(row)

    if shutil.which("git") is None:
        record("git_checkout", "skipped", "Git is required to inspect the checkout.", missing_tool="git")
        return {"done": False, "checks": checks}

    try:
        checkout = Path(inputs["checkout"]).expanduser().resolve()
        if Path(os.fsdecode(git(checkout, "rev-parse", "--show-toplevel")).rstrip()) != checkout:
            raise ValueError("checkout must be the root of the Git working tree")
        env_gate = inputs.get("env_gate", ENV_GATE)
        if env_gate != ENV_GATE:
            raise ValueError(f"env_gate must be {ENV_GATE}")
        requested = inputs.get("markers", [])
        if not isinstance(requested, list) or any(not isinstance(item, str) or not item for item in requested):
            raise ValueError("markers must be a list of nonempty strings")
        markers = tuple(dict.fromkeys((*(f"{MARKER_PREFIX} {label}" for label in ("active", "inactive (", "stats")),
                                       *requested)))
        patch_path = inputs.get("diff_path")
        patch = Path(patch_path).expanduser().read_bytes() if patch_path else working_diff(checkout)
        paths = patch_paths(checkout, patch)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        record("patch_input", "fail", str(exc))
        return {"done": False, "checks": checks}

    record("high_churn_signatures", "info", signature_changes(patch))
    forbidden = sorted(paths - ALLOWED_PATHS)
    record("allowed_paths", "fail" if forbidden else "pass", forbidden or sorted(paths))
    protected = [path for path in forbidden if PROTECTED.search(path)]
    record("protected_paths", "fail" if protected else "pass", protected)

    applicable = False
    try:
        if patch_path:
            git(checkout, "apply", "--check", "-", patch=patch)
        else:
            # The candidate is already in the working tree. Use a private index
            # loaded from HEAD for the applicability check.
            with tempfile.TemporaryDirectory(prefix="workspace_allocator-") as temp:
                index = Path(temp) / "index"
                env = {**os.environ, "GIT_INDEX_FILE": str(index)}
                git(checkout, "-c", "core.splitIndex=false", "read-tree", "HEAD", env=env)
                git(checkout, "apply", "--cached", "--check", "-", patch=patch, env=env)
        applicable = True
        record("git_apply_check", "pass", "Checkout" if patch_path else "Checkout HEAD")
    except (OSError, ValueError) as exc:
        record("git_apply_check", "fail", str(exc))

    hunks = list(added_hunks(patch))
    has_gate = default_off(hunks, env_gate)
    record("env_gate_default_off", "pass" if has_gate else "fail", env_gate)
    record("gate_read_cached", *gate_reads(hunks, env_gate)) if has_gate else None
    missing = [marker for marker in markers if not added_marker(hunks, marker)]
    record("activation_markers", "fail" if missing else "pass", missing or list(markers))
    absent_fields = missing_stats_fields(hunks)
    record("stats_fields", "fail" if absent_fields else "pass", absent_fields or list(STATS_FIELDS))

    if applicable and not forbidden:
        try:
            with tempfile.TemporaryDirectory(prefix="workspace_allocator-") as temp:
                scratch = Path(temp)
                new_paths = materialize(scratch, checkout, paths, patch, from_head=not patch_path)
                record("gate_unset_silence", *gate_silence(
                    patch, lambda path: read_source(scratch, path), env_gate, MARKER_PREFIX
                ))
                check_safety(scratch, patch, record)
                syntax_check(scratch, checkout, new_paths, record)
        except (OSError, ValueError) as exc:
            record("new_files_syntax", "fail", str(exc))
    else:
        record("new_files_syntax", "skipped", "Requires an applicable patch within the allowlist")
    unresolved = any(row["status"] == "inconclusive" for row in checks)
    if "unset_capture" in inputs:
        try:
            detail = check_unset_capture(inputs["unset_capture"], patch)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            record("gate_unset_parity", "fail", str(exc))
        else:
            record("gate_unset_parity", "pass", detail)
            unresolved = False
    done = not unresolved and all(row["status"] != "fail" and "missing_tool" not in row for row in checks)
    return {"done": done, "checks": checks}


def main():
    packet = json.load(sys.stdin)
    try:
        capability = packet["capability"]
        inputs = packet["inputs"]
        if capability == "verify":
            outputs = verify(inputs)
        elif capability == "compare_budget":
            outputs = check_budget(parse_compute_buffers(inputs["log"]), inputs["budget_bytes"])
        else:
            raise ValueError(f"Unknown capability {capability!r}")
    except (KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"outcome": "error", "error": {"code": "INVALID_INPUT", "message": str(exc)}}))
        return
    print(json.dumps({"outcome": "ok", "outputs": outputs}))


if __name__ == "__main__":
    main()
