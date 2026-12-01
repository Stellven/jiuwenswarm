"""Exercise verifier stage credit through the native JSON entry point."""
import json
from pathlib import Path
import subprocess
import sys

from test_cache_size_pareto import launch, packet


def invoke(capability, inputs):
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / 'run.py')],
                          input=json.dumps(dict(capability=capability, inputs=inputs)),
                          text=True, capture_output=True, check=True)
    reply = json.loads(proc.stdout)
    assert reply['outcome'] == 'ok', reply
    return reply['outputs']


def test_recomputed_report(tmp_path):
    row = launch('stock', 30720, 'equivalent-stock', {512: (10, 9), 2048: (30, 8)})
    evidence = tmp_path / 'evidence'
    evidence.write_text(json.dumps(packet(row)))
    inputs = dict(evidence=dict(uri=evidence.as_uri()))
    report = invoke('analyze', inputs)['report']
    for candidate, matches in [(report, True), (dict(report, schema='changed'), False)]:
        outputs = invoke('verify', dict(inputs, report=candidate))
        assert outputs['done'] is matches
        assert outputs['verification']['done'] is matches
        row, = outputs['checks']
        assert row['stage'] == 'native CC execution'
        assert row['status'] == ('pass' if matches else 'fail')
        assert row['name'] and row['detail']
