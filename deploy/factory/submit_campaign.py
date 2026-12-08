"""Submit a TaskInput to the managed Factory Studio. Uses its existing access-controlled Unix socket."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time

from jiuwenswarm.gateway.channel_manager.web.production_studio import settings
from jiuwenswarm.factory.planner_versions import BUILTIN


def request(socket, path, payload=None):
    command = ['curl', '--silent', '--show-error', '--fail-with-body', '--max-time', '180',
               '--unix-socket', socket, 'http://localhost/api/factory/' + path]
    if payload is not None:
        command.extend(['--header', 'Origin: http://localhost',
                        '--header', 'Content-Type: application/json', '--data-binary', '@-'])
    result = subprocess.run(command, input=json.dumps(payload) if payload is not None else None,
                            text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError((result.stdout or result.stderr).strip()[:500])
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--task-input', type=Path, help='intent.contract/2 YAML file')
    source.add_argument('--intent-run-id', help='Completed intent run on the production Studio')
    parser.add_argument('--start', action='store_true', help='Start the controller after creating the live handoff')
    args = parser.parse_args()
    config = settings()
    if config is None:
        parser.error('Production Studio is not configured on this host')
    socket = config['socket']
    payload = ({'contract_yaml': args.task_input.read_text(encoding='utf-8')} if args.task_input
               else {'intent_run_id': args.intent_run_id})
    opened = request(socket, 'planner/runs', payload)
    plan_id = opened['id']
    version = opened.get('compiler_version', '')
    print(json.dumps(opened), flush=True)
    if version != BUILTIN and not (isinstance(version, str) and re.fullmatch('[a-f0-9]{64}', version)):
        raise RuntimeError(f'{plan_id} has an invalid compiler pin')
    while True:
        status = request(socket, 'planner/runs/' + plan_id)['status']
        if status['state'] == 'succeeded':
            break
        if status['state'] not in ('pending', 'running'):
            raise RuntimeError(f"{plan_id}: {status['state']} {status.get('error') or ''}")
        time.sleep(3)
    handoff = request(socket, 'scheduler/init', {'plan_id': plan_id, 'mode': 'live'})
    run_id = handoff['run_id']
    print(json.dumps({'plan_id': plan_id, 'run_id': run_id, 'compiler_version': version}), flush=True)
    if args.start:
        print(json.dumps(request(socket, f'scheduler/runs/{run_id}/start', {})))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
