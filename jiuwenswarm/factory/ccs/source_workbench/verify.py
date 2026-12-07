"""Validate the proposed post-images against the task-owned checkout in a private index."""
import json
import os
import sys

from jiuwenswarm.factory.source_workbench import Workbench
from jiuwenswarm.factory.store import FactoryError, Store


def verify(workbench, inputs):
    receipt = workbench.verify_change(inputs)
    detail = f"{receipt['file_count']} source files against {receipt['base_commit']}: {receipt['paths']}"
    return detail, receipt


if __name__ == '__main__':
    row = dict(name='owned_change', stage='native CC execution')
    receipt = None
    try:
        inputs = json.load(sys.stdin)['inputs']
        task = os.environ['FACTORY_TASK_ID']
        with Store(os.environ['FACTORY_HOME']) as store:
            wb = Workbench(store.scoped(task), task, checkout=inputs.get('checkout'))
            detail, receipt = verify(wb, inputs)
        row.update(status='pass', detail=detail)
    except (KeyError, OSError, ValueError, FactoryError) as exc:
        row.update(status='fail', detail=str(exc))
        if isinstance(exc, FileNotFoundError) and exc.filename == 'git':
            row['missing_tool'] = 'git'
    print(json.dumps(dict(outcome='ok', outputs=dict(done=row['status'] == 'pass', checks=[row], receipt=receipt))))
