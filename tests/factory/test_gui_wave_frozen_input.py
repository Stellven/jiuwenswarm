"""CPU-only coverage using the real Intent reader and Factory artifact store."""
import asyncio
import copy
import hashlib
import json
import subprocess
import sys

import pytest
import yaml

from jiuwenswarm.factory import ai_planner, gui_wave_frozen_input as frozen, intent_compiler, requirements
from jiuwenswarm.factory.node_check import CheckError, NodeChecks
from jiuwenswarm.factory.store import PersistenceFailed


EXAMPLE = intent_compiler.compiler_cli().parent / 'examples' / 'muse-nvfp4-preload'
INTENT_ID = 'intent-20260101T000000Z-abcdef'
PROFILE = '# CUDA operation profile\n\n' + ('kernel α 🧪\n' * 1120) + 'last kernel é\n'


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _cli(*args, check=True):
    return subprocess.run([sys.executable, '-B', str(intent_compiler.compiler_cli()), *map(str, args)],
                          check=check, capture_output=True, encoding='utf-8', timeout=30)


def _read_path(work, suffix):
    return work / 'extracted_docs' / f'{frozen.RESOURCE}.{suffix}.json'


def _compile(tmp_path, profile, *, read_required=True, max_bytes=frozen.LIMIT, historical_reads=False, before_decision=None):
    source = tmp_path / 'profile.md'
    source.write_bytes(profile.encode('utf-8'))
    work = tmp_path / INTENT_ID
    prompts = []
    request = json.loads((EXAMPLE / 'request.json').read_bytes())

    async def invoke(prompt, _):
        prompts.append(prompt)
        if historical_reads:
            for item in json.loads(_read_path(work, 'chunks').read_bytes())['chunks']:
                # Historical native semantics: one character marks a whole chunk as read.
                _cli('read-doc', '--work-dir', work, frozen.RESOURCE, '--offset', item['char_range'][0], '--limit', 1)
        if before_decision is not None:
            before_decision(work)
        return {'text': (EXAMPLE / 'decision.yaml').read_text(encoding='utf-8')}

    status = asyncio.run(intent_compiler.compile_intent(
        request['description'], work, rounds=1 if read_required or historical_reads else 0, invoke=invoke,
        docs=[dict(id=frozen.RESOURCE, path=source, role=frozen.ROLE)],
        required_document_reads={frozen.RESOURCE: max_bytes} if read_required else None,
    ))
    return source, work, prompts, status


def _planned(intent):
    plan = requirements.to_contract(intent)
    plan['extensions']['factory.node-contracts'] = {'nodes': [
        dict(node_id=frozen.NODE, kind='inspect', inputs=[{'name': 'profile', 'from': f'contract:{frozen.RESOURCE}'}]),
    ]}
    return plan


def _create_task(store):
    store.create_task(dict(task_id='profile-task', objective='Retain the profile',
                           operator_labels={'source_intent_id': INTENT_ID}))
    return 'profile-task'


WIDE_HEADING = '# é' + 'a' * (frozen.LIMIT - len('# é'.encode()))


@pytest.mark.parametrize('profile', ['# CUDA profile\n\nQuick α fixture.\n', PROFILE, WIDE_HEADING],
                         ids=['inline', 'chunked', '32k-unicode-heading'])
def test_required_full_native_read_reaches_prompt_and_store(tmp_path, store, profile):
    source, work, prompts, status = _compile(tmp_path, profile)
    assert status['state'] == 'succeeded', status
    assert len(prompts) == 1
    assert f'## Required Intent document ({frozen.RESOURCE})\n{profile}' in prompts[0]
    receipt = _read_path(work, 'full-read').read_bytes()
    native = _cli('read-doc', '--work-dir', work, frozen.RESOURCE, '--full-receipt', frozen.LIMIT)
    header, body = native.stdout.splitlines()
    assert receipt == (header + '\n').encode()
    assert json.loads(body) == profile
    assert json.loads(receipt)['read_byte_ranges'] == [[0, len(source.read_bytes())]]
    assert status['required_document_receipts'] == {frozen.RESOURCE: _sha(receipt)}
    assert not _read_path(work, 'read').exists()

    raw = (work / 'contract.yaml').read_bytes()
    intent = yaml.safe_load(raw)
    assert ai_planner.admit_contract(intent, raw_contract_yaml=raw)['admitted']
    prepared = frozen.prepare_profile(source, work, intent, _planned(intent), source_checkpoint='ready')
    task = _create_task(store)
    refs = frozen.retain_profile(store, task, prepared, expected_checkpoint=prepared.checkpoint)
    assert refs['intent_read_origin'] == 'authored'
    before = store.dump(task)
    assert frozen.retain_profile(store, task, prepared, expected_checkpoint=prepared.checkpoint) == refs
    assert store.dump(task) == before
    assert store.artifact_bytes(task, refs['artifact_id']) == source.read_bytes()
    assert store.artifact_bytes(task, refs['intent_read_artifact_id']) == receipt
    assert store.read(task, refs['observation_id'])['source_artifacts'] == [
        refs['artifact_id'], refs['intent_read_artifact_id'],
    ]
    with pytest.raises(CheckError, match='is not linked'):
        NodeChecks(store)._linked_evidence(
            store.get_task(task), dict(node_id=frozen.NODE, node_contract=frozen.NODE, kind='inspect'),
            {'evidence_ids': [refs['observation_id']]},
        )
    assert str(tmp_path) not in json.dumps(refs)
    altered = dict(json.loads(receipt), read_byte_ranges=[[False, len(source.read_bytes())]])
    _read_path(work, 'full-read').write_text(json.dumps(altered) + '\n', encoding='utf-8')
    rejected = _cli('verify', '--work-dir', work, '--strict-docs', check=False)
    assert rejected.returncode != 0
    assert '[INGESTION_GUARD]' in rejected.stdout


def test_utf8_byte_budget_stops_before_model(tmp_path):
    profile = WIDE_HEADING + '!'
    assert len(profile.encode()) == frozen.LIMIT + 1
    _, work, prompts, status = _compile(tmp_path, profile)
    assert status['state'] == 'failed'
    assert not prompts
    assert not _read_path(work, 'full-read').exists()
    assert _cli('read-doc', '--work-dir', work, frozen.RESOURCE, '--full-receipt', frozen.LIMIT,
                check=False).returncode == 1


@pytest.fixture
def historical(tmp_path):
    source, work, prompts, status = _compile(tmp_path, PROFILE, read_required=False, historical_reads=True)
    assert len(prompts) == 1 and status['state'] == 'succeeded', status
    chunks = _read_path(work, 'chunks')
    extracted = json.loads(chunks.read_bytes())
    receipt = _read_path(work, 'read')
    old = json.loads(receipt.read_bytes())
    assert old['read_chunks'] == [item['chunk_id'] for item in extracted['chunks']]
    assert 'read_byte_ranges' not in old
    intent = requirements.load(work / 'contract.yaml')
    return source, work, intent, _planned(intent), receipt


def test_legacy_one_character_receipt_needs_native_reread_and_preserves_links(historical, store):
    source, work, intent, plan, old_file = historical
    original = old_file.read_bytes()
    old_id = f'intent-profile-read:{_sha(original)}'
    profile_id = f'frozen-cuda-op-profile:{_sha(source.read_bytes())}'
    task = _create_task(store)
    store.put_artifact(task, old_id, original, 'application/json', None)
    store.put_artifact(task, profile_id, source.read_bytes(), 'text/markdown', None)
    old_observation = store.append_observation(
        task, dict(obs_id='historical-link', source_artifacts=[profile_id, old_id]),
    )
    baseline = store.dump(task)
    previous_status = (work / 'status.json').read_bytes()
    with pytest.raises(ValueError, match='existing read receipt'):
        asyncio.run(intent_compiler.compile_intent(
            'Try to reuse the Intent run', work, required_document_reads={frozen.RESOURCE: frozen.LIMIT},
        ))
    assert (work / 'status.json').read_bytes() == previous_status
    assert old_file.read_bytes() == original
    with pytest.raises(ValueError, match='requires a full native Intent read'):
        frozen.prepare_profile(source, work, intent, plan, source_checkpoint='paused')
    assert store.dump(task) == baseline

    prepared = frozen.prepare_profile(source, work, intent, plan, source_checkpoint='paused', reread_legacy=True)
    assert not _read_path(work, 'full-read').exists()
    assert store.dump(task) == baseline
    newer = frozen.prepare_profile(source, work, intent, plan, source_checkpoint='changed', reread_legacy=True)
    with pytest.raises(ValueError, match='checkpoint changed'):
        frozen.retain_profile(store, task, newer, expected_checkpoint=prepared.checkpoint)
    assert store.dump(task) == baseline
    refs = frozen.retain_profile(store, task, prepared, expected_checkpoint=prepared.checkpoint)
    assert refs['intent_read_origin'] == 'historical_reread'
    assert refs['artifact_id'] == profile_id
    assert refs['historical_read_artifact_id'] == old_id
    assert refs['intent_read_artifact_id'] != old_id
    assert store.read(task, old_observation['obs_id']) == old_observation
    assert store.artifact_bytes(task, old_id) == old_file.read_bytes() == original
    assert json.loads(store.artifact_bytes(task, refs['intent_read_artifact_id']))['read_byte_ranges'] == [
        [0, len(source.read_bytes())],
    ]


@pytest.mark.parametrize('altered', ['source', 'ground', 'chunks', 'partial', 'planner', 'late-source'])
def test_altered_pins_and_partial_coverage_fail_closed(historical, store, altered):
    source, work, intent, plan, _ = historical
    task = _create_task(store)
    baseline = store.dump(task)
    kwargs = dict(source_checkpoint='paused', reread_legacy=True)
    if altered == 'source':
        source.write_bytes(source.read_bytes().replace(b'kernel', b'Kernel', 1))
    elif altered == 'ground':
        ground_path = work / 'ground.yaml'
        packet = yaml.safe_load(ground_path.read_bytes())
        packet['request']['workspace_resources']['documents'][0]['sha256'] = '0' * 64
        ground_path.write_text(yaml.safe_dump(packet), encoding='utf-8')
    elif altered == 'chunks':
        chunks = _read_path(work, 'chunks')
        chunks.write_bytes(chunks.read_bytes().replace(b'kernel', b'Kernel', 1))
    elif altered == 'partial':
        _, receipt = intent_compiler.read_full_document(work, frozen.RESOURCE)
        native = json.loads(receipt)
        offset = source.read_bytes().index('α'.encode())
        native['read_byte_ranges'] = [[0, offset + 1], [offset + 2, len(source.read_bytes())]]
        _read_path(work, 'full-read').write_text(json.dumps(native), encoding='utf-8')
    elif altered == 'planner':
        plan['inputs'][frozen.RESOURCE]['size'] += 1
    if altered == 'late-source':
        profile = frozen.prepare_profile(source, work, intent, plan, **kwargs)
        source.write_bytes(source.read_bytes() + b'\n')
        with pytest.raises(ValueError, match='source changed'):
            frozen.retain_profile(store, task, profile, expected_checkpoint=profile.checkpoint)
    else:
        with pytest.raises(ValueError, match='profile'):
            frozen.prepare_profile(source, work, intent, plan, **kwargs)
    assert store.dump(task) == baseline


def test_custody_rolls_back_on_commit_failure(historical, store):
    source, work, intent, plan, _ = historical
    task = _create_task(store)
    profile = frozen.prepare_profile(source, work, intent, plan, source_checkpoint='paused', reread_legacy=True)
    baseline = store.dump(task)

    def fault(stage):
        if stage == 'before_commit':
            raise OSError('fixture commit failure')

    store.fault = fault
    with pytest.raises(PersistenceFailed):
        frozen.retain_profile(store, task, profile, expected_checkpoint=profile.checkpoint)
    assert store.dump(task) == baseline
    assert not any(path.is_file() for path in (store.home / 'artifacts').rglob('*'))


def test_strict_verify_rejects_changed_request_pin_before_publication(tmp_path):
    _, work, _, status = _compile(tmp_path, PROFILE)
    assert status['state'] == 'succeeded', status
    pins = [work / 'ground.yaml', _read_path(work, 'chunks'), _read_path(work, 'full-read')]
    before = [path.read_bytes() for path in pins]
    request = work / 'request.json'
    doc = json.loads(request.read_bytes())
    doc['workspace_resources']['documents'][0]['sha256'] = 'b' * 64
    request.write_text(json.dumps(doc), encoding='utf-8')
    original_contract = (work / 'contract.yaml').read_bytes()
    proc = _cli('verify', '--work-dir', work, '--strict-docs', check=False)
    assert proc.returncode == 1 and '[INGESTION_GUARD]' in proc.stdout
    assert 'CONTRACT READY' not in proc.stdout
    assert (work / 'contract.yaml').read_bytes() == original_contract
    assert [path.read_bytes() for path in pins] == before


def test_strict_verify_assembles_from_the_checked_request_snapshot(tmp_path):
    _, work, _, status = _compile(tmp_path, PROFILE)
    assert status['state'] == 'succeeded', status
    contract = work / 'contract.yaml'
    before = contract.read_bytes()
    # Run the real CLI with a filesystem change between the guard and assembly.
    after_guard = '''
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(sys.argv.pop(1)).parent))
import intent_compile

guard = intent_compile._ingestion_guard
def change_request(work, *args):
    result = guard(work, *args)
    request = work / 'request.json'
    doc = json.loads(request.read_bytes())
    doc['workspace_resources']['documents'][0]['sha256'] = 'b' * 64
    request.write_text(json.dumps(doc), encoding='utf-8')
    return result

intent_compile._ingestion_guard = change_request
raise SystemExit(intent_compile.main())
'''
    proc = subprocess.run([sys.executable, '-B', '-c', after_guard, str(intent_compiler.compiler_cli()),
                           'verify', '--work-dir', str(work), '--strict-docs'],
                          capture_output=True, encoding='utf-8', timeout=30)
    assert proc.returncode == 0 and 'CONTRACT READY' in proc.stdout, proc.stderr
    assert contract.read_bytes() == before


def test_full_read_rejects_oversized_extract_metadata(tmp_path):
    _, work, _, status = _compile(tmp_path, WIDE_HEADING)
    assert status['state'] == 'succeeded', status
    chunks = _read_path(work, 'chunks')
    with chunks.open('ab') as output:
        output.write(b' ' * (intent_compiler.FULL_DOCUMENT_MAX_CHUNKS_BYTES - chunks.stat().st_size + 1))
    proc = _cli('read-doc', '--work-dir', work, frozen.RESOURCE, '--full-receipt', frozen.LIMIT, check=False)
    assert proc.returncode == 1 and not proc.stdout


def test_stale_sidecars_do_not_gate_legacy_allow_undigested(tmp_path):
    _, work, _, status = _compile(tmp_path, PROFILE)
    assert status['state'] == 'succeeded', status
    ground = work / 'ground.yaml'
    ground.write_bytes(ground.read_bytes() + b'\n')
    sidecar = _read_path(work, 'full-read')
    unrelated = sidecar.with_name('unrelated.full-read.json')
    unrelated.write_bytes(sidecar.read_bytes())
    before = [path.read_bytes() for path in (sidecar, unrelated)]
    contract = work / 'contract.yaml'
    old_contract = contract.read_bytes()
    proc = _cli('verify', '--work-dir', work, '--allow-undigested-docs', check=False)
    assert proc.returncode == 0 and 'CONTRACT READY' in proc.stdout
    assert contract.read_bytes() == old_contract
    assert [path.read_bytes() for path in (sidecar, unrelated)] == before


def test_matching_native_bytes_do_not_prove_a_ground_only_handoff(tmp_path):
    source, work, prompts, status = _compile(tmp_path, '# Small doc\nmultibyte é\n', read_required=False)
    assert status['state'] != 'succeeded' and not prompts
    _, receipt = intent_compiler.read_full_document(work, frozen.RESOURCE)
    path = _read_path(work, 'full-read')
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(receipt)
    intent = requirements.load(EXAMPLE / 'contract.yaml')
    intent['workspace_resources'] = json.loads((work / 'request.json').read_bytes())['workspace_resources']
    with pytest.raises(ValueError, match='accepted Intent'):
        frozen.prepare_profile(source, work, intent, _planned(intent), source_checkpoint='approved')


def test_historical_chunk_id_must_exist_in_the_pinned_extract(historical):
    source, work, intent, plan, old_file = historical
    old = json.loads(old_file.read_bytes())
    old_file.write_text(json.dumps(dict(old, read_chunks=['C999'])), encoding='utf-8')
    with pytest.raises(ValueError, match='Historical receipt'):
        frozen.prepare_profile(source, work, intent, plan, source_checkpoint='paused', reread_legacy=True)


def test_foreign_planner_engine_revision_is_rejected(historical):
    source, work, intent, plan, _ = historical
    foreign = copy.deepcopy(plan)
    foreign['subject']['engine']['revision'] = 'a' * 40
    with pytest.raises(ValueError, match='Planner engine'):
        frozen.prepare_profile(source, work, intent, foreign, source_checkpoint='paused', reread_legacy=True)


def test_same_size_corrupt_blob_is_not_adopted(historical, store):
    source, work, intent, plan, _ = historical
    task = _create_task(store)
    profile = frozen.prepare_profile(source, work, intent, plan, source_checkpoint='paused', reread_legacy=True)
    existing = store.put_artifact('t', 'original-profile', profile.data, 'text/markdown', None)
    blob = store.home / existing['location']
    corrupt = b'!' + profile.data[1:]
    blob.write_bytes(corrupt)
    target = store.dump(task)
    with pytest.raises(PersistenceFailed, match='Artifact integrity check failed'):
        frozen.retain_profile(store, task, profile, expected_checkpoint=profile.checkpoint)
    assert blob.read_bytes() == corrupt
    assert store._get('artifacts', 't', 'original-profile') == existing
    assert store.dump(task) == target


def test_authored_intent_cannot_publish_after_required_receipt_disappears(tmp_path):
    # Inline documents have no legacy chunk guard to accidentally catch this.
    _, work, prompts, status = _compile(
        tmp_path, '# Small doc\nmultibyte é\n', before_decision=lambda work: _read_path(work, 'full-read').unlink(),
    )
    assert len(prompts) == 1
    assert status['state'] == 'failed'
    assert '[INGESTION_GUARD]' in status['last_error']
    assert not (work / 'contract.yaml').exists()


def test_authored_receipt_digest_must_match_status_even_with_legacy_opt_in(tmp_path):
    source, work, _, status = _compile(tmp_path, PROFILE)
    assert status['state'] == 'succeeded', status
    status['required_document_receipts'] = {frozen.RESOURCE: 'a' * 64}
    (work / 'status.json').write_text(json.dumps(status), encoding='utf-8')
    intent = requirements.load(work / 'contract.yaml')
    with pytest.raises(ValueError, match='receipt differs from the accepted Intent status'):
        frozen.prepare_profile(source, work, intent, _planned(intent), source_checkpoint='approved', reread_legacy=True)


def test_approved_task_revision_and_planner_contract_are_checked_at_retention(historical, store):
    source, work, intent, plan, _ = historical
    raw = (json.dumps(plan, indent=2, ensure_ascii=False) + '\n').encode()
    contract_path = store.home / 'approved.json'
    contract_path.write_bytes(raw)
    task_id = 'approved-task'
    task = store.create_task(dict(task_id=task_id, objective='Retain the profile', contract_id=contract_path.name,
                                  constraints={'contract_sha256': _sha(raw)},
                                  operator_labels={'source_intent_id': INTENT_ID}))
    kwargs = dict(source_checkpoint='paused', reread_legacy=True, task=task)
    prepared = frozen.prepare_profile(source, work, intent, plan, **kwargs)
    frozen.retain_profile(store, task_id, prepared, expected_checkpoint=prepared.checkpoint)
    before = store.dump(task_id)
    foreign = dict(plan, contract_id='different-contract')
    foreign_profile = frozen.prepare_profile(source, work, intent, foreign, **kwargs)
    with pytest.raises(ValueError, match='approved Store task contract'):
        frozen.retain_profile(store, task_id, foreign_profile, expected_checkpoint=foreign_profile.checkpoint)
    assert store.dump(task_id) == before

    with store._transaction():
        store._db.execute('UPDATE tasks SET revision=revision+1 WHERE task_id=?', (task_id,))
    before = store.dump(task_id)
    with pytest.raises(ValueError, match='task checkpoint changed'):
        frozen.retain_profile(store, task_id, prepared, expected_checkpoint=prepared.checkpoint)
    assert store.dump(task_id) == before
