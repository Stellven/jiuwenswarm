"""Quantized packs on the wire (pack_parts.py): shards as header + data parts, reassembly at the lab manager, the
delta plan, and a two-machine delivery where a metadata-only requant moves only header bytes and a dropped part
upload resumes. Tiny synthetic GGUF packs (the weight pack compiler's fixture); no model, no GPU."""
import hashlib
import json
from pathlib import Path
import sys

import pytest

from jiuwenswarm.factory import lab_http, pack_parts, release
from jiuwenswarm.factory.blobstore import BlobStore
from jiuwenswarm.factory.lab_http import RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/ccs/weight_pack_compiler/tests'))
import wpc_gguf_fixture as fx  # noqa: E402

from test_lab_build import RECIPES, repo  # noqa: F401,E402  (fixture)
from test_lab_release import FACTORY, factory, server  # noqa: F401,E402  (fixtures)

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='the lab side uses POSIX hard links')


def q2_pack(directory, file_type=10, down='q2_k'):
    """A two-shard Q2 pack; ``file_type`` changes only the metadata, ``down`` the tensor data of the routed down
    experts (layer 0 in shard 1, layers 1-2 in shard 2)."""
    directory.mkdir(parents=True, exist_ok=True)
    overrides = {f'blk.{n}.ffn_down_exps.weight': down for n in range(fx.N_LAYER)}
    return fx.write_pack(directory / 'muse-q2', fx.layout(expert_type='q2_k', overrides=overrides),
                         {'general.file_type': file_type})


def test_parts_split_a_shard_at_its_data_section_and_reassemble_only_when_the_digest_matches(tmp_path):
    shard = q2_pack(tmp_path / 'a')[0]
    head = pack_parts.header(shard)
    assert head['data_offset'] % head['alignment'] == 0 and head['tensors'][0][0] == 'token_embd.weight'
    found = pack_parts.parts_of(shard)
    data = shard.read_bytes()
    assert found['sha256'] == hashlib.sha256(data).hexdigest() and found['size'] == len(data)
    header_part, data_part = found['parts']
    assert header_part['size'] == head['data_offset'] == data_part['offset']
    assert data_part['sha256'] == hashlib.sha256(data[head['data_offset']:]).hexdigest()
    with pack_parts.Slice(shard, data_part['offset'], data_part['size']).open() as stream:
        stream.seek(10)
        assert stream.read(5) == data[head['data_offset'] + 10:head['data_offset'] + 15]

    store = BlobStore(tmp_path / 'lab')
    member = dict(name=shard.name, sha256=found['sha256'], size=found['size'], parts=found['parts'])
    assert pack_parts.assemble(store, member) is False  # nothing yet
    store.put_file(pack_parts.Slice(shard, 0, header_part['size']), header_part['sha256'])
    assert pack_parts.assemble(store, member) is False  # data part still missing
    store.put_file(pack_parts.Slice(shard, data_part['offset'], data_part['size']), data_part['sha256'])
    assert pack_parts.assemble(store, member) is True and store.verify(member['sha256'], member['size'])

    liar = dict(member, sha256='0' * 64)
    with pytest.raises(pack_parts.PackError, match='do not hash'):
        pack_parts.assemble(store, liar)
    assert not store.has('0' * 64)


def test_the_plan_names_what_moves_and_why(tmp_path):
    old = q2_pack(tmp_path / 'old')
    meta_only = q2_pack(tmp_path / 'meta', file_type=11)
    retyped = q2_pack(tmp_path / 'retyped', down='iq2_xxs')
    held = set()
    for path in old:
        found = pack_parts.parts_of(path)
        held |= {found['sha256'], *(p['sha256'] for p in found['parts'])}

    def members(paths):
        return [dict(name=p.name, **pack_parts.parts_of(p)) for p in paths]

    same = pack_parts.plan(members(old), held)
    assert same['bytes_to_send'] == 0 and {r['status'] for r in same['shards']} == {'have'}
    headers = {p.name: pack_parts.header(p) for p in old}
    meta = pack_parts.plan(members(meta_only), held, headers, {p.name: pack_parts.header(p) for p in meta_only})
    assert [r['status'] for r in meta['shards']] == ['header', 'header']
    assert meta['bytes_to_send'] == sum(pack_parts.header(p)['data_offset'] for p in meta_only)
    assert meta['shards'][0]['metadata_changed'] == ['general.file_type'] and meta['shards'][0]['tensors_changed'] == []
    data = pack_parts.plan(members(retyped), held, headers, {p.name: pack_parts.header(p) for p in retyped})
    assert all(r['status'] == 'new' for r in data['shards'])  # the down experts change in both shards
    assert data['shards'][1]['tensors_changed'] == ['blk.1.ffn_down_exps.weight', 'blk.2.ffn_down_exps.weight']


def test_two_machines_a_metadata_only_requant_moves_only_header_bytes_and_a_dropped_part_resumes(
        factory, server, tmp_path, monkeypatch):  # noqa: F811
    store, root, base = factory
    url, served = server
    manager = LabManager(store, RemoteMailbox(url, FACTORY, cache=tmp_path / 'fcache', retries=3))

    def send(paths, key):
        sealed = manager.release('lt', pack_files=paths, shard_parts=True)
        assert all(m.get('parts') for m in sealed['document']['pack']['members'])
        package = dict(schema='factory.lab-package/1', release=dict(digest=sealed['release_digest'],
                                                                    document=sealed['document']))
        request = 'labreq-' + hashlib.sha256(key.encode()).hexdigest()[:24]
        manager.mailbox.open_request(request, package)
        moved = manager._push_release('lt', request, package)
        lab = BlobStore(served / 'blobs')
        for member in sealed['document']['pack']['members']:  # whole shards installed and verified on the lab
            assert lab.verify(member['sha256'], member['size'])
        return sealed, moved

    first_pack = q2_pack(tmp_path / 'v1')
    sealed, first = send(first_pack, 'first')
    assert first['sent_bytes'] == sum(p.stat().st_size for p in first_pack) + sealed['document']['run_record']['size']
    assert first['assembled'] == 2

    again_sealed, again = send(first_pack, 'again')  # the lab holds both shards whole: nothing moves
    assert again['sent_bytes'] == 0 and 'assembled' not in again

    meta_pack = q2_pack(tmp_path / 'v2', file_type=11)
    _, meta = send(meta_pack, 'meta')  # every shard has new bytes, but only the header parts move
    assert meta['sent_bytes'] == sum(pack_parts.header(p)['data_offset'] for p in meta_pack)
    assert meta['sent_bytes'] < sum(p.stat().st_size for p in meta_pack) / 20 and meta['assembled'] == 2

    # A connection drop during the data part of a changed shard: the next push resumes from the staged bytes.
    monkeypatch.setattr(lab_http, 'CHUNK', 4 << 10)
    changed = q2_pack(tmp_path / 'v3', down='iq2_xxs')
    sealed = manager.release('lt', pack_files=changed, shard_parts=True)
    package = dict(schema='factory.lab-package/1', release=dict(digest=sealed['release_digest'], document=sealed['document']))
    request = 'labreq-' + 'd' * 24
    manager.mailbox.open_request(request, package)
    member = sealed['document']['pack']['members'][1]
    data_part = member['parts'][1]
    with pack_parts.Slice(changed[1], data_part['offset'], data_part['size']).open() as stream:
        Mailbox(served).blob_receive(request, data_part['sha256'], data_part['size'], 0, stream, 8 << 10)
    resumed = manager._push_release('lt', request, package)
    expected = sum(p.stat().st_size for p in changed) - (8 << 10)
    assert resumed['sent_bytes'] == expected and resumed['assembled'] == 2
    admitted = release.admit(sealed['document'], sealed['release_digest'], BlobStore(served / 'blobs'), verify=True)
    assert admitted['decision'] == 'admitted', admitted['problems']
    assert json.dumps(sealed['document']).find(str(tmp_path)) == -1  # no factory path leaves the factory


def test_shard_parts_are_on_by_default_and_the_agent_api_takes_the_switch(factory, tmp_path):  # noqa: F811
    from jiuwenswarm.factory.lab_manager import dispatch
    store, _, _ = factory
    pack = q2_pack(tmp_path / 'p')
    assert all(m.get('parts') for m in LabManager(store).release('lt', pack_files=pack)['document']['pack']['members'])
    off = dispatch(store, 'lt', 'release', dict(pack_files=[str(p) for p in pack], shard_parts=False))
    document = json.loads(store.artifact_bytes('lt', 'release:' + off['release_digest']))
    assert not any(m.get('parts') for m in document['pack']['members'])


def test_concurrent_uploads_assemble_each_shard_once(tmp_path, monkeypatch):
    """Upload threads finishing parts at once: one assembles a shard, the others neither repeat nor wait for it;
    blobs_missing waits for it and then answers."""
    import threading
    import time
    shard = q2_pack(tmp_path / 'a')[0]
    found = pack_parts.parts_of(shard)
    member = dict(name=shard.name, sha256=found['sha256'], size=found['size'], parts=found['parts'])
    box = Mailbox(tmp_path / 'lab')
    monkeypatch.setattr(Mailbox, 'package', lambda self, request_id: {'release': {'document': {'pack': {'members': [member]}}}})
    for part in found['parts']:
        box.blobs.put_file(pack_parts.Slice(shard, part['offset'], part['size']), part['sha256'])
    calls, real = [], pack_parts.assemble

    def slow(store, item):
        calls.append(item['name'])
        time.sleep(0.3)
        return real(store, item)
    monkeypatch.setattr(pack_parts, 'assemble', slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(box.assemble_shards('r', wait=False))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert calls == [shard.name]  # one assembly, three skips
    assert sorted(map(len, results)) == [0, 1, 1, 1]
    assert box.assemble_shards('r') == [] and calls == [shard.name] and box.blobs.verify(member['sha256'], member['size'])


def test_pinning_a_release_pins_its_shard_parts(tmp_path):
    from jiuwenswarm.factory import cleanup
    pack = q2_pack(tmp_path / 'p')
    section, _ = release.pack_section(pack, parts=True)
    document = tmp_path / 'release.json'
    document.write_text(json.dumps({'document': {'pack': section}}))
    store = tmp_path / 'blobs'
    assert cleanup.main(['pin', '--store', str(store), 'r1', '--release', str(document)]) == 0
    pinned = BlobStore(store).pinned()[0]
    parts = {p['sha256'] for m in section['members'] for p in m['parts']}
    assert parts and parts <= pinned and {m['sha256'] for m in section['members']} <= pinned
