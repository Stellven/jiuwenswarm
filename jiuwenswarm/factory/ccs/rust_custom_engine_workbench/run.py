"""Static Rust workspace checks and numerical comparison of pinned test vectors."""

import math
from pathlib import Path, PurePosixPath
import re
import tomllib
import json
import sys



class ValidationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def run_checks(*checks):
    findings = []
    for check, inputs in checks:
        try:
            detail = check(inputs)
        except (ValueError, TypeError, KeyError, OSError, OverflowError) as error:
            status = 'fail'
            # Expected validation errors are fixed messages. Do not echo paths,
            # payloads, source text, or subprocess output into agent receipts.
            detail = error.args[0] if isinstance(error, ValidationError) else 'Invalid or unreadable evidence'
        else:
            status = 'pass'
        findings.append(dict(name=check.__name__, status=status, stage='native CC execution', detail=detail))
    return dict(done=all(row['status'] == 'pass' for row in findings), checks=findings)


def main():
    try:
        packet = json.loads(sys.stdin.buffer.read(32 * 1024 * 1024 + 1))
        outputs = TOOLS[packet['capability']](packet['inputs'])
    except (ValueError, TypeError, KeyError):
        reply = dict(outcome='error', error=dict(code='INVALID_INPUT', message='Invalid capability request'))
    else:
        reply = dict(outcome='ok', outputs=outputs)
    print(json.dumps(reply, allow_nan=False))


def check_gate(gate, name, enabled, baseline):
    require(gate['env'] == name and gate['unset'] == baseline and gate['0'] == baseline
            and gate['1'] == enabled and gate['invalid'] == baseline,
            'Gate must enable only for 1 and select the baseline on unset, 0, and invalid values')


GATE = 'AI4R_RUST_ENGINE'
IDENT = r'[A-Za-z_][A-Za-z0-9_]*'
SHA256 = r'[0-9a-f]{64}'
# This bounded source check targets the documented wrapper shape, not arbitrary Rust syntax.
TOKENS = re.compile(r'//[^\n]*|/\*|\*/|(?:br|cr|r)(?P<hashes>\#*)".*?"(?P=hashes)'
                    r'|(?:b|c)?"(?:\\.|[^"\\])*"|(?:b)?\'(?:\\.|[^\'\\\n])\'', re.DOTALL)


def strip_comments(source, *, keep_strings=False):
    """Keep structure while masking comments, including nested Rust block comments."""
    clean = []
    cursor = 0
    while match := TOKENS.search(source, cursor):
        clean.append(source[cursor:match.start()])
        token = match[0]
        cursor = match.end()
        if token == '/*':
            depth = 1
            for delimiter in re.compile(r'/\*|\*/').finditer(source, cursor):
                depth += 1 if delimiter[0] == '/*' else -1
                if depth == 0:
                    cursor = delimiter.end()
                    break
            require(depth == 0, 'Unclosed block comment in inspected source')
        elif not token.startswith('//') and keep_strings:
            clean.append(token)
            continue
        clean.append(' ' * (cursor - match.start()))
    return ''.join(clean) + source[cursor:]


def read_workspace_file(root, relative):
    name = PurePosixPath(relative)
    require(not name.is_absolute() and '..' not in name.parts and bool(name.parts),
            'Expected a workspace-relative file')
    path = root.joinpath(*name.parts)
    require(path.is_file() and path.resolve(strict=True).is_relative_to(root),
            'Required workspace file is missing or resolves outside checkout')
    with path.open('rb') as source:
        data = source.read(1024 * 1024 + 1)
    require(0 < len(data) <= 1024 * 1024, 'Expected a nonempty workspace file up to 1 MiB')
    return data.decode('utf-8')


def workspace(inputs):
    root = Path(inputs['checkout']).resolve(strict=True)
    config = inputs['config']
    mode = config['mode']
    require(mode in ('incremental', 'greenfield'), 'Choose incremental or greenfield mode')
    manifest_dir = PurePosixPath(config['crate'])

    def read(path):
        return read_workspace_file(root, str(path))

    def crate_read(path):
        return read(manifest_dir / path)

    manifest = tomllib.loads(crate_read('Cargo.toml'))
    package = manifest['package']
    require(isinstance(package['name'], str) and package['name'], 'Cargo package must have a name')
    parity = strip_comments(crate_read('tests/parity.rs'))
    for name in ('tensor_parity', 'greedy_token_parity'):
        require(re.search(r'#\s*\[\s*test\s*\]\s*fn\s+' + name + r'\s*\(', parity),
                'Cargo integration harness must declare tensor_parity and greedy_token_parity tests')
    if mode == 'incremental':
        check_incremental(config, manifest, crate_read, read)
        if manifest_dir != PurePosixPath('.') and (root / 'Cargo.toml').exists():
            check_unwind_profiles(tomllib.loads(read('Cargo.toml')))
    else:
        check_greenfield(config, manifest_dir, manifest, read)
    return f'{mode} workspace, sources and parity test entry points checked'


def check_unwind_profiles(manifest):
    require(all(profile.get('panic') != 'abort' for profile in manifest.get('profile', {}).values()),
            'The FFI boundary requires an unwind-enabled Cargo profile')


def check_incremental(config, manifest, crate_read, read):
    lib = manifest['lib']
    require(isinstance(lib['crate-type'], list) and 'staticlib' in lib['crate-type'],
            'Cargo library must include staticlib in crate-type')
    check_unwind_profiles(manifest)
    symbol = config['symbol']
    require(re.fullmatch(IDENT, symbol), 'Expected a plain C ABI symbol')
    source = crate_read(lib.get('path', 'src/lib.rs'))
    # Use both views to recognize the ABI literal and reject an export inside a string.
    clean = strip_comments(source)
    with_literals = strip_comments(source, keep_strings=True)
    export = (r'#\s*\[\s*(?:no_mangle|unsafe\s*\(\s*no_mangle\s*\))\s*\]\s*'
              r'pub\s+(?:unsafe\s+)?extern\s+"C"\s+fn\s+' + symbol + r'\s*\(')
    declaration = next((match for match in re.finditer(export, with_literals)
                        if clean[match.start()] == '#'), None)
    require(declaration is not None, 'Expected a public unmangled extern "C" function definition')
    signature = re.match(r'[^{}]*\)\s*->\s*i32\s*\{', clean[declaration.end():])
    require(signature is not None, 'Export must return an i32 status')
    body = clean[declaration.end() + signature.end():]
    wrapper = re.match(r'\s*match\s+std::panic::catch_unwind\s*\(\s*'
                       r'std::panic::AssertUnwindSafe\s*\(\s*\|\|\s*\{', body)
    require(wrapper is not None, 'FFI body must enter the unwind boundary before doing work')
    depth = 1
    for brace in re.finditer(r'[{}]', body[wrapper.end():]):
        depth += 1 if brace[0] == '{' else -1
        if depth == 0:
            break
    require(depth == 0 and re.match(
        r'\s*\)\s*\)\s*\{\s*Ok\(status\)\s*=>\s*status\s*,\s*'
        r'Err\(payload\)\s*=>\s*\{\s*std::mem::forget\(payload\);\s*-1\s*\}\s*,?\s*\}\s*\}',
        body[wrapper.end() + brace.end():],
    ), 'FFI must return a stable status on panic, with no work outside the unwind guard')

    tomllib.loads(crate_read('cbindgen.toml'))
    header = strip_comments(read(config['header']))
    require(re.search(r'\bint32_t\s+' + symbol + r'\s*\([^;{}]*\)\s*;', header),
            'Generated header must declare the same i32 status export')
    hook = read(config['dispatch'])
    dispatch_code = strip_comments(hook)
    dispatch_literals = strip_comments(hook, keep_strings=True)
    gate_read = rf'\b(\w+)\s*=\s*(?:std::)?getenv\s*\(\s*"{GATE}"\s*\)\s*;'
    exact_opt_in = (
        gate_read + r'[^{}]*?\b\1\s*(?:!=\s*(?:nullptr|NULL)\s*)?&&\s*'
        r'(?:std::)?strcmp\s*\(\s*\1\s*,\s*"1"\s*\)\s*==\s*0\b'
    )
    require(re.search(r'\b' + symbol + r'\s*\(', dispatch_code)
            and re.search(exact_opt_in, dispatch_literals),
            'ggml dispatch source must call the export and enable it only for literal "1"')


def check_greenfield(config, crate, manifest, read):
    workspace_manifest = tomllib.loads(read('Cargo.toml'))
    members = workspace_manifest['workspace'].get('members', [])
    require(crate == PurePosixPath('.') or any(crate.match(member) for member in members),
            'Engine crate must be a member of the root Cargo workspace')
    require(not any(crate.match(pattern) for pattern in workspace_manifest['workspace'].get('exclude', [])),
            'Engine crate is excluded from the root Cargo workspace')
    entrypoint = PurePosixPath(config['entrypoint'])
    binaries = {crate / 'src/main.rs'} if manifest['package'].get('autobins', True) else set()
    binaries.update(crate / target['path'] for target in manifest.get('bin', []) if 'path' in target)
    require(entrypoint in binaries, 'Opt-out must be checked in a Cargo binary entry point')
    source = strip_comments(read(config['entrypoint']), keep_strings=True)
    require(re.search(r'\bstd::env::(?:var|var_os)\s*\(\s*"' + GATE + r'"\s*\)', source),
            'Rust entry point must read the opt-out gate')
    require(PurePosixPath(config['cuda']).suffix == '.cu'
            and PurePosixPath(config['ptx']).suffix == '.ptx', 'Expected CUDA and PTX sources')
    cuda = strip_comments(read(config['cuda']))
    ptx = strip_comments(read(config['ptx']))
    kernel = config['kernel']
    require(re.fullmatch(IDENT, kernel) and
            re.search(r'\b__global__\b[^;{}]*\b' + kernel + r'\s*\(', cuda)
            and re.search(r'\.entry\s+' + kernel + r'\s*\(', ptx)
            and re.search(r'(?m)^\s*\.target\s+sm_121\b', ptx),
            'CUDA and SM121 PTX must declare the selected kernel')


def gate_selection(inputs):
    mode = inputs['config']['mode']
    require(mode in ('incremental', 'greenfield'), 'Choose incremental or greenfield mode')
    check_gate(inputs['gate'], GATE, 'rust', 'stock' if mode == 'incremental' else 'stock_adapter')
    return 'Gate selections match the Rust and stock routes'


def tensor_size(shape):
    require(isinstance(shape, list) and len(shape) <= 8
            and all(type(dim) is int and 0 < dim <= 65536 for dim in shape),
            'Expected a valid scalar or tensor shape')
    size = math.prod(shape)
    require(size <= 65536, 'Each tensor sample is limited to 65536 values')
    return size


def finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def parity(inputs):
    policy = inputs['policy']
    atol, rtol = policy['atol'], policy['rtol']
    require(all(finite_number(value) and value >= 0 for value in (atol, rtol)), 'Invalid atol or rtol')
    for key in ('reference_sha256', 'candidate_sha256', 'fixture_sha256'):
        require(re.fullmatch(SHA256, policy[key]) and inputs['evidence'][key] == policy[key],
                'Evidence must match pinned stock, candidate and fixture digests')
    require(policy['reference_sha256'] != policy['candidate_sha256'], 'Candidate must differ from stock')
    expected, observed = policy['cases'], inputs['evidence']['cases']
    require(isinstance(expected, dict) and isinstance(observed, dict) and 0 < len(expected) <= 64
            and expected.keys() == observed.keys(), 'Evidence must cover the pinned parity cases')
    elements = 0
    for case_no, name in enumerate(sorted(expected), 1):
        contract, case = expected[name], observed[name]
        shapes, tensors = contract['tensors'], case['tensors']
        require(isinstance(shapes, dict) and isinstance(tensors, dict) and 0 < len(shapes) <= 64
                and shapes.keys() == tensors.keys(), f'Tensor coverage differs in case {case_no}')
        for tensor_no, key in enumerate(sorted(shapes), 1):
            tensor = tensors[key]
            size = tensor_size(shapes[key])
            elements += size
            require(elements <= 262144, 'Parity evidence exceeds the total tensor sample budget')
            require(tensor_size(tensor['shape']) == size and tensor['shape'] == shapes[key],
                    f'Tensor shape differs in case {case_no}, tensor {tensor_no}')
            reference, candidate = tensor['reference'], tensor['candidate']
            require(all(isinstance(values, list) and len(values) == size for values in (reference, candidate)),
                    f'Tensor length differs in case {case_no}, tensor {tensor_no}')
            for index, (ref, actual) in enumerate(zip(reference, candidate)):
                require(finite_number(ref) and finite_number(actual),
                        f'Non-finite value in case {case_no}, tensor {tensor_no}, element {index}')
                limit = atol + rtol * abs(ref)
                require(math.isfinite(limit) and abs(actual - ref) <= limit,
                        f'Tolerance exceeded in case {case_no}, tensor {tensor_no}, element {index}')
        count, stock, rust = contract['greedy_steps'], case['reference_tokens'], case['candidate_tokens']
        require(type(count) is int and 0 < count <= 4096 and all(
            isinstance(tokens, list) and len(tokens) == count
            and all(type(token) is int and token >= 0 for token in tokens)
            for tokens in (stock, rust)
        ) and stock == rust, f'Greedy token parity failed in case {case_no}')
    return f'{len(expected)} cases checked, including {elements} tensor values and exact greedy tokens'


TOOLS = {
    'preflight': lambda inputs: run_checks((workspace, inputs), (gate_selection, inputs)),
    'check_parity': lambda inputs: run_checks((parity, inputs)),
    'verify': lambda inputs: run_checks((workspace, inputs), (gate_selection, inputs), (parity, inputs)),
}


if __name__ == '__main__':
    main()
