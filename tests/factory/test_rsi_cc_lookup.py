from copy import deepcopy
import json
import shutil
import sqlite3

import pytest
import yaml

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import cc_selection, rsi_cc_lookup, rsi_cc_requests, scheduler, scheduler_actions, scheduler_brief
from jiuwenswarm.factory.final_binding import release_digest
from jiuwenswarm.factory.store import NotFound, Store
from jiuwenswarm.factory.taskgraph import seed_plan
from test_cc_selection import CC as SELECTED_CC, POLICY, intake, verify
from test_node_finalize import CC, good_final, planned


def test_stored_runner_release_keeps_its_identity_in_lookup_and_dispatch(store):
    from jiuwenswarm.factory import final_binding

    bundle = scheduler_brief.ccs_root() / 'precision_lab'
    cc, op, image = 'engine.precision_lab', 'evaluate', 'python@sha256:' + 'a' * 64
    host = Host(store.home / 'ccstore')
    plain = host.prepare(bundle)
    release = host.prepare(bundle, native_runner=(op, image))
    assert plain != release
    declaration, folder = host.release(release)
    pinned = dict(release=release, folder=str(folder))
    expected = dict(pinned, version=declaration['version'])
    # This is the catalog root returned by the request registration.
    assert final_binding._releases(store, [cc], [folder.parent]) == {cc: expected}
    assert final_binding._releases(store, [cc], pins={cc: expected}) == {cc: expected}
    with Store.open_readonly(store.home) as reader:
        row = rsi_cc_lookup._row(reader, cc, 'node_final', 'final', release, None, [op], op, declaration['version'])
    assert row['release'] == release
    registration = dict(release=release, capabilities=[op], qualification={'native_runner_image': image})
    cc_selection.require_selected_runner(host.store, dict(pinned, native_runner_image=image), registration)
    # Older registrations could record a runner against the same source-only release.
    with pytest.raises(ValueError, match='requalification'):
        cc_selection.require_selected_runner(host.store, dict(release=plain, native_runner_image=image),
                                             dict(registration, release=plain))


def test_exact_lookup_uses_live_node_catalog_and_pages_without_writes(planned, tmp_path):
    root = scheduler_brief.ccs_root()
    for n in range(15):
        target = root / f'cc{n:02}'
        shutil.copytree(root / 'thing', target)
        manifest = target / 'cc.yaml'
        manifest.write_text(manifest.read_text().replace(CC, 'test.' + target.name))
    finding = planned.append_observation('pf', {'kind': 'diagnosis'})['obs_id']
    with Store.open_readonly(planned.home) as reader:
        def lookup(query):
            return rsi_cc_lookup.lookup(reader, 'pf', 'integrate', finding, query)
        first = lookup({})
        assert first['total'] > 12 and first['truncated'] and not first['cc_ids_truncated']
        assert 'test.cc14' in first['cc_ids']
        second = lookup({'offset': first['next_offset']})
        assert 'test.cc14' in {row['cc'] for row in second['candidates']}
        query = {'cc': 'test.cc14', 'operation': 'verify'}
        result = lookup(query)
        row, = result['candidates']
        assert result['next_offset'] is None and result['query'] == query
        assert row['release'] == release_digest(root / 'cc14')
        assert row['source'] == 'catalog' and row['evidence_id'] == 'sha256:' + row['release']
        assert row['operations'][0]['name'] == 'verify' and row['operations'][0]['description']
        assert 'folder' not in row and str(tmp_path) not in json.dumps(result)
        assert lookup({'operation': 'test.cc14.verify'})['total'] == 1
        assert lookup({'operation': 'verif'})['total'] == 0
        with pytest.raises(ValueError):
            lookup({'path': '/tmp/foreign-catalog'})
        with pytest.raises(ValueError):
            rsi_cc_lookup.lookup(reader, 'pf', 'wrong-node', finding, {})
        with pytest.raises(NotFound):
            rsi_cc_lookup.lookup(reader, 'pf', 'integrate', 'wrong-finding', {})
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            reader._db.execute("INSERT INTO tasks(task_id) VALUES ('outside')")
        # A changed declaration on the next page must invalidate a cached no-match on the first page.
        manifest = root / 'cc14' / 'cc.yaml'
        updated = yaml.safe_load(manifest.read_text())
        updated['capabilities']['newly_exposed'] = deepcopy(updated['capabilities']['verify'])
        manifest.write_text(yaml.safe_dump(updated, sort_keys=False))
        refreshed = lookup({})
        assert refreshed['cc_ids'] == first['cc_ids'] and refreshed['candidates'] == first['candidates']
        assert refreshed['catalog_metadata_sha256'] != first['catalog_metadata_sha256']
        assert lookup({'operation':'newly_exposed'})['cc_ids'] == ['test.cc14']


def test_final_pin_supplies_parent_identity_and_source_receipt(planned):
    admitted = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'bind exact release')
    assert admitted['admitted']
    finding = planned.append_observation('pf', {'kind': 'diagnosis'})['obs_id']
    item, = rsi_cc_lookup.lookup(planned, 'pf', 'integrate', finding, {'cc': CC})['candidates']
    final = planned.read('pf', item['evidence_id'])
    assert item['source'] == 'node_final' and final['values']['cc_releases'][CC] == item['release']


def test_node_selection_overrides_catalog_only_for_enrolled_node(intake):
    store, parent, child = intake
    seed_plan(store, store.get_task('task'))
    finding = verify(store, child)
    request_id = scheduler.host_record(store, 'task', 'cc_request',
        dict(node_id='inspect', kind='fix', target={'cc': SELECTED_CC}, target_release=parent, target_version='1.0.0'),
        by='scheduler-agent', module=scheduler_actions.MODULE, limitations='Test repair request')['obs_id']
    pin = cc_selection.register(store, 'task', request_id, POLICY, [finding])
    scheduler.host_record(store, 'task', scheduler_actions.CC_RESOLVED_KIND,
        dict(node_id='inspect', request_id=request_id, selected=pin), by='controller',
        module=scheduler_actions.MODULE, limitations='Test resolved selection')
    with Store.open_readonly(store.home) as reader:
        query = {'cc': SELECTED_CC}
        selected, = rsi_cc_lookup.lookup(reader, 'task', 'inspect', finding, query)['candidates']
        assert selected['release'] == child and selected['source'] == 'node_selection'
        assert selected['evidence_id'] == pin['registration']
        assert [op['name'] for op in selected['operations']] == ['apply']
        other, = rsi_cc_lookup.lookup(reader, 'task', 'integrate', finding, query)['candidates']
        assert other['source'] == 'catalog' and other['release'] == parent


def test_qa_receipt_replays_after_parent_changes_and_new_import_revalidates(planned):
    finding = planned.append_observation('pf', {'kind': 'diagnosis'})['obs_id']
    folder = scheduler_brief.ccs_root() / 'thing'
    base = dict(cc=CC, mode='indirect', finding_id=finding, why='Update operation',
                parent_release=release_digest(folder), rsi_resolution_ref={'id':'qa-1','sha256':'a' * 64})
    receipt = rsi_cc_requests.submit(planned, 'pf', 'integrate', base)
    (folder / 'METHOD.md').write_text('Changed release')
    assert rsi_cc_requests.submit(planned, 'pf', 'integrate', base) == receipt
    with pytest.raises(ValueError, match='Stale CC lookup evidence'):
        rsi_cc_requests.submit(planned, 'pf', 'integrate', dict(base, why='A fresh proposal'))
    request = dict(mode='new', cc='test.unused', finding_id=finding, why='Add operation', capability='new function',
                   rsi_resolution_ref=base['rsi_resolution_ref'], rsi_resolution_operation='verify')
    with pytest.raises(ValueError, match='Stale CC lookup evidence'):
        rsi_cc_requests.submit(planned, 'pf', 'integrate', request)
    with pytest.raises(ValueError, match='Stale CC lookup evidence'):
        rsi_cc_requests.submit(planned, 'pf', 'integrate', dict(request, cc=CC, rsi_resolution_operation='new_op'))
    assert rsi_cc_requests.submit(planned, 'pf', 'integrate', dict(request,rsi_resolution_operation='new_op'))['mode']=='new'
