"""Register an existing qualified CCv2 release for a single scheduler request."""
from __future__ import annotations

import time

from jiuwenswarm.ccv2.ccv2 import Host, ID

from .cc_qualification import evaluate_admission
from .cc_roles import release_kit
from .store import NotFound, Store

KIND = 'cc_request_registration'
PROVENANCE = {'by': 'cc_factory', 'module': 'cc_selection'}


def _request(store, task_id, request_id):
    request = store.read(task_id, request_id)
    if request.get('kind') != 'cc_request' or not request.get('host_run'):
        raise ValueError(f'{request_id}: expected a host capsule request')
    values = request['values']
    if not (values.get('target') or {}).get('cc'):
        raise ValueError(f'{request_id}: capsule request has no target ID')
    return values


def _registration(store, task_id, request_id):
    try:
        record = store.read(task_id, f'cc-registration:{request_id}')
    except NotFound:
        return None
    if record.get('kind') != KIND or record.get('host_run') != PROVENANCE:
        raise ValueError(f'{request_id}: invalid capsule registration provenance')
    return record


def _candidate(store, task_id, request, policy_id, verification_ids):
    proof = evaluate_admission(store, task_id, policy_id, verification_ids)
    if proof['verdict'] != 'eligible':
        raise ValueError(f'CC qualification blocked: {"; ".join(proof["reasons"])}')
    cc = proof['identity']['package_id']
    release = proof['identity']['release']
    version = proof['identity']['version']
    if request['target']['cc'] != cc:
        raise ValueError(f'Request targets {request["target"]["cc"]}, qualification is for {cc}')
    if request.get('kind') in ('fix', 'revise'):
        previous = request.get('target_release')
        if not previous or previous == release or request.get('target_version') == version:
            raise ValueError(f'{cc}: fix or revision requires a new version and release')
    declaration, bundle = Host(store.home / 'ccstore').release(release)
    requested = request.get('capability')
    if isinstance(requested, str) and ID.fullmatch(requested):
        # Descriptive requests are matched by the operator's frozen policy.
        capability = requested.removeprefix(cc + '.')
        names_capability = '.' in requested or requested in declaration['capabilities']
        if names_capability and capability not in proof['capabilities']:
            raise ValueError(f'{cc}: requested capability {capability} is outside the qualification')
    actor = release_kit(declaration, bundle, 'actor')
    release_kit(declaration, bundle, 'checker')
    if set(proof['capabilities']) - set(actor['capabilities']):
        raise ValueError(f'{cc}: qualification must select actor capabilities')
    return dict(cc=cc, version=version, release=release, capabilities=proof['capabilities'],
                qualification=proof), bundle


def register(store: Store, task_id, request_id, policy_id, verification_ids):
    """Trusted CC Factory entry point. Publish one immutable, task-scoped receipt."""
    if not isinstance(store, Store):
        raise TypeError('Capsule registration requires the trusted Factory store')
    with store._transaction():
        request = _request(store, task_id, request_id)
        result, bundle = _candidate(store, task_id, request, policy_id, verification_ids)
        record = _registration(store, task_id, request_id)
        if record:
            if record['values'] != result:
                raise ValueError(f'{request_id}: capsule registration already pins another qualification')
        else:
            record = store._insert('observations', dict(
                obs_id=f'cc-registration:{request_id}', task_id=task_id, kind=KIND,
                source_artifacts=[], values=result, error={}, host_run=PROVENANCE, confidence=None,
                limitations='Task-scoped capsule selection under the frozen qualification policy.',
                created=time.time()))
    return dict(result, folder=str(bundle), registration=record['obs_id'])


def resolve(store: Store, task_id, request_id):
    """Return the verified release for this request, or None while it is pending."""
    request = _request(store, task_id, request_id)
    record = _registration(store, task_id, request_id)
    if record is None:
        return None
    proof = record['values']['qualification']
    current, bundle = _candidate(store, task_id, request, proof['policy_id'], proof['verification_ids'])
    if current != record['values']:
        raise ValueError(f'{request_id}: capsule registration no longer matches its qualification')
    return dict(current, folder=str(bundle), registration=record['obs_id'])


def main():
    """Return a sealed, qualified release through the scheduler's Factory command."""
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument('home', help='The scheduler task store (FACTORY_HOME)')
    parser.add_argument('policy_id')
    parser.add_argument('verification_ids', nargs='+')
    args = parser.parse_args()
    dispatch = json.load(sys.stdin)
    with Store(args.home) as store:
        print(json.dumps(register(store, dispatch['task_id'], dispatch['request_id'],
                                  args.policy_id, args.verification_ids)))


if __name__ == '__main__':
    main()
