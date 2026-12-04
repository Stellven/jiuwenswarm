"""Prove a new CC and a fixture-backed repair with the live Jiuwen CC Factory."""

import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
import time

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO), str(REPO / 'tests/factory')]

from jiuwenswarm.factory import cc_factory, cc_selection, node_contract, scheduler_actions
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import seed_plan
from test_cc_factory import ARGUMENT, CC, TARGET, case, intake, role_runner
from test_lab_manager import v2


def request(store, kind):
    evidence = store.append_observation('task', dict(kind='smoke_fixture_gap', values={'kind': kind}))
    requested = scheduler_actions.request_cc(
        store, 'task', 'assembly',
        dict(kind=kind, target={'cc': CC}, capability='reserve', evidence_ids=[evidence['obs_id']],
             why='Establish independent fixture evidence for token accounting'),
    )
    if not requested['admitted']:
        raise RuntimeError(f'Host rejected the capsule request: {requested["problems"]}')
    return requested['request_id']


def run(root):
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=False)
    spec = intake.__wrapped__(root)
    contract = v2()
    assembly = dict(node_id='assembly', kind='inspect', objective='Account for tokens', hands_to='deliver',
                    stage='preliminary', outputs=[dict(name='result', kind='evidence',
                                                       criteria=['Correct counts'])],
                    ccs=[], slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'}],
                    verifier={'review': True})
    delivery = dict(node_id='deliver', kind='deliver', objective='Pass results', hands_to='lab_manager',
                    predecessors=['assembly'], outputs=[dict(name='lab', kind='lab_request')],
                    ccs=[dict(cc='factory.lab_manager', outputs=['lab'], checker={'tools': []})],
                    verifier={'review': False})
    contract['extensions'][node_contract.EXTENSION] = dict(format=node_contract.FORMAT, nodes=[assembly, delivery])
    contract_path = root / 'contract.json'
    contract_path.write_text(json.dumps(contract), encoding='utf-8')
    summary = []
    for mode in ('new', 'repair'):
        setup = deepcopy(spec)
        if mode == 'repair':
            setup['targets'][0].update(version='1.0.1', defect_case='negative-reservation')
            setup['targets'][0]['held_out'].append(case('negative-reservation', 'reserve', -9, 0))
        intake_path = root / f'{mode}-intake.json'
        data = json.dumps(setup, sort_keys=True).encode()
        intake_path.write_bytes(data)
        with Store(root / mode) as store:
            task = store.create_task(dict(task_id='task', objective='Account for tokens on a small fixture',
                                          contract_id=str(contract_path),
                                          constraints={'cc_factory': {
                                              'component_map': [TARGET], 'max_seconds': 275,
                                              'request_intakes': {
                                                  CC: dict(path=str(intake_path), sha256=sha256(data).hexdigest()),
                                              },
                                          }},
                                          allowed_effects=['process.exec']))
            seed_plan(store, task)
            previous = None
            if mode == 'repair':
                setup_request = request(store, 'new')
                seeded = cc_factory.run(store, 'task', spec, setup_request, runner=role_runner(reserve=ARGUMENT))
                if seeded['outcome'] != 'experimental_admitted':
                    raise RuntimeError('The deliberately incomplete parent fixture could not be established')
                previous = seeded['candidates'][0]['release']
                scheduler_actions.poll_cc_requests(store, 'task')
            rid = request(store, 'fix' if previous else 'new')
            started = time.monotonic()
            result = cc_factory.run(store, 'task', setup, rid)
            selected = cc_selection.resolve(store, 'task', rid)
            resolutions = scheduler_actions.poll_cc_requests(store, 'task')
            row = dict(mode=mode, elapsed_s=round(time.monotonic() - started, 3), request_id=rid,
                       seeded_parent_fixture=previous, result=result, selected=selected,
                       scheduler_resolutions=resolutions)
            summary.append(row)
            (root / 'result.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
            print(json.dumps({'mode': mode, 'outcome': result['outcome'], 'elapsed_s': row['elapsed_s']}), flush=True)
    return all(row['result']['outcome'] == 'experimental_admitted' and row['selected'] for row in summary)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    raise SystemExit(0 if run(parser.parse_args().output) else 1)
