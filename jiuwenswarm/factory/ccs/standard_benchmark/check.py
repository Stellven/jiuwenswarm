"""Reconcile benchmark completion and process order with the owned attempt and hash-checked retained evidence."""
import json
import sys
from tempfile import TemporaryDirectory
import os
from pathlib import Path
from jiuwenswarm.factory.store import Store, FactoryError, NotFound
from jiuwenswarm.factory.benchmark import ADAPTERS, analyze_files


RULES = {'result': 'complete_arm_coverage'}


def reconstruct(operation, source, product, store, task):
    ref = source['attempt_id']
    attempt = store.read(task, ref)
    if attempt['kind'] != 'lab' or attempt['request']['adapter'] not in ADAPTERS:
        raise ValueError('expected an owned benchmark attempt')
    state = attempt['state']
    analysis = None
    if state in {'succeeded', 'failed', 'cancelled'}:
        observation = store.read(task, ref + ':observation')
        if observation['kind'] != 'lab_result' or observation['host_run']['attempt_id'] != ref:
            raise ValueError('benchmark result belongs to another attempt')
        analysis = observation['values']
        for artifact in observation['source_artifacts']:
            store.read(task, artifact)
        if state != 'succeeded' and analysis['verdict'] != 'inconclusive':
            raise ValueError('incomplete execution must remain inconclusive')
        if state == 'succeeded' and analysis['verdict'] != 'inconclusive':
            with TemporaryDirectory() as scratch:
                root = Path(scratch)
                for artifact in observation['source_artifacts']:
                    if not artifact.startswith(ref + ':'):
                        raise ValueError('benchmark file belongs to another attempt')
                    relative = Path(artifact[len(ref) + 1:])
                    if relative.is_absolute() or '..' in relative.parts:
                        raise ValueError('invalid retained file path')
                    target = root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(store.artifact_bytes(task, artifact))
                rebuilt = analyze_files(attempt['request']['contract'], root)
                if rebuilt != analysis:
                    raise ValueError('benchmark analysis differs from the retained raw cells')
    return {'result': dict(attempt_id=ref, state=state, analysis=analysis)}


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
