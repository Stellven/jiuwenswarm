"""Callable actor and checker tools for the MiMo MoE specialist CC."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

DEFAULT_MIMO_SYMBOLS = (
    'build_moe_ffn',
    'llm_build_mimo',
    'LLM_ARCH_MIMO',
    'ggml_mul_mat_id',
    'ggml_cuda_mul_mat_id',
    'GGML_TYPE_IQ2_XS', 'GGML_TYPE_MXFP4', 'GGML_TYPE_IQ2_XXS',
    'get_mmvq_mmid_max_batch',
    'mmq_x_best',
    'ggml_cuda_op_mul_mat_vec_q',
    'ggml_argsort_top_k',
    'ggml_top_k',
    'n_expert_used',
    'n_expert',
    'expert_weights',
    'llama_kv_cache',
    'llama_kv_unified',
    'moe_probs',
    'moe_routing',
)

SOURCE_EXTENSIONS = frozenset({
    '.h', '.hh', '.hpp', '.c', '.cc', '.cpp', '.cu', '.cuh', '.py', '.cmake',
})
SOURCE_FILENAMES = frozenset({'CMakeLists.txt'})
SKIP_DIRS = frozenset({'.git', 'build', 'build-cuda', 'third_party', '__pycache__', '.venv', 'node_modules'})
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_SEARCHED_FILES = 4000
CONFLICT_MARKERS = ('<<<<<<<', '=======', '>>>>>>>')
STAGE_NATIVE = 'native CC execution'


def _git(checkout: str | Path, *args: str, patch: bytes | None = None, env: dict | None = None) -> bytes:
    cmd = ['git', '--no-optional-locks', '-C', str(checkout), *args]
    proc = subprocess.run(cmd, input=patch, capture_output=True, env=env, timeout=30)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode('utf-8', errors='replace').strip()
        raise ValueError(f'git {args[0]} failed ({proc.returncode}): {detail}')
    return proc.stdout


def _is_source_file(path: Path) -> bool:
    return path.name in SOURCE_FILENAMES or path.suffix.lower() in SOURCE_EXTENSIONS


def locate_moe_symbols(
    checkout: str | Path,
    symbols: list[str] | tuple[str, ...] | None = None,
    max_matches: int = 64,
) -> dict:
    """Deterministically locate MiMo MoE routing/residency/KV/grouped-expert anchors in ``checkout``."""
    root = Path(checkout)
    if not root.is_dir():
        raise ValueError(f'Checkout directory does not exist: {root}')
    target_symbols = [str(s).strip() for s in (symbols or DEFAULT_MIMO_SYMBOLS) if str(s).strip()]
    if not target_symbols:
        target_symbols = list(DEFAULT_MIMO_SYMBOLS)
    limit = max(1, min(int(max_matches or 64), 500))

    compiled = [(sym, re.compile(r'\b' + re.escape(sym) + r'\b' if re.fullmatch(r'[A-Za-z0-9_]+', sym) else re.escape(sym)))
                for sym in target_symbols]

    anchors: list[dict] = []
    searched_files = 0
    truncated = False

    candidates: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith('.'))
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if _is_source_file(fpath):
                candidates.append(fpath)
                if len(candidates) >= MAX_SEARCHED_FILES:
                    break
        if len(candidates) >= MAX_SEARCHED_FILES:
            break

    for fpath in candidates:
        try:
            if fpath.is_symlink() or fpath.stat().st_size > MAX_FILE_BYTES:
                continue
            text = fpath.read_text(encoding='utf-8', errors='ignore')
        except OSError:
            continue
        searched_files += 1
        rel = fpath.relative_to(root).as_posix()
        for line_no, line in enumerate(text.splitlines(), 1):
            for sym, pattern in compiled:
                if pattern.search(line):
                    anchors.append({
                        'file': rel,
                        'line': line_no,
                        'symbol': sym,
                        'snippet': line.strip()[:160],
                    })
                    if len(anchors) >= limit:
                        truncated = True
                        return {
                            'anchors': anchors,
                            'searched_files': searched_files,
                            'truncated': truncated,
                        }
    return {
        'anchors': anchors,
        'searched_files': searched_files,
        'truncated': truncated,
    }


def _working_diff(checkout: Path) -> bytes:
    return _git(
        checkout,
        'diff',
        '--binary',
        '--no-ext-diff',
        '--no-textconv',
        '--no-renames',
        'HEAD',
    )


def _changed_files_from_patch(patch_text: str) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    for line in patch_text.splitlines():
        if line.startswith('diff --git '):
            parts = line.split()
            if len(parts) >= 4:
                path = parts[3]
                if path.startswith('b/'):
                    path = path[2:]
                if path and path not in seen:
                    seen.add(path)
                    files.append(path)
    return files


def _check_balanced_delimiters(text: str) -> str | None:
    """Lightweight bracket/brace balance check for C/C++/CUDA source files."""
    in_line_comment = False
    in_block_comment = False
    in_string: str | None = None
    escape = False
    stack: list[tuple[str, int]] = []
    pairs = {'(': ')', '{': '}', '[': ']'}
    closers = {')': '(', '}': '{', ']': '['}

    line_no = 1
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ''
        if ch == '\n':
            line_no += 1
            in_line_comment = False
            escape = False
            i += 1
            continue
        if in_line_comment:
            i += 1
            continue
        if in_block_comment:
            if ch == '*' and nxt == '/':
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue
        if in_string:
            if escape:
                escape = False
            elif ch == '\\':
                escape = True
            elif ch == in_string:
                in_string = None
            i += 1
            continue
        if ch == '/' and nxt == '/':
            in_line_comment = True
            i += 2
            continue
        if ch == '/' and nxt == '*':
            in_block_comment = True
            i += 2
            continue
        if ch in ('"', "'"):
            in_string = ch
            i += 1
            continue
        if ch in pairs:
            stack.append((ch, line_no))
        elif ch in closers:
            if not stack or stack[-1][0] != closers[ch]:
                return f'unmatched {ch!r} at line {line_no}'
            stack.pop()
        i += 1
    if in_block_comment:
        return 'unterminated block comment'
    if stack:
        opener, ln = stack[-1]
        return f'unclosed {opener!r} opened at line {ln}'
    return None


def local_patch_check(checkout: str | Path, diff_path: str | None = None) -> dict:
    """Run lightweight syntax, diff, and patch-applicability checks in the actor's own session."""
    root = Path(checkout)
    checks: list[dict] = []

    def record(name: str, status: str, detail):
        checks.append({'name': name, 'status': status, 'detail': detail})

    if not root.is_dir():
        record('checkout_exists', 'fail', f'Checkout does not exist: {root}')
        return {'passed': False, 'changed_files': [], 'checks': checks}

    patch_bytes: bytes = b''
    try:
        if diff_path:
            p = Path(diff_path)
            if not p.is_file():
                raise ValueError(f'Diff file not found: {p}')
            patch_bytes = p.read_bytes()
        else:
            patch_bytes = _working_diff(root)
    except (OSError, ValueError) as exc:
        record('read_diff', 'fail', str(exc))
        return {'passed': False, 'changed_files': [], 'checks': checks}

    if not patch_bytes.strip():
        record('non_empty_diff', 'fail', 'No diff changes found relative to HEAD')
        return {'passed': False, 'changed_files': [], 'checks': checks}
    record('non_empty_diff', 'pass', f'{len(patch_bytes)} bytes')

    patch_text = patch_bytes.decode('utf-8', errors='replace')
    changed_files = _changed_files_from_patch(patch_text)
    if not changed_files:
        record('changed_files', 'fail', 'Diff contains no file headers')
        return {'passed': False, 'changed_files': [], 'checks': checks}
    record('changed_files', 'pass', changed_files)

    # Patch applicability check against a temporary index seeded from HEAD.
    try:
        with tempfile.TemporaryDirectory(prefix='mimo-patch-check-') as tmp:
            idx = Path(tmp) / 'index'
            env = {**os.environ, 'GIT_INDEX_FILE': str(idx)}
            _git(root, '-c', 'core.splitIndex=false', 'read-tree', 'HEAD', env=env)
            _git(root, 'apply', '--cached', '--check', '-', patch=patch_bytes, env=env)
        record('git_apply_check', 'pass', 'Applies cleanly to HEAD')
    except (OSError, ValueError) as exc:
        record('git_apply_check', 'fail', str(exc))

    # Inspect touched files for UTF-8, merge markers, and lightweight syntax validity.
    conflict_hits: list[str] = []
    syntax_errors: list[str] = []
    for rel in changed_files:
        fpath = root / rel
        if not fpath.exists():
            continue  # deleted file
        try:
            raw = fpath.read_bytes()
            if b'\x00' in raw:
                syntax_errors.append(f'{rel}: binary null byte detected')
                continue
            text = raw.decode('utf-8')
        except (OSError, UnicodeDecodeError) as exc:
            syntax_errors.append(f'{rel}: unreadable UTF-8 ({exc})')
            continue
        for marker in CONFLICT_MARKERS:
            if any(line.startswith(marker) for line in text.splitlines()):
                conflict_hits.append(f'{rel}: contains merge marker {marker}')
        if fpath.suffix.lower() == '.py':
            try:
                ast.parse(text, filename=rel)
            except SyntaxError as exc:
                syntax_errors.append(f'{rel}:{exc.lineno}: {exc.msg}')
        elif fpath.suffix.lower() in {'.c', '.cc', '.cpp', '.h', '.hh', '.hpp', '.cu', '.cuh'}:
            err = _check_balanced_delimiters(text)
            if err:
                syntax_errors.append(f'{rel}: {err}')

    record('conflict_markers', 'fail' if conflict_hits else 'pass', conflict_hits or 'None')
    record('syntax_check', 'fail' if syntax_errors else 'pass', syntax_errors or f'Checked {len(changed_files)} file(s)')

    passed = all(c['status'] != 'fail' for c in checks)
    return {
        'passed': passed,
        'changed_files': changed_files,
        'checks': checks,
    }


def verify(inputs: dict) -> dict:
    """Checker verification: patch applicability, syntax checks, and MiMo MoE symbol targeting."""
    checkout = inputs['checkout']
    diff_path = inputs.get('diff_path')
    expected_symbols = inputs.get('expected_symbols') or list(DEFAULT_MIMO_SYMBOLS)

    local = local_patch_check(checkout, diff_path=diff_path)
    checks = [
        {
            'name': row['name'],
            'status': row['status'],
            'stage': STAGE_NATIVE,
            'detail': row['detail'],
        }
        for row in local['checks']
    ]

    root = Path(checkout)
    matched_symbols: list[str] = []
    if local['changed_files']:
        try:
            patch_bytes = Path(diff_path).read_bytes() if diff_path else _working_diff(root)
            patch_text = patch_bytes.decode('utf-8', errors='replace')
            for sym in expected_symbols:
                if sym in patch_text:
                    matched_symbols.append(sym)
            if not matched_symbols:
                # Also check if any changed file itself declares/contains a MiMo MoE symbol.
                for rel in local['changed_files']:
                    fpath = root / rel
                    if fpath.is_file():
                        body = fpath.read_text(encoding='utf-8', errors='ignore')
                        for sym in expected_symbols:
                            if sym in body and sym not in matched_symbols:
                                matched_symbols.append(sym)
        except (OSError, ValueError):
            pass

    if matched_symbols:
        checks.append({
            'name': 'mimo_symbol_target',
            'status': 'pass',
            'stage': STAGE_NATIVE,
            'detail': sorted(set(matched_symbols)),
        })
    else:
        checks.append({
            'name': 'mimo_symbol_target',
            'status': 'fail',
            'stage': STAGE_NATIVE,
            'detail': 'No MiMo MoE routing/residency/KV/grouped-expert symbols matched in changed files or diff',
        })

    done = all(c['status'] != 'fail' for c in checks)
    return {'done': done, 'checks': checks}


def main():
    packet = json.load(sys.stdin)
    capability = packet.get('capability')
    inputs = packet.get('inputs') or {}
    try:
        if capability == 'locate_moe_symbols':
            outputs = locate_moe_symbols(
                inputs['checkout'],
                symbols=inputs.get('symbols'),
                max_matches=inputs.get('max_matches', 64),
            )
        elif capability == 'local_patch_check':
            outputs = local_patch_check(
                inputs['checkout'],
                diff_path=inputs.get('diff_path'),
            )
        elif capability == 'verify':
            outputs = verify(inputs)
        else:
            print(json.dumps({
                'outcome': 'error',
                'error': {'code': 'INVALID_INPUT', 'message': f'Unknown capability: {capability!r}'},
            }))
            return
        print(json.dumps({'outcome': 'ok', 'outputs': outputs}, allow_nan=False))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({
            'outcome': 'error',
            'error': {'code': 'EXECUTION_FAILED', 'message': str(exc)},
        }))


if __name__ == '__main__':
    main()
