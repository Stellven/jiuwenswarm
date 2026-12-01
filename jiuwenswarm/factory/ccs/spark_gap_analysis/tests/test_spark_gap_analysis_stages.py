"""Exercise verifier stage credit through the native JSON entry point."""
import json
from pathlib import Path
import subprocess
import sys

from test_analysis import tiny_abba


def invoke(capability, inputs):
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'run.py')],
                          input=json.dumps(dict(capability=capability, inputs=inputs)),
                          text=True, capture_output=True, check=True)
    reply = json.loads(proc.stdout)
    assert reply['outcome'] == 'ok', reply
    return reply['outputs']


def test_recomputed_report():
    evidence = tiny_abba()
    evidence['mode'] = 'p1-reconnaissance'
    inputs = dict(evidence=evidence)
    report = invoke('analyze', inputs)['analysis']
    for candidate, matches in [(report, True), (dict(report, schema='changed'), False)]:
        outputs = invoke('verify', dict(inputs, analysis=candidate))
        assert outputs['done'] is matches
        assert outputs['verification']['done'] is matches
        row, = outputs['checks']
        assert row['stage'] == 'native CC execution'
        assert row['status'] == ('pass' if matches else 'fail')
        assert row['name'] and row['detail']
