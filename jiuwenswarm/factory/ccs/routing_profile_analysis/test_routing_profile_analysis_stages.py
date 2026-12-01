"""Exercise verifier stage credit through the native JSON entry point."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

import test_copy_timing as timing
import test_residency_counterfactual as residency
import test_routing_profile as profile
import test_routing_transfer as transfer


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


@pytest.mark.parametrize('producer,verifier', [
    ('analyze', 'verify'), ('compare', 'verify_transfer'),
    ('time_copies', 'verify_copy_timing'), ('estimate_residency', 'verify_residency'),
])
def test_recomputed_report(tmp_path, producer, verifier):
    if verifier == 'verify':
        case = profile.RoutingProfileTest()
        case.setUp()
        try:
            names = ('before', 'after', 'tensor_index')
            inputs = {n: pin(tmp_path, n, case.request[n].read_bytes()) for n in names}
            inputs['configuration'] = {n: case.request[n] for n in ('layers', 'experts_per_layer', 'top_k')}
        finally:
            case.doCleanups()
    elif verifier == 'verify_transfer':
        inputs = dict(trace=pin(tmp_path, 'trace', b''), ranks=pin(tmp_path, 'ranks', transfer.RANKS))
    elif verifier == 'verify_copy_timing':
        case = timing.CopyTimingTest()
        case.setUp()
        inputs = {n: pin(tmp_path, n, getattr(case, n)) for n in ('transfer', 'replay', 'request', 'activation', 'baseline')}
    else:
        case = residency.ResidencyCounterfactualTest()
        case.setUp()
        trace = pin(tmp_path, 'trace', b'\n'.join(json.dumps(row).encode() for row in case.trace))
        index = pin(tmp_path, 'index', case.index.encode())
        case.ranks['sha256']['tensor_index'] = index['sha256']
        ranks = pin(tmp_path, 'ranks', case.ranks)
        case.transfer['sha256'].update(trace=trace['sha256'], ranks=ranks['sha256'])
        recorded = pin(tmp_path, 'transfer', case.transfer)
        case.timing['sha256']['transfer'] = recorded['sha256']
        inputs = dict(trace=trace, tensor_index=index, ranks=ranks, transfer=recorded,
                      timing=pin(tmp_path, 'timing', case.timing))
    report = invoke(producer, inputs)['report']
    for candidate, matches in [(report, True), (dict(report, schema='changed'), False)]:
        outputs = invoke(verifier, dict(inputs, report=candidate))
        assert outputs['done'] is matches
        assert outputs['verified'] is matches
        row, = outputs['checks']
        assert row['stage'] == 'native CC execution'
        assert row['status'] == ('pass' if matches else 'fail')
        assert row['name'] and row['detail']
