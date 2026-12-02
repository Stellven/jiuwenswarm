"""Translate capsule capability names to the task-scoped factory native API."""
import json
import os
import subprocess
import sys

from jiuwenswarm.factory.telemetry import set_turn_env
set_turn_env()

PREFIX = 'scheduler'
packet = json.load(sys.stdin)
cap = packet['capability']
if cap == 'end_run' or (cap == 'replan' and 'plan_patch' in packet['inputs']):
    from jiuwenswarm.factory.scheduler_actions import scheduler_capsule_action
    from jiuwenswarm.factory.store import FactoryError
    try:
        result = scheduler_capsule_action(os.environ['FACTORY_HOME'], os.environ['FACTORY_TASK_ID'],
                                          cap, packet['inputs'], os.environ.get('FACTORY_SCHEDULER_TURN'))
        print(json.dumps(dict(outcome='ok', outputs=dict(result=result))))
    except (ValueError, FactoryError) as exc:
        print(json.dumps(dict(outcome='error', error=dict(code='INVALID_INPUT', message=str(exc)))))
    sys.exit()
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
if PREFIX == 'lab' and result.get('error', {}).get('code') == 'INVALID_INPUT':
    # F06 installs lab.* dispatch. Until then the evidence API rejects it.
    result = {'outcome': 'error', 'error': {'code': 'NOT_IMPLEMENTED', 'message': 'Lab API is not installed'}}
if result.get('outcome') == 'ok':
    outputs = result['outputs']
    if PREFIX == 'evidence' and cap in {'read', 'publish'}:
        result['outputs'] = {'record': outputs}
    elif PREFIX in {'builder', 'lab'}:
        if cap == 'submit':
            result['outputs'] = {k: outputs[k] for k in ('attempt_id', 'state', 'jobq_id')}
print(json.dumps(result))
