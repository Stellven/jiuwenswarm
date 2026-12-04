"""Check the returned lab report against its retained evidence, including each cited file digest."""
import json
import sys
import os
from pathlib import Path
from jiuwenswarm.factory.store import Store, FactoryError, NotFound


RULES = {'report': 'report_file_digests', 'reference_report': 'reference_report_file_digests'}


def reconstruct_reference(source, store, task):
    record = store.read(task, source['reference_id'])
    if record['kind'] != 'lab_reference_report':
        raise ValueError('reference must be a retained Lab reference report')
    envelope = json.loads(store.artifact_bytes(task, record['source_artifacts'][0]))
    report = envelope['report']
    request_id = record['values']['request_id']
    if not (envelope['request_id'] == report['request_id'] == request_id and
            envelope['state'] == 'reported' and envelope['valid'] and report['valid']):
        raise ValueError('reference request identity or validity differs from the retained report')
    files = []
    for entry in report['files']:
        artifact = store.read(task, entry['artifact_id'])
        if (entry['artifact_id'] not in record['source_artifacts'] or
                (artifact['sha256'], artifact['size']) != (entry['sha256'], entry['size'])):
            raise ValueError('reference report file differs from the retained digest or size')
        files.append({key: entry[key] for key in ('name', 'size', 'sha256')})
    return dict(result=dict(request_id=request_id, verdict=report['verdict'], files=files))


def reconstruct(operation, source, product, store, task):
    if operation == 'reference_report':
        return reconstruct_reference(source, store, task)
    request = source['request_id']
    ref = request + ':report'
    record = store.read(task, ref)
    values = record['values']
    if record['kind'] != 'lab_report' or values['request_id'] != request:
        raise ValueError('report observation belongs to a different request')
    for artifact in record['source_artifacts']:
        store.read(task, artifact)
    if values['valid']:
        for entry in values['files']:
            saved = store.read(task, entry['artifact_id'])
            if entry['artifact_id'] not in record['source_artifacts'] or saved['sha256'] != entry['sha256']:
                raise ValueError('report file digest differs from retained artifact')
    return {'result': dict(request_id=request, state='reported', evidence_id=ref, report=values,
                           valid=values['valid'], problems=values['problems'])}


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
