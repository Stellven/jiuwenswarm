"""Exercise verifier stage credit through the native JSON entry point."""
import json
from pathlib import Path
import subprocess
import sys

from prefetch import CAP, GATE, digest
from test_prefetch import GOOD


def invoke(capability, inputs):
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / 'run.py')],
                          input=json.dumps(dict(capability=capability, inputs=inputs)),
                          text=True, capture_output=True, check=True)
    reply = json.loads(proc.stdout)
    assert reply['outcome'] == 'ok', reply
    return reply['outputs']


def test_recomputed_report(tmp_path):
    arms = {}
    for role in ('stock', 'off', 'on'):
        log = 'CUDA0 MoE cache size = 30000 MiB for 70000 MiB of host experts, 0% of the misses on the CPU'
        if role == 'on':
            log += '\n' + GOOD
        refs = {key: dict(artifact_id=key, sha256='a' * 64) for key in ('start', 'stop', 'scope', 'log', 'probe')}
        refs['log']['sha256'] = digest(log.encode())
        start = dict(command=['server', '--moe-cache-mib', '30720', '--moe-cache-cpu-share', '0'],
                     launch_environment={GATE: '1'} if role == 'on' else {}, binary_sha256='a' * 64, unit=role)
        arms[role] = dict(start=start, stop=dict(start, returncode=0, reason='', scope_verified=True,
                          min_mem_available_bytes=9 * 1024**3, memory_events={}),
                          scope=dict(actual=CAP), stderr=log, references=refs,
                          probe=dict(greedy_hashes={k: ['b' * 64, 'c' * 64] for k in ('512', '2048')}))
    evidence = tmp_path / 'evidence'
    evidence.write_text(json.dumps(dict(schema='spark-native-prefetch-evidence/1', arms=arms)))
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
