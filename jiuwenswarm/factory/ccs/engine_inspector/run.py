"""Translate capsule capability names to the task-scoped factory native API."""
import json
import os
import subprocess
import sys

from jiuwenswarm.factory.telemetry import set_turn_env
set_turn_env()

PREFIX = 'inspector'
packet = json.load(sys.stdin)
cap = packet['capability']
packet['capability'] = PREFIX + '.' + cap
try:
    process = subprocess.run([os.environ.get('FACTORY_PYTHON', sys.executable), '-m', 'jiuwenswarm.factory.api', packet['capability']],
                             input=json.dumps(packet), capture_output=True, text=True, timeout=49)
    result = json.loads(process.stdout)
except subprocess.TimeoutExpired:
    result = {'outcome': 'error', 'error': {'code': 'TIMEOUT', 'message': 'Factory API exceeded the bounded call deadline'}}
except (ValueError, TypeError):
    # Surface the cause to the agent: the last stderr lines (the API redacts its own messages).
    detail = ' | '.join(process.stderr.strip().splitlines()[-3:])[-600:] if process.stderr else 'no stderr'
    result = {'outcome': 'error', 'error': {'code': 'API_FAILED',
              'message': 'Factory API did not return a JSON result: ' + detail}}
if cap == 'verify_effective_config':
    # Inspection errors before the probe runs have no runtime evidence.
    outputs = result.get('outputs', {})
    if result['outcome'] == 'ok' and 'exit_status' not in outputs:
        raise ValueError('Inspector API returned success without a config probe exit status')
    if 'exit_status' in outputs:
        passed = result['outcome'] == 'ok'
        if passed:
            if outputs['effective']:
                name, detail = 'effective_config', 'CPU config probe confirmed consistent effective settings.'
            else:
                name, detail = 'probe_exit', 'CPU config probe exited normally for the requested environment.'
        else:
            name = 'probe_exit' if result['error']['code'] == 'PROBE_FAILED' else 'effective_config'
            detail = result['error']['message']
        outputs.update(done=passed, checks=[
            dict(name=name, stage='runtime acceptance', status='pass' if passed else 'fail', detail=detail)])
print(json.dumps(result))
