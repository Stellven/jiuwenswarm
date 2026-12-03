"""Translate lab manager capability names to the task-scoped factory native API."""
import json
import os
import subprocess
import sys

from jiuwenswarm.factory.telemetry import set_turn_env
set_turn_env()

packet = json.load(sys.stdin)
packet['capability'] = 'lab_manager.' + packet['capability']
try:
    process = subprocess.run([os.environ.get('FACTORY_PYTHON', sys.executable), '-m', 'jiuwenswarm.factory.api', packet['capability']],
                             input=json.dumps(packet), capture_output=True, text=True, timeout=49)
    result = json.loads(process.stdout)
except subprocess.TimeoutExpired:
    message = 'Factory API exceeded the bounded call deadline'
    if packet['capability'] == 'lab_manager.send':
        message += ('. Publication is unconfirmed. Retry send with the same package_id, idem_key and wait_for_report '
                    'to resume transfer or recover the posted request.')
        inputs = packet.get('inputs') or {}
        task_id, package_id, idem_key = os.getenv('FACTORY_TASK_ID'), inputs.get('package_id'), inputs.get('idem_key')
        if all(isinstance(value, str) and value for value in (task_id, package_id, idem_key)):
            from jiuwenswarm.factory.lab_mailbox import request_id_for
            message += f' Request ID {request_id_for(task_id, package_id, idem_key)}.'
    result = {'outcome': 'error', 'error': {'code': 'TIMEOUT', 'message': message}}
except (ValueError, TypeError):
    detail = ' | '.join(process.stderr.strip().splitlines()[-3:])[-600:] if process.stderr else 'no stderr'
    result = {'outcome': 'error', 'error': {'code': 'API_FAILED', 'message': 'Factory API did not return a JSON result: ' + detail}}
if result.get('outcome') == 'ok':
    result['outputs'] = {'result': result['outputs']}
print(json.dumps(result))
