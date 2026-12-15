"""Shared, fast, zero-LLM deterministic toolkit for MiMo specialist CCs.

Provides callable actor capabilities (`locate_hooks`, `local_patch_check`,
`inspect_layout`) so coding agents can anchor symbols, verify local diffs, and
inspect GGUF pack layouts directly in their own session before submitting for
checker / Lab Manager custody.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
from typing import Any, Iterable, Sequence

DEFAULT_GLOBS: tuple[str, ...] = (
    "*.cpp",
    "*.c",
    "*.cu",
    "*.cuh",
    "*.h",
    "*.hpp",
    "*.py",
)

SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "build",
    "build-cuda",
    "third_party",
    "__pycache__",
    ".venv",
    "node_modules",
})

MAX_SCAN_BYTES = 2 * 1024 * 1024
MAX_PATCH_FILE_BYTES = 1024 * 1024  # 1 MiB
C_LIKE_SUFFIXES: frozenset[str] = frozenset({
    ".c", ".cc", ".cpp", ".cu", ".cuh", ".h", ".hh", ".hpp", ".inc",
})
CONFLICT_START_RE = re.compile(r"^(<{7}|>{7})(\s|$)")
CONFLICT_MID_RE = re.compile(r"^={7}$")

# Standard ggml_type enum values for lightweight GGUF header inspection.
_GGML_TYPE_NAMES: dict[int, str] = {
    0: "F32",
    1: "F16",
    2: "Q4_0",
    3: "Q4_1",
    6: "Q5_0",
    7: "Q5_1",
    8: "Q8_0",
    9: "Q8_1",
    10: "Q2_K",
    11: "Q3_K",
    12: "Q4_K",
    13: "Q5_K",
    14: "Q6_K",
    15: "Q8_K",
    16: "IQ2_XXS",
    17: "IQ2_XS",
    18: "IQ3_XXS",
    19: "IQ1_S",
    20: "IQ4_NL",
    21: "IQ3_S",
    22: "IQ2_S",
    23: "IQ4_XS",
    24: "I8",
    25: "I16",
    26: "I32",
    27: "I64",
    28: "F64",
    29: "IQ1_M",
    30: "BF16",
    34: "TQ1_0",
    35: "TQ2_0",
    39: "MXFP4",
    40: "NVFP4",
    41: "Q1_0",
    42: "Q2_0",
    43: "F8_E4M3",
}

# GGUF metadata value type scalar sizes (bytes).
_GGUF_SCALAR_SIZES: dict[int, int] = {
    0: 1,   # UINT8
    1: 1,   # INT8
    2: 2,   # UINT16
    3: 2,   # INT16
    4: 4,   # UINT32
    5: 4,   # INT32
    6: 4,   # FLOAT32
    7: 1,   # BOOL
    10: 8,  # UINT64
    11: 8,  # INT64
    12: 8,  # FLOAT64
}


def _resolve_checkout(checkout: str | os.PathLike[str]) -> Path:
    if not checkout or not str(checkout).strip():
        raise ValueError("checkout path is required")
    raw = Path(checkout)
    if not raw.exists() or not raw.is_dir():
        raise ValueError(f"checkout directory does not exist: {checkout}")
    return raw.resolve()


def _is_contained(root: Path, candidate: Path) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return resolved == root or resolved.is_relative_to(root)


def _compile_patterns(patterns: Iterable[str]) -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    seen: set[str] = set()
    for raw in patterns:
        if not isinstance(raw, str):
            continue
        pat = raw.strip()
        if not pat or pat in seen:
            continue
        seen.add(pat)
        try:
            compiled.append((pat, re.compile(pat)))
        except re.error:
            compiled.append((pat, re.compile(re.escape(pat))))
    return compiled


def locate_symbols(
    checkout: str | os.PathLike[str],
    patterns: Iterable[str],
    *,
    globs: Sequence[str] = DEFAULT_GLOBS,
    max_matches: int = 60,
) -> dict[str, Any]:
    """Search matching source files inside `checkout` for regex/literal `patterns`.

    Validates `checkout` exists, skips `.git` and common build directories, and
    never follows symlinks or traverses outside `checkout`.
    """
    root = _resolve_checkout(checkout)
    if not isinstance(max_matches, int) or isinstance(max_matches, bool) or max_matches < 1:
        raise ValueError("max_matches must be a positive integer")
    capped_max = min(max_matches, 500)

    compiled = _compile_patterns(patterns)
    active_globs = tuple(g for g in globs if isinstance(g, str) and g.strip()) or DEFAULT_GLOBS

    matches: list[dict[str, Any]] = []
    files_hit_set: set[str] = set()
    searched_files = 0
    truncated = False

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not (Path(dirpath) / d).is_symlink()
        )
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            if not any(fnmatch.fnmatch(fname, g) for g in active_globs):
                continue
            fpath = cur_dir / fname
            if fpath.is_symlink() or not _is_contained(root, fpath):
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            if not fpath.is_file() or st.st_size > MAX_SCAN_BYTES:
                continue
            try:
                raw = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            searched_files += 1
            text = raw.decode("utf-8", errors="replace")
            rel = fpath.resolve().relative_to(root).as_posix()
            for lineno, line in enumerate(text.splitlines(), start=1):
                for pat_str, regex in compiled:
                    if regex.search(line):
                        if len(matches) >= capped_max:
                            truncated = True
                            break
                        matches.append({
                            "file": rel,
                            "line": lineno,
                            "symbol": pat_str,
                            "text": line.strip()[:240],
                        })
                        files_hit_set.add(rel)
                if truncated:
                    break
            if truncated:
                break
        if truncated:
            break

    return {
        "checkout": str(root),
        "pattern_count": len(compiled),
        "matches": matches,
        "files_hit": sorted(files_hit_set),
        "searched_files": searched_files,
        "truncated": truncated,
    }


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        capture_output=True,
        check=False,
    )


def snapshot_diff(checkout, *, base=None, read_only=True):
    """Capture the canonical patch using a private index and, by default, private objects."""
    def git(*args, env=None):
        done = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(checkout), *args],
            capture_output=True, env=env, check=False,
        )
        if done.returncode:
            detail = done.stderr.decode(errors="replace").strip()[:300]
            raise ValueError(f"git {args[0]} failed: {detail}")
        return done.stdout

    with tempfile.TemporaryDirectory(prefix="factory-scratch-") as scratch:
        root = Path(scratch)
        env = dict(os.environ, GIT_INDEX_FILE=str(root / "index"))
        if read_only:
            objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects")
            alternates = root / "objects/info/alternates"
            alternates.parent.mkdir(parents=True)
            alternates.write_bytes(objects)
            env["GIT_OBJECT_DIRECTORY"] = str(root / "objects")
        git("read-tree", "HEAD", env=env)
        git("add", "-A", env=env)
        tree = git("write-tree", env=env).decode("ascii").strip()
        return git("diff", "--binary", "--full-index", "--no-renames", base or "HEAD", tree, env=env)


def added_c_source(patch: bytes) -> str:
    """Return added C-family code with comments masked using each hunk's context."""
    tokens = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|/\*.*?(?:\*/|\Z)|//[^\n]*''', re.DOTALL)
    source = False
    hunk: list[str] = []
    added: list[bool] = []
    output: list[str] = []

    def flush():
        if hunk:
            code = tokens.sub(
                lambda match: re.sub(r"[^\n]", " ", match[0]) if match[0].startswith("/") else match[0],
                "\n".join(hunk),
            )
            output.extend(line if is_added else "" for line, is_added in zip(code.split("\n"), added))
            output.append("")
            hunk.clear()
            added.clear()

    in_hunk = False
    for line in patch.decode("utf-8", errors="replace").splitlines():
        if line.startswith("diff --git "):
            flush()
            source = in_hunk = False
        elif not in_hunk and line.startswith("+++ "):
            source = Path(line[4:].strip('"').split("\t", 1)[0]).suffix in C_LIKE_SUFFIXES
        elif line.startswith("@@ "):
            flush()
            in_hunk = source
        elif in_hunk and line[:1] in {"+", " "}:
            hunk.append(line[1:])
            added.append(line[0] == "+")
    flush()
    return "\n".join(output)


def check_opt_in_source(added: str, env_gate: str, marker_prefix: str) -> list[dict]:
    """Check for a literal opt-in comparison and an actual INFO call in source additions."""
    read = rf'(?:std::)?getenv\s*\(\s*"{re.escape(env_gate)}"\s*\)'
    comparison = r'\b(?:std::)?strcmp\s*\(\s*{value}\s*,\s*"1"\s*\)\s*==\s*0\b'
    cached_comparison = comparison.replace("{value}", r"\1")
    cached = rf'\b(\w+)\s*=\s*{read}\s*;[^{{}}]*?\b\1\s*(?:!=\s*nullptr\s*)?&&\s*{cached_comparison}'
    marker = rf'\b(?:LLAMA_LOG_INFO|GGML_LOG_INFO|LOG_INF)\s*\(\s*"{re.escape(marker_prefix)}: active\b'
    return [
        dict(name="opt_in_env_gate", status="pass" if re.search(cached, added) else "fail",
             detail=f'{env_gate} must be read and compared to literal "1"'),
        dict(name="activation_marker_lv3", status="pass" if re.search(marker, added) else "fail",
             detail=f"Required INFO marker: {marker_prefix}: active"),
    ]


def run_opt_in_builder(domain_patterns: Sequence[str], env_gate: str, marker_prefix: str,
                       *, allowed_paths: Sequence[str] = ()) -> None:
    """Serve source-only discovery and verification for an opt-in C/CUDA builder."""
    try:
        packet = json.load(sys.stdin)
        capability, inputs = packet['capability'], packet['inputs']
        reply = dispatch_actor_tool(capability, inputs, domain_patterns=domain_patterns)
        if reply is None:
            if capability != 'verify':
                raise ValueError('Unknown capability')
            checkout = inputs['checkout']
            patch = local_patch_check(checkout, base_commit=inputs['base_commit'])
            checks = [dict(name='local_patch_check', status='pass' if patch['passed'] else 'fail',
                           detail=dict(diff_sha256=patch['diff_sha256'], issues=patch['issues'][:4]))]
            if patch['passed'] and allowed_paths:
                from fnmatch import fnmatchcase
                outside = [path for path in patch['paths'] if not any(fnmatchcase(path, pattern)
                                                                     for pattern in allowed_paths)]
                checks.append(dict(name='source_scope', status='fail' if outside else 'pass', detail=outside[:12]))
            if patch['passed']:
                candidate = snapshot_diff(checkout, base=patch['base_commit'])
                if hashlib.sha256(candidate).hexdigest() != patch['diff_sha256']:
                    raise ValueError('Checkout changed during verification')
                checks.extend(check_opt_in_source(added_c_source(candidate), env_gate, marker_prefix))
            for check in checks:
                check['stage'] = 'native CC execution'
            done = all(check['status'] == 'pass' for check in checks)
            reply = dict(outcome='ok', outputs=dict(done=done, checks=checks))
    except (KeyError, OSError, TypeError, ValueError):
        reply = dict(outcome='error', error=dict(code='INVALID_INPUT',
                     message='Invalid capability request or unreadable or changed checkout'))
    print(json.dumps(reply))


def _strip_c_comments_and_strings(text: str) -> str:
    """Remove C/C++/CUDA comments, string literals, and char literals for brace balance."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch == '"' or ch == "'":
            quote = ch
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _check_brace_balance(text: str) -> str | None:
    cleaned = _strip_c_comments_and_strings(text)
    depth = 0
    for ch in cleaned:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return "unbalanced braces: unexpected closing '}'"
    if depth != 0:
        return f"unbalanced braces: {depth} unclosed '{{'"
    return None


def local_patch_check(
    checkout: str | os.PathLike[str],
    *,
    base_commit: str | None = None,
    max_files: int = 64,
) -> dict[str, Any]:
    """Run fast local git diff/tree verification on `checkout`.

    Supports both working-tree changes (staged, unstaged, non-ignored untracked)
    and committed changes ahead of `base_commit`. Never touches global state or
    invokes any LLM.
    """
    root = _resolve_checkout(checkout)
    if not isinstance(max_files, int) or isinstance(max_files, bool) or max_files < 1:
        raise ValueError("max_files must be a positive integer")

    issues: list[str] = []
    warnings: list[str] = []

    inside = _git(root, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != b"true":
        return {
            "passed": False,
            "base_commit": base_commit or "",
            "head": "",
            "head_tree": "",
            "diff_sha256": "",
            "paths": [],
            "issues": [f"not a git work tree: {root}"],
            "warnings": warnings,
        }

    head_proc = _git(root, "rev-parse", "HEAD")
    tree_proc = _git(root, "rev-parse", "HEAD^{tree}")
    if head_proc.returncode != 0 or tree_proc.returncode != 0:
        return {
            "passed": False,
            "base_commit": base_commit or "",
            "head": "",
            "head_tree": "",
            "diff_sha256": "",
            "paths": [],
            "issues": ["repository has no valid HEAD commit"],
            "warnings": warnings,
        }

    head = head_proc.stdout.decode("utf-8", errors="replace").strip()
    head_tree = tree_proc.stdout.decode("utf-8", errors="replace").strip()

    if base_commit:
        base_proc = _git(root, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
        if base_proc.returncode != 0:
            return {
                "passed": False,
                "base_commit": str(base_commit),
                "head": head,
                "head_tree": head_tree,
                "diff_sha256": "",
                "paths": [],
                "issues": [f"invalid base_commit: {base_commit}"],
                "warnings": warnings,
            }
        base = base_proc.stdout.decode("utf-8", errors="replace").strip()
    else:
        base = head

    names_proc = _git(root, "diff", "--name-only", "-z", base)
    tracked_paths: list[str] = []
    if names_proc.returncode == 0 and names_proc.stdout:
        tracked_paths = [
            p.decode("utf-8", errors="replace")
            for p in names_proc.stdout.split(b"\x00")
            if p
        ]

    untracked_proc = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    untracked_paths: list[str] = []
    if untracked_proc.returncode == 0 and untracked_proc.stdout:
        untracked_paths = [
            p.decode("utf-8", errors="replace")
            for p in untracked_proc.stdout.split(b"\x00")
            if p
        ]

    paths = sorted(set(tracked_paths) | set(untracked_paths))

    try:
        diff_sha256 = hashlib.sha256(snapshot_diff(root, base=base)).hexdigest()
    except (OSError, ValueError) as exc:
        issues.append(f"cannot capture canonical patch: {exc}")
        diff_sha256 = ""

    if not paths:
        issues.append(f"no changed or untracked files relative to base_commit {base[:12]}")

    if len(paths) > max_files:
        issues.append(f"changed file count ({len(paths)}) exceeds max_files ({max_files})")

    for rel in paths:
        fpath = root / rel
        if not fpath.exists() and not fpath.is_symlink():
            # Deleted tracked file: allowed, nothing on disk to syntax-check.
            continue
        if fpath.is_symlink() or not _is_contained(root, fpath):
            issues.append(f"{rel}: symlink or path outside checkout is not allowed")
            continue
        if not fpath.is_file():
            issues.append(f"{rel}: changed path is not a regular file")
            continue
        try:
            size = fpath.stat().st_size
        except OSError as exc:
            issues.append(f"{rel}: stat failed ({exc})")
            continue
        if size > MAX_PATCH_FILE_BYTES:
            issues.append(f"{rel}: file size {size} exceeds 1 MiB limit ({MAX_PATCH_FILE_BYTES})")
            continue
        try:
            raw = fpath.read_bytes()
        except OSError as exc:
            issues.append(f"{rel}: read failed ({exc})")
            continue
        if b"\x00" in raw:
            issues.append(f"{rel}: binary file (contains NUL bytes)")
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            issues.append(f"{rel}: invalid UTF-8 ({exc})")
            continue

        conflict_lines: list[int] = []
        mid_lines: list[int] = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            if CONFLICT_START_RE.match(line):
                conflict_lines.append(lineno)
            elif CONFLICT_MID_RE.match(line):
                mid_lines.append(lineno)
        if conflict_lines:
            all_lines = sorted(conflict_lines + mid_lines)
            issues.append(f"{rel}: git merge conflict markers at lines {all_lines[:8]}")

        suffix = fpath.suffix.lower()
        if suffix == ".py":
            try:
                compile(text, rel, "exec")
            except SyntaxError as exc:
                issues.append(f"{rel}: python syntax error at line {exc.lineno}: {exc.msg}")
        elif suffix in C_LIKE_SUFFIXES:
            brace_warn = _check_brace_balance(text)
            if brace_warn:
                warnings.append(f"{rel}: {brace_warn}")

    # Fast (<20ms) diff-level C++ defect guards (catches Run 2B unimplemented header overloads
    # and Run 2C LOG_*V missing integer verbosity argument without running full CMake).
    _logv_re = re.compile(r'\bLOG_(?:INF|WRN|ERR|DBG)V\s*\(\s*"')
    _hdr_decl_re = re.compile(
        r'^\s*(?:virtual\s+)?(?:static\s+)?(?:const\s+)?[A-Za-z_][A-Za-z0-9_:<>&*\s]+\s+'
        r'([A-Za-z_][A-Za-z0-9_]*)\s*\(([^;{}]*)\)\s*(?:const\s*)?(?:noexcept\s*)?;\s*$'
    )
    _current_file = None
    _added_hdr_decls: list[tuple[str, str]] = []
    _added_impl_text: list[str] = []
    _diff_str = _git(root, 'diff', '--unified=0', base).stdout.decode('utf-8', errors='replace')
    for raw_line in _diff_str.splitlines():
        if raw_line.startswith('+++ b/'):
            _current_file = raw_line[6:].strip()
            continue
        if not raw_line.startswith('+') or raw_line.startswith('+++') or not _current_file:
            continue
        code_line = raw_line[1:]
        csuf = Path(_current_file).suffix.lower()
        if csuf in C_LIKE_SUFFIXES:
            if _logv_re.search(code_line):
                issues.append(
                    f"{_current_file}: LOG_*V macro requires a leading integer verbosity argument before the format string"
                )
            if csuf in {'.h', '.hpp', '.cuh'}:
                stripped = code_line.strip()
                if (not stripped.startswith('//') and 'inline ' not in stripped
                        and '= 0;' not in stripped and '= default;' not in stripped and '= delete;' not in stripped
                        and not stripped.startswith('return ') and not stripped.startswith('typedef ')
                        and not stripped.startswith('using ') and not stripped.startswith('friend ')):
                    m_decl = _hdr_decl_re.match(code_line)
                    if m_decl:
                        sym = m_decl.group(1)
                        if sym not in {'if', 'for', 'while', 'switch', 'catch', 'return', 'sizeof'}:
                            _added_hdr_decls.append((_current_file, sym))
            elif csuf in {'.c', '.cc', '.cpp', '.cu'}:
                _added_impl_text.append(code_line)

    if _added_hdr_decls:
        impl_corpus = '\n'.join(_added_impl_text)
        for hdr_file, sym in _added_hdr_decls:
            def_pat = re.compile(rf'\b{re.escape(sym)}\s*\([^;{{}}]*\)[^{{;]*\{{')
            if def_pat.search(impl_corpus):
                continue
            sibling_found = False
            for ext in ('.cpp', '.cc', '.cu', '.c'):
                sib = root / Path(hdr_file).with_suffix(ext)
                if sib.is_file():
                    try:
                        sib_text = sib.read_text(encoding='utf-8', errors='replace')
                    except OSError:
                        sib_text = ''
                    if def_pat.search(sib_text):
                        sibling_found = True
                        break
            if not sibling_found:
                issues.append(
                    f"{hdr_file}: declared '{sym}(...)' in header without a matching definition in modified/sibling .cpp"
                )

    return {
        "passed": len(issues) == 0,
        "base_commit": base,
        "head": head,
        "head_tree": head_tree,
        "diff_sha256": diff_sha256,
        "paths": paths,
        "issues": issues,
        "warnings": warnings,
    }


def _read_exact(fp: Any, n: int) -> bytes:
    data = fp.read(n)
    if len(data) != n:
        raise EOFError("truncated GGUF header")
    return data


def _read_gguf_str(fp: Any) -> str:
    (length,) = struct.unpack("<Q", _read_exact(fp, 8))
    if length > 1024 * 1024:
        raise ValueError("GGUF string length exceeds safety bound")
    return _read_exact(fp, length).decode("utf-8", errors="replace")


def _skip_gguf_value(fp: Any, vtype: int, depth: int = 0) -> None:
    if depth > 8:
        raise ValueError("GGUF metadata nesting too deep")
    if vtype in _GGUF_SCALAR_SIZES:
        fp.seek(_GGUF_SCALAR_SIZES[vtype], os.SEEK_CUR)
    elif vtype == 8:  # STRING
        (length,) = struct.unpack("<Q", _read_exact(fp, 8))
        fp.seek(length, os.SEEK_CUR)
    elif vtype == 9:  # ARRAY
        elem_type, count = struct.unpack("<IQ", _read_exact(fp, 12))
        if elem_type in _GGUF_SCALAR_SIZES:
            fp.seek(_GGUF_SCALAR_SIZES[elem_type] * count, os.SEEK_CUR)
        else:
            for _ in range(count):
                _skip_gguf_value(fp, elem_type, depth + 1)
    else:
        raise ValueError(f"unknown GGUF value type {vtype}")


def _inspect_single_gguf_header(path: Path) -> tuple[int, dict[str, int]]:
    """Read only the GGUF header tensor table (never tensor payload bytes)."""
    precision_counts: dict[str, int] = {}
    try:
        with path.open("rb") as fp:
            magic = fp.read(4)
            if magic != b"GGUF":
                return 0, {}
            version, tensor_count, kv_count = struct.unpack("<IQQ", _read_exact(fp, 20))
            if version not in (2, 3) or tensor_count > 500_000 or kv_count > 100_000:
                return 0, {}
            for _ in range(kv_count):
                _read_gguf_str(fp)
                (vtype,) = struct.unpack("<I", _read_exact(fp, 4))
                _skip_gguf_value(fp, vtype)
            for _ in range(tensor_count):
                _read_gguf_str(fp)
                (n_dims,) = struct.unpack("<I", _read_exact(fp, 4))
                fp.seek(8 * n_dims, os.SEEK_CUR)
                ggml_type, _offset = struct.unpack("<IQ", _read_exact(fp, 12))
                label = _GGML_TYPE_NAMES.get(ggml_type, f"TYPE_{ggml_type}")
                precision_counts[label] = precision_counts.get(label, 0) + 1
            return int(tensor_count), precision_counts
    except (OSError, EOFError, ValueError, struct.error):
        return 0, {}


def _extract_manifest_shards(data: dict[str, Any], base_dir: Path) -> list[dict[str, Any]]:
    raw_list = (
        data.get("files")
        or data.get("shards")
        or data.get("parts")
        or []
    )
    shards: list[dict[str, Any]] = []
    if isinstance(raw_list, list):
        for entry in raw_list:
            if isinstance(entry, str):
                p = Path(entry)
                if not p.is_absolute():
                    p = base_dir / p
                size = p.stat().st_size if p.is_file() else 0
                shards.append({"name": Path(entry).name, "bytes": int(size)})
            elif isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("path") or entry.get("file") or "")
                size_val = entry.get("bytes", entry.get("size_bytes", entry.get("size")))
                if size_val is None and name:
                    p = Path(name)
                    if not p.is_absolute():
                        p = base_dir / p
                    size_val = p.stat().st_size if p.is_file() else 0
                item: dict[str, Any] = {
                    "name": Path(name).name if name else "",
                    "bytes": int(size_val or 0),
                }
                if entry.get("sha256"):
                    item["sha256"] = str(entry["sha256"])
                shards.append(item)
    return shards


def _extract_manifest_precision_groups(data: dict[str, Any]) -> tuple[int, dict[str, int]]:
    groups: dict[str, int] = {}
    tensor_count = 0

    role_census = data.get("role_census")
    if isinstance(role_census, dict):
        for role, info in role_census.items():
            if isinstance(info, dict):
                if isinstance(info.get("types"), dict):
                    for dtype, cnt in info["types"].items():
                        if isinstance(cnt, int):
                            groups[f"{role}:{dtype}"] = groups.get(f"{role}:{dtype}", 0) + cnt
                            tensor_count += cnt
                elif isinstance(info.get("count"), int):
                    dtype = str(info.get("dtype") or info.get("type") or "unknown")
                    groups[f"{role}:{dtype}"] = groups.get(f"{role}:{dtype}", 0) + info["count"]
                    tensor_count += info["count"]
            elif isinstance(info, int):
                groups[str(role)] = groups.get(str(role), 0) + info
                tensor_count += info

    tensors = data.get("tensors")
    if isinstance(tensors, list) and not groups:
        tensor_count = len(tensors)
        for item in tensors:
            if isinstance(item, dict):
                dtype = str(item.get("type") or item.get("dtype") or item.get("target_type") or "unknown")
                groups[dtype] = groups.get(dtype, 0) + 1
    elif isinstance(tensors, dict) and not groups:
        tensor_count = len(tensors)
        for item in tensors.values():
            dtype = str(item.get("type") or item.get("dtype") or "unknown") if isinstance(item, dict) else str(item)
            groups[dtype] = groups.get(dtype, 0) + 1

    explicit_groups = data.get("precision_groups") or data.get("tensor_types") or data.get("dtypes")
    if isinstance(explicit_groups, dict) and not groups:
        for k, v in explicit_groups.items():
            if isinstance(v, int):
                groups[str(k)] = v
                tensor_count += v

    if tensor_count == 0 and isinstance(data.get("tensor_count"), int):
        tensor_count = data["tensor_count"]

    return tensor_count, groups


def inspect_gguf_layout(path_or_manifest: str | os.PathLike[str]) -> dict[str, Any]:
    """Read a GGUF pack manifest JSON or directory of `.gguf` shards.

    Returns shard count, total bytes, and tensor/precision group summary without
    re-hashing shards or reading tensor payloads.
    """
    if not path_or_manifest or not str(path_or_manifest).strip():
        raise ValueError("path_or_manifest is required")
    target = Path(path_or_manifest).resolve()
    if not target.exists():
        raise ValueError(f"path does not exist: {path_or_manifest}")

    if target.is_file() and target.suffix.lower() == ".json":
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"manifest JSON must be an object: {target}")
        shards = _extract_manifest_shards(data, target.parent)
        total_bytes = sum(s["bytes"] for s in shards)
        if total_bytes == 0 and isinstance(data.get("total_bytes"), int):
            total_bytes = data["total_bytes"]
        tensor_count, precision_groups = _extract_manifest_precision_groups(data)
        return {
            "path": str(target),
            "source_kind": "manifest",
            "shard_count": len(shards),
            "total_bytes": int(total_bytes),
            "shards": shards,
            "tensor_count": int(tensor_count),
            "precision_groups": precision_groups,
        }

    if target.is_file():
        size = target.stat().st_size
        tcount, pgroups = _inspect_single_gguf_header(target)
        return {
            "path": str(target),
            "source_kind": "gguf_file",
            "shard_count": 1,
            "total_bytes": int(size),
            "shards": [{"name": target.name, "bytes": int(size)}],
            "tensor_count": int(tcount),
            "precision_groups": pgroups,
        }

    # Directory: collect .gguf shards sorted by name; if none exist, fall back to a manifest JSON.
    gguf_files = sorted(p for p in target.iterdir() if p.is_file() and p.suffix.lower() == ".gguf")
    if not gguf_files:
        for candidate in ("manifest.json", "pack-manifest.json"):
            mpath = target / candidate
            if mpath.is_file():
                return inspect_gguf_layout(mpath)
        json_files = sorted(p for p in target.iterdir() if p.is_file() and p.suffix.lower() == ".json")
        if len(json_files) == 1:
            return inspect_gguf_layout(json_files[0])
        return {
            "path": str(target),
            "source_kind": "directory",
            "shard_count": 0,
            "total_bytes": 0,
            "shards": [],
            "tensor_count": 0,
            "precision_groups": {},
        }

    shards = []
    total_bytes = 0
    total_tensors = 0
    precision_groups: dict[str, int] = {}
    for gf in gguf_files:
        size = gf.stat().st_size
        total_bytes += size
        shards.append({"name": gf.name, "bytes": int(size)})
        tcount, pgroups = _inspect_single_gguf_header(gf)
        total_tensors += tcount
        for k, v in pgroups.items():
            precision_groups[k] = precision_groups.get(k, 0) + v

    return {
        "path": str(target),
        "source_kind": "directory",
        "shard_count": len(shards),
        "total_bytes": int(total_bytes),
        "shards": shards,
        "tensor_count": int(total_tensors),
        "precision_groups": precision_groups,
    }


def dispatch_actor_tool(
    capability: str | None,
    inputs: dict[str, Any] | None,
    *,
    domain_patterns: Sequence[str],
    default_globs: Sequence[str] = DEFAULT_GLOBS,
) -> dict[str, Any] | None:
    """Dispatch callable actor capabilities (`locate_hooks`, `local_patch_check`, `inspect_layout`).

    Returns a complete CCv2 response envelope (`{"outcome": ..., ...}`) when
    `capability` is an actor tool, or `None` to fall through to the CC's existing
    `verify` / checker logic.
    """
    payload = inputs if isinstance(inputs, dict) else {}
    try:
        if capability == "locate_hooks":
            checkout = payload.get("checkout")
            raw_patterns = payload.get("patterns")
            patterns = raw_patterns if raw_patterns else domain_patterns
            raw_globs = payload.get("globs")
            globs = tuple(raw_globs) if raw_globs else default_globs
            max_matches = payload.get("max_matches", 60)
            outputs = locate_symbols(
                checkout,
                patterns,
                globs=globs,
                max_matches=max_matches,
            )
            return {"outcome": "ok", "outputs": outputs}

        if capability == "local_patch_check":
            checkout = payload.get("checkout")
            base_commit = payload.get("base_commit")
            max_files = payload.get("max_files", 64)
            outputs = local_patch_check(
                checkout,
                base_commit=base_commit,
                max_files=max_files,
            )
            return {"outcome": "ok", "outputs": outputs}

        if capability == "inspect_layout":
            target = (
                payload.get("path_or_manifest")
                or payload.get("path")
                or payload.get("manifest")
            )
            outputs = inspect_gguf_layout(target)
            return {"outcome": "ok", "outputs": outputs}
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return {
            "outcome": "error",
            "error": {
                "code": "INVALID_INPUT",
                "message": str(exc),
            },
        }
    return None
