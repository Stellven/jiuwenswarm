"""Measure HEAD and cleanliness with the inspector's workspace boundary."""
import json
import os
from pathlib import Path
import sys

from jiuwenswarm.factory.inspector import InspectionError, Inspector
from jiuwenswarm.factory.store import FactoryError, Store


def verify(inputs):
    home = Path(os.environ['FACTORY_HOME'])
    task = os.environ['FACTORY_TASK_ID']
    with Store(home) as store:
        owned = store.scoped(task).get_task(task)['source']
    task_pin = owned.get('pre_integration_commit')
    checker_pin = inputs.get('expected_commit')
    expected = task_pin or checker_pin
    if not expected:
        raise ValueError('Source verification requires expected_commit or a task source pre_integration_commit')
    if checker_pin and checker_pin != expected:
        raise ValueError('expected_commit differs from the task source pre_integration_commit')
    source = Inspector(home).inspect(dict(source='owned', subpath=owned['subpath']), dict(resources={
        'owned': dict(kind='workspace', path=str(home / 'agent-workspace'))}))['source']
    if source['commit'] != expected or source['dirty']:
        raise ValueError(f'Expected clean HEAD at {expected}, found HEAD {source["commit"]} (dirty={source["dirty"]})')
    for port in ('commit', 'observed_commit'):
        if port in inputs and inputs[port] != source['commit']:
            raise ValueError(f'{port} differs from freshly inspected HEAD {source["commit"]}')
    return f'Clean owned checkout at {source["commit"]}'


if __name__ == '__main__':
    row = dict(name='source_pin', stage='native CC execution')
    try:
        row.update(status='pass', detail=verify(json.load(sys.stdin)['inputs']))
    except (KeyError, OSError, ValueError, FactoryError) as exc:
        if isinstance(exc, InspectionError) and exc.code == 'TIMEOUT':
            print(json.dumps(dict(outcome='error', error=dict(code=exc.code, message=str(exc)))))
            sys.exit(0)
        row.update(status='fail', detail=str(exc))
        if isinstance(exc, FileNotFoundError) and exc.filename == 'git':
            row['missing_tool'] = 'git'
    print(json.dumps(dict(outcome='ok', outputs=dict(done=row['status'] == 'pass', checks=[row]))))
