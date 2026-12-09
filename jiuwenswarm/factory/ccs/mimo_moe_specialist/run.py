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

import yaml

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
MAX_PATCH_BYTES = 2 * 1024 * 1024
MAX_SEARCHED_FILES = 4000
CONFLICT_MARKERS = ('<<<<<<<', '=======', '>>>>>>>')
STAGE_NATIVE = 'native CC execution'
COMPONENT = Path(__file__).resolve().parent / 'components/mimo_moe_routing/component.yaml'


def _git(checkout: str | Path, *args: str, patch: bytes | None = None, env: dict | None = None) -> bytes:
    cmd = ['git', '--no-optional-locks', '-C', str(checkout), *args]
    proc = subprocess.run(cmd, input=patch, capture_output=True, env=env, timeout=30)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode('utf-8', errors='replace').strip()
        raise ValueError(f'git {args[0]} failed ({proc.returncode}): {detail}')
    return proc.stdout


def _is_source_file(path: Path) -> bool:
    return path.name in SOURCE_FILENAMES or path.suffix.lower() in SOURCE_EXTENSIONS


def _symbol_pattern(symbol: str) -> re.Pattern:
    escaped = re.escape(symbol)
    return re.compile(r'\b' + escaped + r'\b' if re.fullmatch(r'[A-Za-z0-9_]+', symbol) else escaped)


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

    compiled = [(sym, _symbol_pattern(sym)) for sym in target_symbols]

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


def _added_lines(diff: bytes) -> list[str]:
    lines = []
    in_hunk = False
    for line in diff.split(b'\n'):
        if line.startswith(b'diff --git '):
            in_hunk = False
        elif line.startswith(b'@@ '):
            in_hunk = True
        elif in_hunk and line.startswith(b'+'):
            lines.append(line[1:].decode('utf-8', errors='replace'))
    return lines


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


def _check_postimage(rel: str, raw: bytes, conflict_hits: list[str], syntax_errors: list[str]) -> None:
    if b'\x00' in raw:
        syntax_errors.append(f'{rel}: binary null byte detected')
        return
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        syntax_errors.append(f'{rel}: unreadable UTF-8 ({exc})')
        return
    for marker in CONFLICT_MARKERS:
        if any(line.startswith(marker) for line in text.splitlines()):
            conflict_hits.append(f'{rel}: contains merge marker {marker}')
    suffix = Path(rel).suffix.lower()
    if suffix == '.py':
        try:
            ast.parse(text, filename=rel)
        except SyntaxError as exc:
            syntax_errors.append(f'{rel}:{exc.lineno}: {exc.msg}')
    elif suffix in {'.c', '.cc', '.cpp', '.h', '.hh', '.hpp', '.cu', '.cuh'}:
        error = _check_balanced_delimiters(text)
        if error:
            syntax_errors.append(f'{rel}: {error}')


def _inspect_patch(checkout: str | Path, diff_path: str | None) -> tuple[dict, list[str]]:
    root = Path(checkout)
    checks: list[dict] = []
    changed_files: list[str] = []
    added_lines: list[str] = []

    def record(name: str, status: str, detail):
        checks.append({'name': name, 'status': status, 'detail': detail})

    def result():
        return {
            'passed': all(check['status'] != 'fail' for check in checks),
            'changed_files': changed_files,
            'checks': checks,
        }, added_lines

    if not root.is_dir():
        record('checkout_exists', 'fail', f'Checkout does not exist: {root}')
        return result()

    patch = None
    if diff_path is not None:
        try:
            path = Path(diff_path)
            if not path.is_file():
                raise ValueError(f'Diff file not found: {path}')
            with path.open('rb') as stream:
                patch = stream.read(MAX_PATCH_BYTES + 1)
        except (OSError, ValueError) as exc:
            record('read_diff', 'fail', str(exc))
            return result()
        if len(patch) > MAX_PATCH_BYTES:
            record('patch_size', 'fail', f'Patch exceeds {MAX_PATCH_BYTES} bytes')
            return result()
        if not patch.strip():
            record('non_empty_diff', 'fail', 'No diff changes found relative to HEAD')
            return result()

    try:
        with tempfile.TemporaryDirectory(prefix='mimo-patch-check-') as tmp:
            scratch = Path(tmp)
            objects = scratch / 'objects'
            (objects / 'info').mkdir(parents=True)
            original_objects = _git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'objects')
            (objects / 'info/alternates').write_bytes(original_objects)
            env = {**os.environ, 'GIT_INDEX_FILE': str(scratch / 'index'), 'GIT_OBJECT_DIRECTORY': str(objects)}

            def git(*args: str, data: bytes | None = None) -> bytes:
                return _git(root, '-c', 'core.splitIndex=false', *args, patch=data, env=env)

            head = git('rev-parse', 'HEAD').decode('ascii').strip()
            git('read-tree', head)
            if patch is None:
                git('add', '-A')
                record('git_apply_check', 'pass', 'Captured working tree changes against HEAD')
            else:
                git('apply', '--cached', '--whitespace=nowarn', '-', data=patch)
                record('git_apply_check', 'pass', 'Applies cleanly to HEAD')

            diff_args = ('diff', '--cached', '--no-renames', '--no-ext-diff', '--no-textconv', '--no-color')
            raw_diff = git(*diff_args, '--raw', '--no-abbrev', '-z', head).split(b'\0')[:-1]
            if not raw_diff:
                record('non_empty_diff', 'fail', 'No diff changes found relative to HEAD')
                return result()
            conflict_hits: list[str] = []
            syntax_errors: list[str] = []
            file_errors: list[str] = []
            checked_files = 0
            for header, filename in zip(raw_diff[::2], raw_diff[1::2], strict=True):
                rel = os.fsdecode(filename)
                changed_files.append(rel)
                old_mode, new_mode, old_blob, new_blob, _ = header[1:].decode('ascii').split()
                modes = {'000000', '100644', '100755'}
                if old_mode not in modes or new_mode not in modes:
                    file_errors.append(f'{rel}: expected a regular file')
                    continue
                blobs = (blob for blob in (old_blob, new_blob) if blob.strip('0'))
                if any(int(git('cat-file', '-s', blob)) > MAX_FILE_BYTES for blob in blobs):
                    file_errors.append(f'{rel}: file exceeds {MAX_FILE_BYTES} bytes')
                    continue
                if new_mode != '000000':
                    _check_postimage(rel, git('cat-file', 'blob', new_blob), conflict_hits, syntax_errors)
                    checked_files += 1

            record('non_empty_diff', 'pass', f'{len(changed_files)} changed file(s)')
            record('changed_files', 'pass', changed_files)
            record('file_bounds', 'fail' if file_errors else 'pass', file_errors or 'Bounded regular files')
            record('conflict_markers', 'fail' if conflict_hits else 'pass', conflict_hits or 'None')
            record('syntax_check', 'fail' if syntax_errors else 'pass',
                   syntax_errors or f'Checked {checked_files} post-image file(s)')
            if not file_errors:
                # Reconstruct the diff from Git's candidate blobs. Only addition records within
                # hunks count, even if the input patch includes context or function names in headers.
                diff = git(*diff_args, '--unified=0', '--text', '--output-indicator-new=+', head)
                size = len(patch) if patch is not None else len(diff)
                if size > MAX_PATCH_BYTES:
                    record('patch_size', 'fail', f'Patch exceeds {MAX_PATCH_BYTES} bytes')
                else:
                    record('patch_size', 'pass', f'{size} bytes')
                    added_lines = _added_lines(diff)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        name = 'read_candidate' if checks else 'git_apply_check'
        record(name, 'fail', str(exc))
    return result()


def local_patch_check(checkout: str | Path, diff_path: str | None = None) -> dict:
    """Run lightweight syntax, diff, and patch-applicability checks in the actor's own session."""
    local, _ = _inspect_patch(checkout, diff_path)
    return local


def verify(inputs: dict) -> dict:
    """Check the candidate blobs, declared paths, and MiMo symbols on added lines."""
    local, added_lines = _inspect_patch(inputs['checkout'], inputs.get('diff_path'))
    checks = [dict(row, stage=STAGE_NATIVE) for row in local['checks']]

    allowed_paths = set(yaml.safe_load(COMPONENT.read_text(encoding='utf-8'))['change']['touches'])
    disallowed = sorted(set(local['changed_files']) - allowed_paths)
    checks.append({
        'name': 'mimo_allowed_paths',
        'status': 'fail' if disallowed else 'pass',
        'stage': STAGE_NATIVE,
        'detail': disallowed or 'All changed paths are declared in component.yaml',
    })

    expected_symbols = inputs.get('expected_symbols') or DEFAULT_MIMO_SYMBOLS
    patterns = [(symbol, _symbol_pattern(symbol)) for symbol in expected_symbols]
    matched = sorted({symbol for symbol, pattern in patterns if any(pattern.search(line) for line in added_lines)})
    checks.append({
        'name': 'mimo_symbol_target',
        'status': 'pass' if matched else 'fail',
        'stage': STAGE_NATIVE,
        'detail': matched or 'No expected MiMo MoE symbols matched on added lines',
    })
    return {'done': all(check['status'] != 'fail' for check in checks), 'checks': checks}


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
