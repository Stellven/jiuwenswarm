"""Verify recomputation and native stage reporting through the capsule entry point."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest


CAPSULE = Path(__file__).resolve().parents[1]


def call(bundle, capability, inputs):
    process = subprocess.run([sys.executable, str(bundle / 'run.py')], check=True, capture_output=True, text=True,
                             input=json.dumps(dict(capability=capability, inputs=inputs)))
    return json.loads(process.stdout)


@pytest.fixture(params=['inventory', 'profile'])
def subject(request, tmp_path):
    capability = request.param
    path = tmp_path / 'subject'
    if capability == 'inventory':
        path.write_text('t layers.0.ffn.experts.0.w1.weight IQ2_XXS 0 0 66 256\n')
        port = 'pack_index'
    else:
        path.write_text(json.dumps(dict(schema='quant-kernel-spans/1', aligned_clock=True, engine='Strata',
            capture_id='fixture', engine_sha256='1' * 64, model_receipt_sha256='2' * 64, raw_trace_sha256='3' * 64,
            clock_receipt_sha256='4' * 64, windows=[dict(phase='ttft', start_ns=1, end_ns=12)], spans=[])))
        port = 'trace'
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    # Give the fixture its own source-map pin. The released map pins a specific production index.
    for name in ('run.py', 'quant_kernel_profile.py'):
        (tmp_path / name).write_bytes((CAPSULE / name).read_bytes())
    source_map = json.loads((CAPSULE / 'SOURCES.json').read_bytes())
    source_map['pack_index_sha256'] = sha
    (tmp_path / 'SOURCES.json').write_text(json.dumps(source_map))
    return capability, {port: dict(path=str(path), sha256=sha)}


@pytest.mark.parametrize('matches', [True, False])
def test_native_stage_requires_an_exact_recomputed_report(tmp_path, subject, matches):
    capability, inputs = subject
    report = call(tmp_path, capability, inputs)['outputs']['report']
    if not matches:
        report['rows'] = []
    result = call(tmp_path, 'verify_' + capability, dict(inputs, report=report))
    assert result['outcome'] == 'ok'
    outputs = result['outputs']
    assert outputs['verified'] is matches
    assert outputs['done'] is matches
    row, = outputs['checks']
    assert row['stage'] == 'native CC execution'
    assert row['status'] == ('pass' if matches else 'fail')
    assert row['name'] and row['detail']


def test_changed_input_bytes_prevent_verification(tmp_path, subject):
    capability, inputs = subject
    report = call(tmp_path, capability, inputs)['outputs']['report']
    (tmp_path / 'subject').write_bytes(b'changed')
    response = call(tmp_path, 'verify_' + capability, dict(inputs, report=report))
    assert response['outcome'] == 'error' and 'digest' in response['error']['message']
