"""Exercise verifier stage credit through the native JSON entry point."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

import test_calibration_intervals as cal
import test_fault_io as fault


def invoke(capability, inputs):
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / 'run.py')],
                          input=json.dumps(dict(capability=capability, inputs=inputs)),
                          text=True, capture_output=True, check=True)
    reply = json.loads(proc.stdout)
    assert reply['outcome'] == 'ok', reply
    return reply['outputs']


def pin(root, name, data):
    if not isinstance(data, bytes):
        data = json.dumps(data).encode()
    path = root / name
    path.write_bytes(data)
    return dict(path=str(path), sha256=hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize('producer,verifier', [('analyze', 'verify'), ('analyze_calibration', 'verify_calibration')])
def test_recomputed_report(tmp_path, producer, verifier):
    if verifier == 'verify':
        case = fault.FaultIOTest()
        case.setUp()
        counters = pin(tmp_path, 'counters', case.counters)
        inputs = dict(counters=counters, request=pin(tmp_path, 'request',
                      dict(case.request, resource_windows_sha256=counters['sha256'])))
    else:
        samples = [cal.sample(0, 100, 2), cal.sample(30, 200, 3)]
        trace = b'\n'.join(json.dumps(row).encode() for row in samples)
        log = b'slot print_timing: id  0 | task 1 | n_gen = 100, tg = 2 t/s\n' \
              b'slot print_timing: id  0 | task 1 | n_gen = 200, tg = 3 t/s'
        inputs = dict(trace=pin(tmp_path, 'trace', trace), engine_log=pin(tmp_path, 'engine_log', log))
    report = invoke(producer, inputs)['report']
    for candidate, matches in [(report, True), (dict(report, schema='changed'), False)]:
        outputs = invoke(verifier, dict(inputs, report=candidate))
        assert outputs['done'] is matches
        assert outputs['verified'] is matches
        row, = outputs['checks']
        assert row['stage'] == 'native CC execution'
        assert row['status'] == ('pass' if matches else 'fail')
        assert row['name'] and row['detail']
