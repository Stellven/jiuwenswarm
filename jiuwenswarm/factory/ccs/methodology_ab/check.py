"""Check a keep or revert decision against the owned completed A/B evaluation and engagement rows."""
import json
import sys
import os
from pathlib import Path
from jiuwenswarm.factory.store import Store, FactoryError, NotFound
from jiuwenswarm.factory.ab import acceptance


RULES = {'decision': 'keep_engagement'}


def reconstruct(operation, source, product, store, task):
    ref = source['attempt_id']
    attempt = store.read(task, ref)
    observation = store.read(task, ref + ':observation')
    evaluation = store.read(task, ref + ':evaluation')
    values = observation['values']
    if (attempt['kind'] != 'lab' or attempt['request']['mode'] != 'ab'
            or observation['kind'] != 'ab_result' or attempt['state'] not in {'succeeded','failed','cancelled'}):
        raise ValueError('expected a completed A/B experiment')
    for artifact in observation['source_artifacts']:
        store.read(task, artifact)
    material = attempt['request']['component_material']
    rows = values['engagement']
    checks = material['engagement_checks']
    required = {(f'ab/{i:03d}-candidate/', c.get('id', str(j)), c['source'])
                for i, arm in enumerate(['base', 'candidate', 'candidate', 'base'] * attempt['request']['spec']['rounds'], 1)
                if arm == 'candidate' for j, c in enumerate(checks)}
    actual = {(r['run'], r['id'], r['source']) for r in rows}
    if product['component'] != attempt['request']['component'] or values['component'] != product['component']:
        raise ValueError('decision names a different component')
    if product['decision'] == 'keep_component':
        if (not required or actual != required or len(rows) != len(required)
                or values['acceptance']['verdict'] != 'accept'
                or acceptance(material, values, evaluation)['verdict'] != 'accept'):
            raise ValueError('keep requires passing engagement and accepted evaluation')
        return dict(decision='keep_component', component=values['component'], ratio=values['ratio'])
    if product['decision'] != 'revert' or not isinstance(product['reason'], str) or not product['reason'].strip():
        raise ValueError('revert requires a reason')
    return dict(decision='revert', component=values['component'], reason=product['reason'])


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
