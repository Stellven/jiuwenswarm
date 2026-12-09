"""Register an existing qualified CCv2 release for a single scheduler request."""
from __future__ import annotations

import time

from jiuwenswarm.ccv2.ccv2 import Host, ID

from .cc_qualification import POLICY_PROVENANCE, REQUEST_POLICY_PREFIX, evaluate_admission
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


def admit_policy(store: Store, task_id, request_id, release, capabilities, required_units, allowed_effects):
    """Operator admission for a release first created after task initialization."""
    if not isinstance(store, Store):
        raise TypeError('Release policy admission requires the trusted Factory store')
    request = _request(store, task_id, request_id)
    declaration, _ = Host(store.home / 'ccstore').release(release)
    if declaration['id'] != request['target']['cc']:
        raise ValueError('Release policy must target the requested capsule')
    if set(allowed_effects) - set(store.get_task(task_id)['allowed_effects']):
        raise ValueError('Release policy exceeds task effects')
    policy_id = REQUEST_POLICY_PREFIX + request_id
    policy = dict(id=policy_id, release=release, capabilities=capabilities,
                  required_units=required_units, allowed_effects=allowed_effects)
    values = dict(request_id=request_id, target=declaration['id'], policy=policy)
    with store._transaction():
        try:
            record = store.read(task_id, policy_id)
        except NotFound:
            store._insert('observations', dict(obs_id=policy_id, task_id=task_id, kind='operator_input',
                source_artifacts=[], values=values, error={}, host_run=POLICY_PROVENANCE, confidence=None,
                limitations='Scoped release admission for one scheduler request; grants remain unchanged.',
                created=time.time()))
        else:
            if record.get('host_run') != POLICY_PROVENANCE or record['values'] != values:
                raise ValueError('Request already has a different operator release policy')
    return policy_id


def _candidate(store, task_id, request_id, request, policy_id, verification_ids):
    from . import cc_factory
    from .rsi_cc_requests import admitted_proposal
    proposal = admitted_proposal(store, task_id, request)
    if proposal and proposal['mode'] == 'direct' and policy_id != cc_factory.PATCH_POLICY:
        raise ValueError('This request requires qualification of the exact RSI patch')
    if policy_id in cc_factory.POLICIES:
        proof = cc_factory.verify_selection(store, task_id, request_id, verification_ids, policy_id=policy_id)
    else:
        proof = evaluate_admission(store, task_id, policy_id, verification_ids, request_id=request_id)
    if proof['verdict'] != 'eligible':
        raise ValueError(f'CC qualification blocked: {"; ".join(proof["reasons"])}')
    operation = (proposal or {}).get('rsi_resolution_operation')
    if operation and operation not in proof['capabilities']:
        raise ValueError(f'QA-resolved operation {operation} is outside the qualification')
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
        if capability not in proof['capabilities']:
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
        from . import cc_factory
        if policy_id in cc_factory.POLICIES and not _registration(store, task_id, request_id):
            raise ValueError('New Factory registrations require the atomic Factory result')
        return _register(store, task_id, request_id, policy_id, verification_ids)


def _register(store: Store, task_id, request_id, policy_id, verification_ids, *, deadline=None):
    from . import cc_factory

    if not store._db.in_transaction:
        raise ValueError('Capsule registration requires a host transaction')
    request = _request(store, task_id, request_id)
    record = _registration(store, task_id, request_id)
    if policy_id == cc_factory.LEGACY_POLICY and not record:
        raise ValueError('New Factory registrations require native negative-control evidence')
    result, bundle = _candidate(store, task_id, request_id, request, policy_id, verification_ids)
    if record:
        if record['values'] != result:
            raise ValueError(f'{request_id}: capsule registration already pins another qualification')
    else:
        created = time.time()
        if policy_id in cc_factory.POLICIES and (deadline is None or created >= deadline):
            raise TimeoutError('Factory job exceeded its deadline before registration')
        record = store._insert('observations', dict(
            obs_id=f'cc-registration:{request_id}', task_id=task_id, kind=KIND,
            source_artifacts=[], values=result, error={}, host_run=PROVENANCE, confidence=None,
            limitations='Task-scoped capsule selection under the frozen qualification policy.',
            created=created))
    return dict(result, folder=str(bundle), registration=record['obs_id'])


def resolve(store: Store, task_id, request_id):
    """Return the verified release for this request, or None while it is pending."""
    request = _request(store, task_id, request_id)
    record = _registration(store, task_id, request_id)
    if record is None:
        return None
    proof = record['values']['qualification']
    current, bundle = _candidate(store, task_id, request_id, request, proof['policy_id'], proof['verification_ids'])
    if current != record['values']:
        raise ValueError(f'{request_id}: capsule registration no longer matches its qualification')
    return dict(current, folder=str(bundle), registration=record['obs_id'])


def require_selected_runner(ccstore, pin, registration):
    """A historical selection can only use the runner bound into its registered release."""
    image = registration['qualification'].get('native_runner_image')
    if pin.get('native_runner_image') != image:
        raise ValueError('Selected capsule runner differs from its registration')
    if image is not None:
        manifest = Host.verified_manifest(ccstore, pin['release'])
        operations = registration['capabilities']
        if (registration['release'] != pin['release'] or len(operations) != 1 or
                manifest.get('native_runner') != dict(operation=operations[0], image=image)):
            raise ValueError('Selected capsule runner is not bound to its registered release; requalification required')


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
