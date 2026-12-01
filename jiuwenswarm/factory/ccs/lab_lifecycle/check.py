"""Match the result to the attempt, terminal evaluation and retained evidence of this task."""
import json
import sys
import os
from pathlib import Path
from jiuwenswarm.factory.store import Store, FactoryError, NotFound


RULES = {'recover': 'owned_attempt_result', 'status': 'owned_attempt_result'}


def reconstruct(operation, source, product, store, task):
    attempt_id = source['attempt_id']
    attempt = store.read(task, attempt_id)
    state = attempt['state']
    if attempt['kind'] != 'lab':
        raise ValueError('expected a lab attempt')
    if attempt['request']['adapter'] != 'strata-v1':
        raise ValueError('lifecycle requires a Strata attempt')
    if operation == 'recover' and state not in {'failed', 'succeeded', 'cancelled'}:
        raise ValueError('active attempt cannot substantiate recovery')
    refs = attempt['result_refs']
    for ref in refs:
        store.read(task, ref)
    evaluation = None
    if state in {'succeeded', 'failed'} or attempt_id + ':evaluation' in refs:
        evaluation = store.read(task, attempt_id + ':evaluation')
        if 'acceptance' in evaluation['inputs']:
            evaluation['acceptance'] = evaluation['inputs']['acceptance']
    outcome = evaluation['execution_outcome'] if evaluation else ('cancelled' if state == 'cancelled' else 'upload_pending')
    result = dict(attempt_id=attempt_id, state=state, evaluation=evaluation, execution_outcome=outcome,
                  result_refs=refs if state == 'succeeded' else [], evidence_refs=refs)
    return {'analysis': result}


def check(inputs):
    row = dict(name='check_inputs', stage='native CC execution')
    try:
        operation = inputs['operation']
        if operation not in RULES:
            raise ValueError(f'unsupported product operation {operation!r}')
        row['name'] = RULES[operation]
        source, product = inputs['source'], inputs['product']
        if not isinstance(source, dict) or not isinstance(product, dict):
            raise ValueError('source and product must be objects')

        home = Path(os.environ['FACTORY_HOME'])
        task = os.environ['FACTORY_TASK_ID']
        if not task or not (home / 'factory.sqlite').is_file():
            raise FileNotFoundError('task context or factory store')
        readable = frozenset(filter(None, os.environ.get('FACTORY_READ_TASKS', '').split(',')))
        with Store(home) as host:
            expected = reconstruct(operation, source, product, host.scoped(task, readable), task)
        if json.dumps(expected, sort_keys=True, allow_nan=False) != json.dumps(product, sort_keys=True, allow_nan=False):
            raise ValueError(f'{operation} product differs from reconstructed evidence')
        row.update(status='pass', detail=f'{operation} product matches its sources')
    except (KeyError, OSError, ModuleNotFoundError, NotFound) as exc:
        row.update(status='inconclusive', missing_tool=f'required input or tool: {exc}', detail=str(exc))
    except (ValueError, TypeError, IndexError, OverflowError, AttributeError, FactoryError) as exc:
        row.update(status='fail', detail=str(exc))
    return dict(done=row['status'] == 'pass', checks=[row])


if __name__ == '__main__':
    packet = json.load(sys.stdin)
    print(json.dumps(dict(outcome='ok', outputs=check(packet['inputs'])), allow_nan=False))
