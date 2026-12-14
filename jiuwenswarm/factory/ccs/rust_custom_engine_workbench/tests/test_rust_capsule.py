import json
from pathlib import Path
import subprocess
import sys

import pytest

RUNNER = Path(__file__).resolve().parents[1] / 'run.py'


def invoke(capability, inputs):
    result = subprocess.run(
        [sys.executable, str(RUNNER)], input=json.dumps(dict(capability=capability, inputs=inputs)),
        capture_output=True, text=True, check=True, timeout=20,
    )
    assert len(result.stdout.encode()) <= 8192
    reply = json.loads(result.stdout)
    assert reply['outcome'] == 'ok', reply
    return reply['outputs']


def write(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')


def parity_inputs():
    provenance = dict(reference_sha256='a' * 64, candidate_sha256='b' * 64, fixture_sha256='c' * 64)
    return dict(
        policy=dict(provenance, atol=0.001, rtol=0.01,
                    cases={'prompt': {'tensors': {'logits': [1, 3]}, 'greedy_steps': 2}}),
        evidence=dict(provenance, cases={'prompt': {
            'tensors': {'logits': {'shape': [1, 3], 'reference': [0., -2., 5.],
                                   'candidate': [0.0005, -1.99, 5.04]}},
            'reference_tokens': [4, 3], 'candidate_tokens': [4, 3],
        }}),
    )


def workspace_inputs(root, mode):
    write(root, 'engine/tests/parity.rs',
          '#[test] fn tensor_parity() {}\n#[test] fn greedy_token_parity() {}\n')
    if mode == 'incremental':
        write(root, 'engine/Cargo.toml',
              '[package]\nname = "engine"\nversion = "0.1.0"\n[lib]\ncrate-type = ["staticlib"]\n')
        write(root, 'engine/src/lib.rs', '''
            /* Example with a nested /* comment */ and a stray " quote. */
            #[unsafe(no_mangle)]
            pub extern "C" fn ai4r_kernel() -> i32 {
                match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    let _message = "}";
                    0
                })) {
                    Ok(status) => status,
                    Err(payload) => { std::mem::forget(payload); -1 }
                }
            }
        ''')
        write(root, 'engine/cbindgen.toml', 'language = "C"\n')
        write(root, 'engine/kernel.h', 'int32_t ai4r_kernel(void);\n')
        write(root, 'ggml/dispatch.cpp',
              'const char *gate = std::getenv("AI4R_RUST_ENGINE");\n'
              'if (gate && std::strcmp(gate, "1") == 0) { ai4r_kernel(); }\n')
        config = dict(mode=mode, crate='engine', symbol='ai4r_kernel',
                      header='engine/kernel.h', dispatch='ggml/dispatch.cpp')
        baseline = 'stock'
    else:
        write(root, 'Cargo.toml', '[workspace]\nmembers = ["engine"]\n')
        write(root, 'engine/Cargo.toml', '[package]\nname = "engine"\nversion = "0.1.0"\n')
        write(root, 'engine/src/main.rs', 'fn main() { let _ = std::env::var("AI4R_RUST_ENGINE"); }\n')
        write(root, 'engine/kernels/sum.cu', 'extern "C" __global__ void sum() {}\n')
        write(root, 'engine/kernels/sum.ptx', '.version 9.0\n.target sm_121\n.entry sum() { ret; }\n')
        config = dict(mode=mode, crate='engine', entrypoint='engine/src/main.rs',
                      cuda='engine/kernels/sum.cu', ptx='engine/kernels/sum.ptx', kernel='sum')
        baseline = 'stock_adapter'
    gate = {'env': 'AI4R_RUST_ENGINE', 'unset': baseline, '0': baseline, '1': 'rust', 'invalid': baseline}
    return dict(checkout=str(root), config=config, gate=gate)


@pytest.mark.parametrize('mode', ['incremental', 'greenfield'])
def test_valid_workspaces_and_paired_parity(tmp_path, mode):
    workspace = workspace_inputs(tmp_path, mode)
    assert invoke('preflight', workspace)['done']
    result = invoke('verify', dict(workspace, **parity_inputs()))
    assert result['done'], result


@pytest.mark.parametrize(('name', 'before', 'after'), [
    ('engine/Cargo.toml', 'staticlib', 'rlib'),
    ('engine/Cargo.toml', '["staticlib"]', '["staticlib"]\n[profile.release]\npanic = "abort"'),
    ('engine/src/lib.rs', 'pub extern "C"', 'pub extern "C-unwind"'),
    ('engine/src/lib.rs', 'match std::panic', 'panic!(); match std::panic'),
    ('engine/src/lib.rs', 'std::mem::forget(payload); -1', 'panic!("again")'),
    ('engine/kernel.h', 'ai4r_kernel', 'another_symbol'),
    ('ggml/dispatch.cpp', 'AI4R_RUST_ENGINE', 'WRONG_GATE'),
    ('ggml/dispatch.cpp', 'gate && std::strcmp(gate, "1") == 0', 'gate'),
    ('engine/tests/parity.rs', 'fn greedy_token_parity', 'fn missing_token_check'),
])
def test_rejects_broken_ffi_and_harness(tmp_path, name, before, after):
    workspace = workspace_inputs(tmp_path, 'incremental')
    path = tmp_path / name
    write(tmp_path, name, path.read_text(encoding='utf-8').replace(before, after))
    assert not invoke('preflight', workspace)['done']


def test_rejects_wrong_ptx_target_and_gate(tmp_path):
    workspace = workspace_inputs(tmp_path, 'greenfield')
    workspace['gate']['0'] = 'rust'
    write(tmp_path, workspace['config']['ptx'], '.target sm_90\n.entry sum() { ret; }\n')
    assert [row['status'] for row in invoke('preflight', workspace)['checks']] == ['fail', 'fail']


@pytest.mark.parametrize('change', ['tokens', 'atol', 'rtol', 'nan', 'shape', 'coverage', 'digest'])
def test_rejects_parity_regressions(change):
    inputs = parity_inputs()
    case = inputs['evidence']['cases']['prompt']
    logits = case['tensors']['logits']
    if change == 'tokens':
        case['candidate_tokens'][1] = 2
    elif change == 'atol':
        logits['candidate'][0] = 0.002
    elif change == 'rtol':
        logits['candidate'][2] = 5.06
    elif change == 'nan':
        logits['candidate'][0] = float('nan')
    elif change == 'shape':
        logits['shape'] = [3, 1]
    elif change == 'coverage':
        del case['tensors']['logits']
    else:
        inputs['evidence']['reference_sha256'] = 'f' * 64
    assert not invoke('check_parity', inputs)['done']
