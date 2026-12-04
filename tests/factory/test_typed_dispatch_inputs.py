import hashlib
import json

import pytest

from jiuwenswarm.factory import dispatch_inputs, final_binding
from jiuwenswarm.factory.store import Store

TASK = 'typed-dispatch'
MEDIA = 'application/json'


def enroll(store, name, value, kind='operator', *, trusted=True, key=None):
    data = json.dumps(value, sort_keys=True).encode()
    item = store.put_artifact(TASK, name, data, MEDIA, None)
    observation = store.append_observation(TASK, dict(kind='operator_input',
        source_artifacts=[item['artifact_id']],
        host_run={'by': 'operator'} if trusted else {},
        values=dict(key=key or name, artifact_id=item['artifact_id'],
                    sha256=item['sha256'], bytes=item['size'])))
    return dict(binding=kind, media_type=MEDIA, size=item['size'], sha256=item['sha256']), observation


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path) as result:
        result.create_task(dict(task_id=TASK, objective='Prove digest-bound inputs'))
        yield result


def test_input_resolution_by_key_or_exact_sha_and_preserves_old_identity(store):
    declared, first = enroll(store, 'physical-reference', {'evidence': 'native'}, key='logical_name')
    pin = dispatch_inputs.resolve(store, TASK, 'logical_name', declared)
    assert pin['observation_id'] == first['obs_id']
    assert dispatch_inputs.resolve(store, TASK, 'another_name', declared) == pin
    enroll(store, 'matching-later-copy', {'evidence': 'native'}, key='logical_name')
    assert dispatch_inputs.resolve(store, TASK, 'logical_name', declared) == pin


def test_untrusted_enrollment_and_wrong_digest_or_payload_fail_closed(store):
    declared, _ = enroll(store, 'untrusted', {'evidence': 'model claim'}, trusted=False)
    with pytest.raises(ValueError, match='no host-enrolled'):
        dispatch_inputs.resolve(store, TASK, 'untrusted', declared)
    good, _ = enroll(store, 'approved', {'evidence': 'native'})
    with pytest.raises(ValueError, match='digest, size or media'):
        dispatch_inputs.resolve(store, TASK, 'approved', dict(good, sha256='0' * 64))
    artifact = store._get('artifacts', TASK, 'approved')
    (store.home / artifact['location']).write_bytes(b'broken')
    with pytest.raises(ValueError, match='failed byte verification'):
        dispatch_inputs.resolve(store, TASK, 'approved', good)


def pack_artifacts(store, monkeypatch, wrong=None):
    pack = store.home / 'agent-workspace' / 'pack'
    pack.mkdir(parents=True)
    model = pack / 'sample.gguf'
    body = b'fixture pack bytes'
    model.write_bytes(body)
    monkeypatch.setattr(dispatch_inputs, 'readonly_path', lambda path: wrong != 'writable')
    members = [dict(name=model.name, size=len(body), sha256=hashlib.sha256(body).hexdigest())]
    manifest, _ = enroll(store, 'manifest', dict(repo='examples/pack', revision='a' * 40, members=members),
                         'publisher_manifest')
    inventory_members = members if wrong != 'receiver' else [dict(members[0], sha256='b' * 64)]
    inventory, _ = enroll(store, 'inventory', dict(format='factory.receiver-pack-inventory/1',
        publisher_manifest_sha256=manifest['sha256'], receiver='spark', request_id='accepted-request',
        missing=[], members=inventory_members), 'receiver_inventory')
    locator, _ = enroll(store, 'locator', dict(format='factory.readonly-pack-locator/1',
        publisher_manifest_sha256=manifest['sha256'], receiver_inventory_sha256=inventory['sha256'],
        workspace_path='pack', members=members, file_identities={model.name: dispatch_inputs.file_identity(model)}),
        'readonly_pack_locator')
    inputs = {k:dict(enrollment=dispatch_inputs.resolve(store, TASK, k, decl))
              for k,decl in [('manifest', manifest), ('inventory', inventory), ('locator', locator)]}
    if wrong == 'weight':
        model.unlink()
        model.write_bytes(b'wrong model bytes!')
        assert model.stat().st_size == len(body)
    return inputs


def test_checked_pack_joins_publisher_receiver_and_immutable_location(store, monkeypatch):
    scope = dispatch_inputs.pack_scope(store, TASK, pack_artifacts(store, monkeypatch))
    assert scope['workspace_path'] == 'pack'
    assert scope['operation'] == dispatch_inputs.PACK_CAPABILITY


@pytest.mark.parametrize(('wrong', 'message'), [
    ('receiver', 'receiver custody'), ('weight', 'identity or size changed'), ('writable', 'read-only directory')])
def test_bad_pack_never_becomes_dispatchable(store, monkeypatch, wrong, message):
    with pytest.raises(ValueError, match=message):
        dispatch_inputs.pack_scope(store, TASK, pack_artifacts(store, monkeypatch, wrong))


def test_stale_generation_or_changed_enrollment_rejects_signed_binding(store, monkeypatch):
    old = dict(format=final_binding.BINDING_FORMAT, node_id='stage', generation=1,
               releases={}, dependencies=[], inputs={'pack': {'enrollment': {'sha256': 'a' * 64}}})
    changed = dict(old, generation=2, inputs={'pack': {'enrollment': {'sha256': 'b' * 64}}})
    monkeypatch.setattr(final_binding, '_bind', lambda *args, **kwargs: changed)
    with pytest.raises(ValueError, match='generation.*input pack'):
        final_binding.require_binding_current(store, TASK, 'stage', old)


def test_actor_can_call_only_read_only_inspection_on_pinned_pack(store, monkeypatch):
    import struct

    from jiuwenswarm.ccv2.ccv2 import CCError, Host
    from jiuwenswarm.factory import node_worker, scheduler_actions

    root = node_worker.Path(node_worker.__file__).with_name('ccs')
    workspace = store.home / 'agent-workspace'
    workspace.mkdir()
    pack = workspace / 'pack'
    pack.mkdir()
    first = pack / 'fixture.gguf'
    first.write_bytes(struct.pack('<4sIQQ', b'GGUF', 3, 0, 0) + b'\0' * 8)
    body = first.read_bytes()
    release = Host(store.home / 'ccstore').prepare(root / 'weight_pack_compiler')
    custody = dict(workspace_path='pack', publisher_repo='examples/pack', publisher_revision='a' * 40,
                   operation=dispatch_inputs.PACK_CAPABILITY,
                   members=[dict(name=first.name, size=len(body), sha256=hashlib.sha256(body).hexdigest())])
    binding = dict(digest='test-bound-dispatch', inputs={}, releases={dispatch_inputs.PACK_CC: {'release': release}},
                   pack_inspection=custody)
    monkeypatch.setattr(final_binding, 'frozen_binding', lambda *_: binding)
    monkeypatch.setattr(final_binding, 'require_binding_current', lambda *_: None)
    monkeypatch.setattr(final_binding, 'require_final',
                        lambda *args, **kwargs: {'final': dict(node_id='stage', authority_ceiling={
                            'effects':['workspace.read'], 'workspace':'read'})})
    monkeypatch.setattr(scheduler_actions, 'require_running', lambda *_: None)
    catalog = node_worker.actor_catalog([root], store.home / 'ccstore', ['workspace.read'],
                                        workspace, store.home, TASK, 'stage')
    host = catalog.host
    assert list(host.describe(release)['capabilities']) == ['inspect_pack']
    assert 'plan_recipe' not in host.describe(release)['capabilities']
    for blocked in ('publish_manifest', 'plan_recipe', 'verify_pack'):
        with pytest.raises(CCError, match=blocked):
            host.call(release, blocked, {'pack':str(first)})
    with pytest.raises(CCError, match='approved pack locator'):
        host.call(release, 'inspect_pack', {'pack':str(workspace / 'unapproved.gguf')})
    receipt = host.call(release, 'inspect_pack', {'pack':'pack'})
    assert receipt['state'] == 'succeeded' and receipt['outputs']['done']
    facts = receipt['factory_evidence']
    assert facts['candidate_output_ref'] == facts['observation_id']
    assert 'prerequisites linked by this observation' in facts['ref_usage']
    evidence = store.read(TASK, facts['candidate_output_ref'])
    assert evidence['host_run']['dispatch_digest'] == binding['digest']
    assert evidence['values']['members'] == custody['members']
    assert evidence['values']['invocation'] == {'caller_pack': 'pack', 'native_pack': str(first)}
