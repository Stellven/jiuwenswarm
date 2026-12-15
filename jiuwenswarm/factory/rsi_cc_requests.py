"""Import an RSI capsule proposal as task-local evidence for the Scheduler."""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import re
import sys
import time
from contextlib import nullcontext
from pathlib import Path

from jiuwenswarm.ccv2.ccv2 import ID

from .store import NotFound, Store, encoded

KIND = 'rsi_cc_proposal'
ORIGIN = {'by': 'rsi', 'module': 'rsi_cc_requests'}
MAX_PATCH = 1024 * 1024
SHA256 = re.compile('[0-9a-f]{64}')


def _text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


ROI_ROUTE = 'cc_roi_repair_route'


def route_nomination(store, source_task, nomination_id, task_id, node_id):
    """Copy verified provenance into an explicitly enrolled active repair route."""
    from . import cc_exact_patch, cc_scorecard
    from .scheduler import _graph
    from jiuwenswarm.ccv2.ccv2 import Host

    if not isinstance(store, Store):
        raise TypeError('A repair route requires a trusted Factory connection')
    task = store.get_task(task_id)
    enrollment = task.get('constraints', {}).get('cc_roi_repair') or {}
    if (enrollment.get('source_task'), enrollment.get('nomination_id'), enrollment.get('node_id')) != (
            source_task, nomination_id, node_id):
        raise ValueError('Destination is not enrolled for this nomination')
    nomination = store.read(source_task, nomination_id)
    values = nomination['values']
    if nomination['kind'] != cc_scorecard.NOMINATION or nomination['host_run'] != cc_scorecard.PROVENANCE:
        raise ValueError('Expected a trusted CC repair nomination')
    finding = store.read(source_task, values['finding_id'])
    fail = finding['values']
    if (finding['kind'] != 'cc_wave_finding' or finding['host_run'] != cc_scorecard.PROVENANCE
            or (fail['cc_id'], fail['release'], fail['node_id']) !=
            (values['cc'], values['parent_release'], values['node_id'])
            or fail['build_passed'] is not False and fail['parity_passed'] is not False):
        raise ValueError('Nomination no longer matches the failed dispatch')
    packet = dict(cc=values['cc'], parent_release=values['parent_release'], check_profile=enrollment['check_profile'],
                  node_id=node_id, source_task=source_task, nomination_id=nomination_id,
                  source_finding_id=values['finding_id'], why=values['why'])
    cc_exact_patch.profile_for(store, task_id, packet)
    declaration, _ = Host(store.home / 'ccstore').release(packet['parent_release'])
    if declaration['id'] != packet['cc']:
        raise ValueError('Nomination parent belongs to another capsule')
    ref = 'cc-roi-route:' + hashlib.sha256(encoded(packet).encode()).hexdigest()
    with store._transaction():
        node = next((node for node in _graph(store, task_id)['nodes'] if node['node_id'] == node_id), None)
        if node is None or node['state'] in {'done', 'cancelled', 'superseded'}:
            raise ValueError('The enrolled repair route requires an active node')
        try:
            prior = store.read(task_id, ref)
        except NotFound:
            store._insert('observations', dict(obs_id=ref, task_id=task_id, kind=ROI_ROUTE, values=packet,
                source_artifacts=[], error={}, host_run=ORIGIN, confidence=None, created=time.time(),
                limitations='Historical nomination routed into an enrolled repair task.'))
        else:
            if (prior['kind'], prior['host_run'], prior['values']) != (ROI_ROUTE, ORIGIN, packet):
                raise ValueError('Existing repair route differs from the nomination')
    return dict(finding_id=ref, task_id=task_id, node_id=node_id,
                direct={key: packet[key] for key in ('cc', 'parent_release', 'check_profile')})


def submit(store, task_id, node_id, proposal):
    """Trusted local intake. Publishing a proposal never opens or approves a request."""
    from .scheduler import _graph

    if not isinstance(store, Store):
        raise TypeError('RSI intake requires a trusted host connection')
    node = next((node for node in _graph(store, task_id)['nodes'] if node['node_id'] == node_id), None)
    if node is None:
        raise ValueError('Unknown proposal node')
    if not isinstance(proposal, dict):
        raise ValueError('Expected a capsule change proposal')
    mode = proposal.get('mode')
    if mode not in ('new', 'direct', 'indirect'):
        raise ValueError('Expected new, direct or indirect capsule change')
    fields = {'mode', 'cc', 'finding_id', 'why', 'capability', 'rsi_finding_ref', 'rsi_resolution_ref', 'route_pin'}
    if mode == 'new' and 'rsi_resolution_ref' in proposal:
        fields.add('rsi_resolution_operation')
    if mode != 'new':
        fields.add('parent_release')
    if mode == 'direct':
        fields.update(('patch_base64', 'patch_sha256', 'check_profile'))
    if set(proposal) - fields:
        raise ValueError('Unexpected fields for this capsule change mode')
    if 'route_pin' in proposal and not (_text(proposal['route_pin'], 64) and SHA256.fullmatch(proposal['route_pin'])):
        raise ValueError('Invalid socket enrollment digest')
    cc = proposal.get('cc')
    if not _text(cc, 160) or not ID.fullmatch(cc):
        raise ValueError('Invalid target capsule ID')
    if not _text(proposal.get('why'), 4000) or not _text(proposal.get('finding_id'), 512):
        raise ValueError('A proposal requires a finding ID and a rationale')
    if ('capability' in proposal or mode == 'new') and not _text(proposal.get('capability'), 4000):
        raise ValueError('A named capability must describe the requested behavior')
    if mode == 'direct' or 'parent_release' in proposal or (mode == 'indirect' and 'rsi_resolution_ref' in proposal):
        if not _text(proposal.get('parent_release'), 64) or not SHA256.fullmatch(proposal['parent_release']):
            raise ValueError('Expected a pinned parent release digest')
    for key in ('rsi_finding_ref', 'rsi_resolution_ref'):
        if key not in proposal:
            continue
        ref = proposal[key]
        if (not isinstance(ref, dict) or set(ref) != {'id', 'sha256'} or not _text(ref.get('id'), 512)
                or not _text(ref.get('sha256'), 64) or not SHA256.fullmatch(ref['sha256'])):
            raise ValueError('Invalid immutable RSI evidence reference')
    if 'rsi_resolution_operation' in proposal:
        operation = proposal['rsi_resolution_operation']
        if not _text(operation, 160) or not ID.fullmatch(operation):
            raise ValueError('Invalid RSI resolution operation')
    finding = store.read(task_id, proposal['finding_id'])
    if not isinstance(finding.get('values'), dict):
        raise ValueError('The Factory finding must be an observation with structured values')
    if finding['kind'] == ROI_ROUTE:
        expected = finding['values']
        if (finding['host_run'] != ORIGIN or mode != 'direct' or expected['node_id'] != node_id
                or any(proposal.get(key) != expected[key] for key in ('cc', 'parent_release', 'check_profile'))):
            raise ValueError('Proposal does not match its enrolled ROI repair route')
    values = {key: value for key, value in proposal.items() if key != 'patch_base64'}
    values['node_id'] = node_id
    if mode == 'direct':
        profile = proposal.get('check_profile')
        if not _text(profile, 160) or not ID.fullmatch(profile):
            raise ValueError('A direct patch needs a named host check profile')
        data = proposal.get('patch_base64')
        if not _text(data, 4 * ((MAX_PATCH + 2) // 3)):
            raise ValueError('Expected a base64 patch of at most 1 MiB')
        try:
            patch = base64.b64decode(data, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError('Invalid base64 patch') from exc
        digest = hashlib.sha256(patch).hexdigest()
        if len(patch) > MAX_PATCH or digest != proposal.get('patch_sha256'):
            raise ValueError('Patch exceeds limit or differs from the submitted digest')
        values['patch_artifact_id'] = 'rsi-cc-diff:' + digest
    proposal_id = 'rsi-cc:' + hashlib.sha256(encoded(values).encode()).hexdigest()
    staging = (store.stage_artifact(task_id, values['patch_artifact_id'], patch, 'text/x-diff', None)
               if mode == 'direct' else nullcontext())
    with staging as register_patch, store._transaction():
        try:
            record = store.read(task_id, proposal_id)
        except NotFound:
            if 'rsi_resolution_ref' in values:
                from .rsi_cc_lookup import lookup
                # Check against the current node only on first import. A lost acknowledgement
                # for an immutable proposal still resolves after the catalog or node changes.
                found = lookup(store, task_id, node_id, values['finding_id'], {'cc': cc})['candidates']
                if mode == 'new':
                    if found or ('rsi_resolution_operation' in values and
                            lookup(store, task_id, node_id, values['finding_id'],
                                   {'operation': values['rsi_resolution_operation']})['total']):
                        raise ValueError('Stale CC lookup evidence: capsule or operation already exists')
                elif not found or found[0]['release'] != values['parent_release']:
                    raise ValueError('Stale CC lookup evidence: capsule parent changed')
            current = next((n for n in _graph(store, task_id)['nodes'] if n['node_id'] == node_id), None)
            if current is None or current['state'] in {'done', 'cancelled', 'superseded'}:
                raise ValueError('A new capsule proposal requires an active node')
            if register_patch:
                register_patch()
            store._insert('observations', dict(obs_id=proposal_id, task_id=task_id, kind=KIND, values=values,
                source_artifacts=[values['patch_artifact_id']] if mode == 'direct' else [], error={}, host_run=ORIGIN,
                confidence=None, limitations='RSI proposed a change for Scheduler admission.', created=time.time()))
        else:
            if record.get('host_run') != ORIGIN or record.get('kind') != KIND or record['values'] != values:
                raise ValueError('Existing capsule proposal has inconsistent provenance or content')
    return dict(task_id=task_id, node_id=node_id, proposal_id=proposal_id, mode=mode,
                **({'route_pin': values['route_pin']} if 'route_pin' in values else {}))


def matching_proposal(store, task_id, node_id, request):
    """Resolve one host-imported proposal and bind its request mode and subject."""
    proposal = None
    for evidence_id in request.get('evidence_ids', []):
        row = store._db.execute('SELECT host_run, "values" FROM observations WHERE task_id=? AND kind=? AND obs_id=?',
                                (task_id, KIND, evidence_id)).fetchone()
        if row is None:
            continue
        if json.loads(row['host_run']) != ORIGIN or proposal is not None:
            raise ValueError('Expected one trusted RSI capsule proposal')
        values = json.loads(row['values'])
        kind = 'new' if values['mode'] == 'new' else 'fix'
        if (values['node_id'] != node_id or values['cc'] != (request.get('target') or {}).get('cc')
                or request.get('kind') != kind or values.get('capability') != request.get('capability')):
            raise ValueError('RSI proposal does not match request node, kind, capability or target')
        proposal = dict(values, proposal_id=evidence_id)
    return proposal


def admitted_proposal(store, task_id, request):
    """Resolve and check the immutable proposal for an admitted request."""
    if not request.get('rsi_proposal_id'):
        return None
    proposal = matching_proposal(store, task_id, request['node_id'], request)
    if not proposal or proposal['proposal_id'] != request['rsi_proposal_id']:
        raise ValueError('Admitted request lost its RSI proposal')
    if proposal.get('parent_release') and proposal['parent_release'] != request.get('target_release'):
        raise ValueError('RSI capsule proposal names a different parent release')
    return proposal


def patch_proposal(store, task_id, request):
    proposal = admitted_proposal(store, task_id, request)
    return proposal if proposal and proposal['mode'] == 'direct' else None


def pending(store, task_id, node_id):
    """Small, actionable hints for this node; use the evidence ID to read the full proposal."""
    rows = store._db.execute('''
        SELECT p.obs_id, p."values" FROM observations p WHERE p.task_id=? AND p.kind=?
        AND json_extract(p."values",'$.node_id')=? AND p.host_run=?
        AND NOT EXISTS (SELECT 1 FROM observations r WHERE r.task_id=p.task_id AND r.kind='cc_request'
            AND json_extract(r."values",'$.rsi_proposal_id')=p.obs_id AND json_extract(r.host_run,'$.module')=?)
        ORDER BY p.created DESC, p.obs_id LIMIT 8
    ''', (task_id, KIND, node_id, encoded(ORIGIN), 'jiuwenswarm.factory.scheduler_actions'))
    hints = []
    for ref, raw in rows:
        values = json.loads(raw)
        hints.append(dict(mode=values['mode'], request=dict(kind='new' if values['mode'] == 'new' else 'fix',
            target={'cc': values['cc']}, why=values['why'][:250], evidence_ids=[ref],
            **({'capability': values['capability']} if 'capability' in values else {}))))
    return hints


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('home', type=Path)
    parser.add_argument('task_id')
    parser.add_argument('node_id')
    parser.add_argument('--nomination', nargs=2, metavar=('SOURCE_TASK', 'NOMINATION_ID'))
    args = parser.parse_args()
    if args.nomination:
        with Store(args.home) as store:
            try:
                result = route_nomination(store, *args.nomination, args.task_id, args.node_id)
            except (ValueError, NotFound) as exc:
                parser.exit(2, f'{exc}\n')
        print(json.dumps(result))
        return
    data = sys.stdin.buffer.read(2 * MAX_PATCH + 1)
    if len(data) > 2 * MAX_PATCH:
        parser.error('Capsule proposal exceeds input size limit')
    with Store(args.home) as store:
        try:
            result = submit(store, args.task_id, args.node_id, json.loads(data))
        except (ValueError, NotFound) as exc:
            parser.exit(2, f'{exc}\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
