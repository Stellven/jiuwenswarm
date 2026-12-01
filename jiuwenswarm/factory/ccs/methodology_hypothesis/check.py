"""Match the hypothesis and its scoped source digests to the immutable proposal."""
import json
import sys
import os
from pathlib import Path
from jiuwenswarm.factory.store import Store, FactoryError, NotFound
import hashlib
from jiuwenswarm.factory.hypotheses import validate, _evidence
from jiuwenswarm.factory.store import encoded


RULES = {'propose': 'immutable_proposal'}


def reconstruct(operation, source, product, store, task):
    hypothesis = validate(source['hypothesis_id'], source['hypothesis'])
    ref = 'hypothesis-proposal-' + source['hypothesis_id']
    record = store.read(task, ref)
    proposal = record['values']
    if (record['kind'] != 'hypothesis_proposal' or proposal['hypothesis'] != hypothesis
            or proposal['hypothesis_sha256'] != hashlib.sha256(encoded(hypothesis).encode()).hexdigest()
            or proposal['evidence_sources'] != _evidence(store, task, hypothesis['evidence_ids'])
            or proposal['citations_unverified'] is not True or proposal['status'] != 'proposed_unmeasured'):
        raise ValueError('proposal or cited evidence differs from the immutable record')
    if type(product['replayed']) is not bool:
        raise ValueError('replayed must be boolean')
    return dict(proposal=proposal, observation_id=ref, replayed=product['replayed'])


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
