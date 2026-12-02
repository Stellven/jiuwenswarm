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
        subpath = store.scoped(task).get_task(task)['source']['subpath']
    source = Inspector(home).inspect(dict(source='owned', subpath=subpath), dict(resources={
        'owned': dict(kind='workspace', path=str(home / 'agent-workspace'))}))['source']
    if source['commit'] != inputs['expected_commit'] or source['commit'] != inputs['commit'] or source['dirty']:
        raise ValueError(f'Expected a clean checkout at the cited and pinned commit, found {source}')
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
