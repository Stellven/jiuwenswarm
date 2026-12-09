"""Release exact RSI patches against an existing CC with independently enrolled checks."""
import difflib
import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from jiuwenswarm.ccv2.ccv2 import Host, load
from jiuwenswarm.factory import cc_exact_patch, cc_factory, cc_selection, rsi_cc_requests, scheduler_actions
from jiuwenswarm.factory.scheduler import host_record
from jiuwenswarm.factory.store import Store

CC = 'fixture.patch'
IMAGE = os.environ.get('FACTORY_CC_PATCH_TEST_IMAGE')


def _bundle(path, image):
    path.mkdir()
    spec = dict(version='1.0.0', target=CC, symbol='clamp', operations={'reserve': 'Clamp to zero'},
                training=[{'id': 'positive', 'operation': 'reserve', 'argument': 2, 'expected': 2}])
    cc_factory._package(path, {'cc': CC, 'target': CC}, {}, spec,
                        {'operations': spec['operations'], 'skill': 'Reserve nonnegative amounts.',
                         'tools': {'reserve': {'get': []}}}, {'rules': 'Check the returned amount.', 'faults': []})
    if image:
        declaration = json.loads((path / 'cc.yaml').read_bytes())
        declaration['bindings']['default'] = dict(kind='image', image=image,
            command=['python', '{bundle}/reserve.py'])
        (path / 'cc.yaml').write_text(json.dumps(declaration, indent=2) + '\n', encoding='utf-8')
        (path / 'reserve.py').write_text(
            "import json, sys\nvalue = json.load(sys.stdin)['inputs']['argument']\n"
            "print(json.dumps({'outcome':'ok','outputs':{'result':value}}))\n", encoding='utf-8')


def _patch(bundle, *, image=False, repair=True):
    files = ['cc.yaml', 'reserve.py' if image else 'TOOLS.json']
    diffs = []
    for name in files:
        before = (bundle / name).read_text(encoding='utf-8')
        if name == 'cc.yaml':
            after = before.replace('1.0.0', '1.0.1')
        elif image:
            after = before.replace("'result':value", "'result':max(value, 0)" if repair else "'result':value+1")
        else:
            program = {'max': [{'get': []}, {'value': 0}]} if repair else {'value': 1}
            after = json.dumps({'reserve': program}) + '\n'
        diffs.extend(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                          fromfile='a/' + name, tofile='b/' + name))
    return ''.join(diffs).encode()


def _enroll(store, bundle, data, *, image=False, deadline=None, parent_outputs=None, parent_error=None):
    host = Host(store.home / 'ccstore')
    parent = host.prepare(bundle)
    route = 'ccv2-image' if image else 'ccv2-fixture'
    profile = dict(cc=CC, parent_release=parent, operation='reserve', route=route,
        regression=dict(inputs={'argument': -1}, parent_outputs=parent_outputs or {'result': -1},
                        expected_outputs={'result': 0}),
        happy=dict(inputs={'argument': 10}, expected_outputs={'result': 10}))
    if parent_error:
        del profile['regression']['parent_outputs']
        profile['regression']['parent_error'] = {'code': parent_error}
    store.create_task(dict(task_id='task', objective='Repair an existing capability',
                           constraints={'cc_factory': {'patch_profiles': {'checks': profile}}},
                           allowed_effects=['process.exec']))
    artifact = store.put_artifact('task', 'patch', data, 'text/x-diff', None)
    evidence = host_record(store, 'task', rsi_cc_requests.KIND,
        dict(mode='direct', node_id='assembly', finding_id='finding', why='negative reserve', cc=CC,
             parent_release=parent, capability='reserve', patch_artifact_id='patch',
             patch_sha256=artifact['sha256'], check_profile='checks'), **rsi_cc_requests.ORIGIN,
        limitations='Test RSI exact patch proposal')['obs_id']
    request = host_record(store, 'task', 'cc_request', dict(kind='fix', node_id='assembly',
        target={'cc': CC}, capability='reserve', target_release=parent, target_version='1.0.0',
        evidence_ids=[evidence], rsi_proposal_id=evidence, at=time.time(),
        deadline=time.time() + 120 if deadline is None else deadline), by='scheduler',
        module=scheduler_actions.MODULE, limitations='Test scheduler admission')['obs_id']
    return host, parent, request


@pytest.mark.parametrize('image', [None, pytest.param(IMAGE, marks=pytest.mark.skipif(not IMAGE,
    reason='Set FACTORY_CC_PATCH_TEST_IMAGE to a local digest-pinned Python image'))], ids=['fixture', 'image-source'])
def test_exact_patch_is_qualified_and_consumed(tmp_path, image):
    bundle = tmp_path / 'original'
    _bundle(bundle, image)
    data = _patch(bundle, image=bool(image))
    with Store(tmp_path / 'store') as store:
        host, parent, request = _enroll(store, bundle, data, image=bool(image))
        outcome = cc_factory.run_patch_request(store, 'task', request)
        assert outcome['outcome'] == 'experimental_admitted', outcome
        assert cc_factory.run_patch_request(store, 'task', request)['obs_id'] == outcome['obs_id']
        child = cc_selection.resolve(store, 'task', request)
        assert child['release'] != parent and child['version'] == '1.0.1'
        proof = store.read('task', child['qualification']['verification_ids'][0])['values']
        assert proof['previous_release'] == parent
        assert proof['source']['patch_sha256'] == hashlib.sha256(data).hexdigest()
        assert set(proof['calls']) == {'parent_regression', 'child_regression', 'child_happy'}
        assert host.release(parent)[0]['version'] == '1.0.0'
        if image:
            assert (Path(child['folder']) / 'reserve.py').read_text() == (
                (bundle / 'reserve.py').read_text().replace("'result':value", "'result':max(value, 0)"))
        actual = host.call(child['release'], 'reserve', {'argument': -8}, grants=['process.exec'])
        assert actual['outputs'] == {'result': 0}, actual


@pytest.mark.parametrize('failure', ['bad_child', 'outside_bundle', 'expired', 'incorrect_parent_outcome',
                                      'changed_runtime', 'changed_roles', 'corrupt_artifact'])
def test_exact_patch_failure_keeps_parent(tmp_path, failure):
    bundle = tmp_path / 'original'
    _bundle(bundle, None)
    data = _patch(bundle, repair=failure != 'bad_child')
    if failure == 'outside_bundle':
        data = data.replace(b'b/TOOLS.json', b'b/../outside')
    elif failure == 'changed_runtime':
        data += b'--- a/fixture_program.py\n+++ b/fixture_program.py\n@@ -1 +1 @@\n-' + (
            (bundle / 'fixture_program.py').read_bytes().splitlines()[0]) + b'\n+# changed runtime\n'
    elif failure == 'changed_roles':
        original = (bundle / 'roles.json').read_text()
        roles = json.loads(original)
        roles['capabilities']['reserve']['for'] = 'both'
        modified = json.dumps(roles) + '\n'
        data += ''.join(difflib.unified_diff(original.splitlines(True), modified.splitlines(True),
                                             fromfile='a/roles.json', tofile='b/roles.json')).encode()
    with Store(tmp_path / 'store') as store:
        host, parent, request = _enroll(store, bundle, data,
            deadline=time.time() - 1 if failure == 'expired' else None,
            parent_outputs={'result': -999} if failure == 'incorrect_parent_outcome' else None)
        if failure == 'corrupt_artifact':
            artifact = store.read_artifact('task', 'patch')
            (store.home / artifact['location']).write_bytes(data + b'altered')
        outcome = cc_factory.run_patch_request(store, 'task', request)
        assert outcome['outcome'] == ('timed_out' if failure == 'expired' else 'repair_rejected'), outcome
        assert cc_selection.resolve(store, 'task', request) is None
        assert host.release(parent)[0]['version'] == '1.0.0'


def test_exact_patch_repairs_enrolled_operation_error(tmp_path):
    bundle = tmp_path / 'original'
    _bundle(bundle, None)
    (bundle / 'TOOLS.json').write_text(json.dumps({'reserve': {'get': ['amount']}}) + '\n')
    with Store(tmp_path / 'store') as store:
        _, _, request = _enroll(store, bundle, _patch(bundle), parent_error='INVALID_FIXTURE')
        outcome = cc_factory.run_patch_request(store, 'task', request)
        assert outcome['outcome'] == 'experimental_admitted', outcome
        assert cc_selection.resolve(store, 'task', request)['capabilities'] == ['reserve']


@pytest.mark.parametrize(('route', 'extra'), [
    ('ccv2-native-image', {}),
    ('ccv2-native-image', {'runner_image': None}),
    ('ccv2-native-image', {'runner_image': 'python:latest'}),
    ('ccv2-native-image', {'runner_image': '--bad@sha256:' + 'a' * 64}),
    ('ccv2-fixture', {'runner_image': 'sha256:' + 'a' * 64}),
    ('ccv2-image', {'runner_image': 'sha256:' + 'a' * 64}),
])
def test_runner_image_requires_an_independently_pinned_native_profile(tmp_path, route, extra):
    source = {'cc': CC, 'parent_release': 'b' * 64, 'check_profile': 'checks'}
    profile = dict(cc=CC, parent_release=source['parent_release'], operation='reserve', route=route,
                   regression=dict(inputs={'argument': -1}, parent_outputs={'result': -1}, expected_outputs={'result': 0}),
                   happy=dict(inputs={'argument': 3}, expected_outputs={'result': 3}), **extra)
    with Store(tmp_path / 'store') as store:
        store.create_task(dict(task_id='task', objective='Reject an unsupported runner',
                               constraints={'cc_factory': {'patch_profiles': {'checks': profile}}}))
        with pytest.raises(ValueError):
            cc_exact_patch.profile_for(store, 'task', source)


@pytest.mark.parametrize('case', ['handle_input', 'handle_output', 'resource_need', 'effect', 'service', 'image_binding'])
def test_native_image_profile_rejects_unenrolled_surfaces(tmp_path, case):
    bundle = tmp_path / 'existing'
    _bundle(bundle, None)
    declaration = load(bundle / 'cc.yaml')
    cap = declaration['capabilities']['reserve']
    if case == 'handle_input':
        declaration['defs']['resource'] = {'kind': 'handle', 'optional': True}
        cap['takes']['extra'] = '$resource'
    elif case == 'handle_output':
        cap['gives']['extra'] = 'handle'
    elif case == 'resource_need':
        cap['needs'].append('gpu')
    elif case == 'effect':
        cap['changes'].append('workspace.write')
    elif case == 'service':
        cap['serves'] = {}
    else:
        declaration['bindings'][cap['using']]['kind'] = 'image'
    with pytest.raises(ValueError):
        cc_exact_patch._route(declaration, bundle, {'operation': 'reserve', 'route': 'ccv2-native-image'},
                              ['process.exec', 'workspace.write'])


@pytest.mark.parametrize('case', ['missing_image', 'different_image', 'missing_container', 'with_network'])
def test_native_image_qualification_requires_receipts_from_the_enrolled_container(case):
    runner = 'sha256:' + 'a' * 64
    row = dict(release='b' * 64, capability='reserve', state='succeeded', completeness='complete',
               provenance=dict(inputs={'argument': 2}, native_runner_image=runner),
               effects=dict(assurance='container', enforced=['network_disabled'], granted=['process.exec']),
               outputs={'result': 2})
    if case == 'missing_image':
        del row['provenance']['native_runner_image']
    elif case == 'different_image':
        row['provenance']['native_runner_image'] = 'sha256:' + 'c' * 64
    elif case == 'missing_container':
        row['effects']['assurance'] = 'trusted_local'
    else:
        row['effects']['enforced'] = []
    with pytest.raises(ValueError):
        cc_exact_patch._check_receipt(row, row['release'], 'reserve', {'argument': 2}, {'result': 2},
                                      ['process.exec'], native_runner_image=runner)
