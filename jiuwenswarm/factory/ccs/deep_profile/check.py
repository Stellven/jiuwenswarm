"""Reconcile the retained observation and source artifacts with the extracted profile."""
import json
import sys
import os
from pathlib import Path
from jiuwenswarm.factory.store import Store, FactoryError, NotFound
from jiuwenswarm.factory.deep_profile import analyze, plan


RULES = {'analyze': 'source_counters', 'plan': 'observer_plan'}


def reconstruct(operation, source, product, store, task):
    evidence = store.read(task, product['evidence']['obs_id'])
    refs = source['artifacts'] if operation == 'analyze' else {}
    if evidence['kind'] != 'deep_profile_' + operation or evidence['source_artifacts'] != list(refs.values()):
        raise ValueError('observation sources differ from the profile inputs')
    value = analyze({kind: store.artifact_bytes(task, ref).decode() for kind, ref in refs.items()}) if operation == 'analyze' else plan()
    if evidence['values'] != value:
        raise ValueError('retained observation differs from source counters')
    return dict(analysis=value, evidence=evidence)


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
