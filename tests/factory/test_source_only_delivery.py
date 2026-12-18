"""Wave A verification: SW-01, LM-01, LM-02, LM-03, and LC-02/LC-03."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import (
    final_binding,
    lab_build,
    lab_observed_report,
    node_contract,
    release as rel,
)
from jiuwenswarm.factory.api import dispatch as api_dispatch
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_collect import collect_pending
from jiuwenswarm.factory.lab_control.lifecycle import consume_directives
from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError, canonical, request_id_for
from jiuwenswarm.factory.lab_manager import LabManager, custody_receipt, package_run_id, pending_reports
from jiuwenswarm.factory.store import ScopeDenied, Store
from jiuwenswarm.factory.taskgraph import plan_get, seed_plan

from test_lab_control_e2e import code_ready, control_system, dispatch as lc_dispatch, execute as lc_execute  # noqa: F401
from test_lab_control_policy import policy_setup  # noqa: F401
from test_lab_manager import build, good_report, lab_task
from test_node_contracts import finalize_planned_node, tiny_nodes, write_contract
from test_node_kit_fixtures import contract_capsules  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def git(root, *args):
    return subprocess.run(
        ['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@localhost', *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_checkout(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    git(root, 'init', '-q')
    (root / 'engine.c').write_text('int version(void) { return 1; }\n', encoding='utf-8')
    git(root, 'add', 'engine.c')
    git(root, 'commit', '-qm', 'base commit')
    return git(root, 'rev-parse', 'HEAD')


def _make_sibling_commit(root: Path) -> str:
    """Create a commit on an unrelated orphan branch that is NOT an ancestor of HEAD."""
    current = git(root, 'rev-parse', 'HEAD')
    git(root, 'checkout', '-q', '--orphan', 'unrelated-base')
    (root / 'other.c').write_text('int other(void) { return 0; }\n', encoding='utf-8')
    git(root, 'add', 'other.c')
    git(root, 'commit', '-qm', 'unrelated root')
    unrelated = git(root, 'rev-parse', 'HEAD')
    git(root, 'checkout', '-q', '--detach', current)
    git(root, 'clean', '-fdq')
    return unrelated


# ---------------------------------------------------------------------------
# 1. SW-01 — Native diff & base receipt reusable downstream + wrong base refusal
# ---------------------------------------------------------------------------
def test_sw01_verify_change_working_tree_localcommit_and_source_bundle_guards(tmp_path, monkeypatch):
    with Store(tmp_path / 'factory') as store:
        root = store.home / 'agent-workspace' / 'engine'
        base = _init_checkout(root)
        wrong_base = _make_sibling_commit(root)
        store.create_task(dict(
            task_id='sw01',
            objective='Verify working-tree and committed changes',
            source=dict(subpath='engine', pre_integration_commit=base),
            allowed_effects=['process.exec', 'workspace.read', 'workspace.write'],
            constraints=dict(local_commits=True),
        ))

        def wb_call(op, **inputs):
            return api_dispatch(store.scoped('sw01'), 'sw01', 'source_workbench.' + op, {'inputs': inputs})['result']

        # Working-tree edit verified via api.dispatch
        before = wb_call('read', path='engine.c')
        wb_call('write', path='engine.c', text='int version(void) { return 2; }\n', expected_sha256=before['sha256'])
        wt_receipt = wb_call('verify_change')
        assert wt_receipt['base_commit'] == base
        assert wt_receipt['head'] == base
        assert wt_receipt['paths'] == ['engine.c']
        assert wt_receipt['file_count'] == 1
        assert wt_receipt['patch_bytes'] > 0
        assert len(wt_receipt['head_tree']) == 40
        assert len(wt_receipt['diff_sha256']) == 64

        # localcommit ahead of pre_integration_commit (clean working tree!)
        committed = wb_call('localcommit', paths=['engine.c'], message='bump version', expected_head=base)
        commit_receipt = wb_call('verify_change')
        assert commit_receipt['base_commit'] == base
        assert commit_receipt['head'] == committed['commit']
        assert commit_receipt['head_tree'] == committed['tree']
        assert commit_receipt['paths'] == ['engine.c']
        assert commit_receipt['file_count'] == 1
        assert commit_receipt['diff_sha256'] == wt_receipt['diff_sha256']

        # CC native verify.py emits sealable receipt port alongside done & checks
        monkeypatch.setenv('FACTORY_HOME', str(store.home))
        monkeypatch.setenv('FACTORY_TASK_ID', 'sw01')
        monkeypatch.setenv('FACTORY_PYTHON', sys.executable)
        monkeypatch.setenv('PYTHONPATH', str(ROOT))
        host = Host(tmp_path / 'ccstore', python=sys.executable,
                    session_grants=['process.exec', 'workspace.read', 'workspace.write'])
        cc_rel = host.prepare(ROOT / 'jiuwenswarm/factory/ccs/source_workbench')
        cc_out = host.call(cc_rel, 'verify_change', {'checkout': str(root)})
        assert cc_out['state'] == 'succeeded', cc_out
        assert cc_out['outputs']['done'] is True
        assert cc_out['outputs']['receipt'] == commit_receipt

        # Wrong base (not an ancestor of HEAD) refused by verify_change
        with pytest.raises(ValueError, match='not an ancestor'):
            wb_call('verify_change', base_commit=wrong_base)

        # LabManager.source_bundle defaults to 'source-only' and enforces exact receipt & base
        manager = LabManager(store, route='mailbox')
        bundled = manager.source_bundle('sw01', root, base, include_base=True, receipt=commit_receipt)
        assert bundled['recipe'] == 'source-only'
        assert bundled['subject']['identity']['base_commit'] == base
        assert bundled['subject']['identity']['head_tree'] == commit_receipt['head_tree']

        # Wrong base refused before bundling
        with pytest.raises(ValueError, match='not an ancestor'):
            manager.source_bundle('sw01', root, wrong_base, include_base=True)

        # Base differing from receipt refused before bundling
        with pytest.raises(ValueError, match='differs from receipt base_commit'):
            manager.source_bundle('sw01', root, committed['commit'], include_base=True, receipt=commit_receipt)

        # Mutated working tree refused against receipt / expected_head_tree before bundling
        (root / 'engine.c').write_text('int version(void) { return 999; }\n', encoding='utf-8')
        with pytest.raises(ValueError, match='differs from expected'):
            manager.source_bundle('sw01', root, base, include_base=True, receipt=commit_receipt)
        with pytest.raises(ValueError, match='differs from expected'):
            manager.source_bundle('sw01', root, base, include_base=True, expected_head_tree=commit_receipt['head_tree'])


# ---------------------------------------------------------------------------
# 2. LM-01 — Source-only recipe, engine=None release/admit, observed _runtime()
# ---------------------------------------------------------------------------
def test_lm01_source_only_release_admit_and_observed_runtime_without_manifest(tmp_path):
    with Store(tmp_path / 'factory') as store:
        root = tmp_path / 'repo'
        base = _init_checkout(root)
        (root / 'engine.c').write_text('int version(void) { return 42; }\n', encoding='utf-8')
        store.create_task(dict(task_id='so', objective='source-only release', contract_id='star-deepseek-v2'))
        manager = LabManager(store, Mailbox(tmp_path / 'mailbox'), route='mailbox')

        # make_bundle defaults to 'source-only' when recipe omitted or None
        raw_tar = tmp_path / 'default.tar'
        made = lab_build.make_bundle(root, base, raw_tar, recipe=None, include_base=True)
        assert made['recipe'] == 'source-only'
        assert lab_build.read_bundle(raw_tar)['recipe'] == 'source-only'

        # Release with source_artifact and engine=None seals & admits cleanly even with empty custom recipes
        bundled = manager.source_bundle('so', root, base, include_base=True)
        sealed = manager.release('so', source_artifact=bundled['artifact_id'], engine=None)
        document = sealed['document']
        assert document['source']['recipe']['name'] == 'source-only'
        assert document['source']['recipe']['sha256'] is not None
        assert 'engine' not in document

        blob_root = tmp_path / 'lab-blobs'
        from jiuwenswarm.factory.blobstore import BlobStore
        bstore = BlobStore(blob_root)
        for row in rel.blobs(document):
            if row['role'] == 'source':
                src_rec = store.read_artifact('so', bundled['artifact_id'])
                bstore.put_file(store.home / src_rec['location'], row['sha256'])
            elif row['role'] == 'run-record':
                rr_rec = store.read_artifact('so', 'run-record:' + row['sha256'])
                bstore.put_file(store.home / rr_rec['location'], row['sha256'])
        admission = rel.admit(document, sealed['release_digest'], bstore, recipes={})
        assert admission['decision'] == 'admitted', admission['problems']
        assert admission['source']['head_tree'] == made['head_tree']
        assert 'image' not in admission

        # lab_observed_report._runtime() skips manifest_digest when source is present without engine.manifest
        launch_arm = dict(argv=['llama-server', '--version'], env={}, mounts=[], limits=dict(memory_bytes=1024))
        pkg_source_only = dict(
            package_id='labpkg-source-only',
            contract=dict(
                id='c',
                sha256='a' * 64,
                document=dict(
                    target=dict(profile='spark-gb10'),
                    workload=dict(tool='llama-server', argv=['llama-server', '--version'], env={}),
                    limits=dict(memory_bytes=1024),
                ),
            ),
            lab_task=dict(arms=dict(B=dict(subject='cand')), constraints=dict(wall_clock_s=60)),
            release=dict(
                digest=sealed['release_digest'],
                document=dict(source=document['source'], launch=dict(arms=dict(B=launch_arm))),
            ),
        )
        run = dict(
            request_id='labreq-' + '1' * 24,
            package_id='labpkg-source-only',
            contract_sha256='a' * 64,
            release_digest=sealed['release_digest'],
            arm='B',
            request='r1',
            profile='spark-gb10',
            invocation_id='inv-1',
            launch=launch_arm,
            tool='llama-server',
            runner='spark-runner',
            started_at='2026-12-07T00:00:00+00:00',
            ended_at='2026-12-07T00:00:05+00:00',
            state='completed',
        )
        raw = dict(invocation_id='inv-1')
        problems, _ = lab_observed_report._runtime(pkg_source_only, run['request_id'], run, raw, 'B', dict(id='r1'))
        assert problems == []

        # When engine.manifest IS present, manifest_digest remains strictly required
        pkg_with_manifest = json.loads(json.dumps(pkg_source_only))
        pkg_with_manifest['release']['document']['engine'] = dict(manifest=dict(digest='sha256:' + 'b' * 64))
        problems_manifest, _ = lab_observed_report._runtime(
            pkg_with_manifest, run['request_id'], run, raw, 'B', dict(id='r1')
        )
        assert any('manifest_digest' in p for p in problems_manifest)


# ---------------------------------------------------------------------------
# 3. LM-01 — Source-only staged-release bypass vs strict container_image check
# ---------------------------------------------------------------------------
def test_lm01_staged_release_source_only_bypass_and_strict_image_guard(tmp_path, contract_capsules, monkeypatch):
    with Store(tmp_path / 'factory') as store:
        root = tmp_path / 'repo'
        base = _init_checkout(root)
        (root / 'engine.c').write_text('int version(void) { return 3; }\n', encoding='utf-8')

        deliver_node = dict(tiny_nodes()['nodes'][-1])
        deliver_node.pop('predecessors', None)
        deliver_node.pop('inputs', None)
        path = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[deliver_node]))
        task_id = 'staged-src'
        store.create_task(dict(task_id=task_id, objective='staged source delivery', contract_id=path))
        seed_plan(store, store.get_task(task_id))
        manager = LabManager(store, Mailbox(tmp_path / 'mailbox'), route='mailbox')

        # Enable staged_release on the contract view seen by LabManager.compose
        real_from_contract = node_contract.from_contract
        monkeypatch.setattr(
            node_contract,
            'from_contract',
            lambda c: dict(real_from_contract(c) or {}, staged_release=dict(factory_stage='stage.factory_stage')),
        )

        bundled = manager.source_bundle(task_id, root, base, include_base=True)
        src_subjects = dict(stock=dict(kind='stock', identity=dict(name='stock')), cache=bundled['subject'])
        composed = manager.compose(task_id, lab_task(src_subjects), contract_id=path, node_id='deliver')
        assert composed['package_id'].startswith('labpkg-')

        # Invalid source artifact_id is refused
        bad_source = dict(bundled['subject'], identity=dict(bundled['subject']['identity'], artifact_id='missing-art'))
        with pytest.raises(ValueError, match='no such stored artifact'):
            manager.compose(task_id, lab_task(dict(stock=src_subjects['stock'], cache=bad_source)),
                            contract_id=path, node_id='deliver')

        # container_image arms still strictly require the accepted factory_stage verifier artifact
        img_subjects = dict(
            stock=dict(kind='container_image', identity=dict(id='sha256:' + 'a' * 64)),
            cache=dict(kind='container_image', identity=dict(id='sha256:' + 'b' * 64)),
        )
        with pytest.raises(Exception):
            manager.compose(task_id, lab_task(img_subjects), contract_id=path, node_id='deliver')


# ---------------------------------------------------------------------------
# 4. LM-02 — Exact (task_id, idem_key) idempotency, conflict refusal, queued_requests
# ---------------------------------------------------------------------------
def test_lm02_idem_key_idempotency_content_conflict_and_queued_requests(tmp_path, monkeypatch):
    with Store(tmp_path / 'factory') as store:
        root = tmp_path / 'repo'
        base = _init_checkout(root)
        store.create_task(dict(task_id='lm02', objective='idempotency', contract_id='star-deepseek-v2'))
        mailbox = Mailbox(tmp_path / 'mailbox')
        manager = LabManager(store, mailbox, route='mailbox')

        (root / 'engine.c').write_text('int version(void) { return 10; }\n', encoding='utf-8')
        b1 = manager.source_bundle('lm02', root, base, include_base=True)
        p1 = manager.compose('lm02', lab_task(dict(stock=dict(kind='stock', identity=dict(name='s')), cache=b1['subject'])))['package_id']

        (root / 'engine.c').write_text('int version(void) { return 11; }\n', encoding='utf-8')
        b2 = manager.source_bundle('lm02', root, base, include_base=True)
        p2 = manager.compose('lm02', lab_task(dict(stock=dict(kind='stock', identity=dict(name='s')), cache=b2['subject'])))['package_id']
        assert p1 != p2

        # Run-scoped Manager sends share a key across packages. Legacy addresses include the package.
        run_id = package_run_id(json.loads(store.artifact_bytes('lm02', 'lab-package:' + p1)))
        expected = request_id_for('lm02', p1, 'same-key', run_id=run_id)
        assert run_id and expected == request_id_for('lm02', p2, 'same-key', run_id=run_id)
        assert request_id_for('lm02', p1, 'same-key') != request_id_for('lm02', p2, 'same-key')
        assert request_id_for('lm02', 'same-key') == request_id_for('lm02', idem_key='same-key')

        # Crash after post before local :request observation -> idempotent retry reconciles without re-uploading
        attach_calls = []
        orig_attach = mailbox.attach
        def counting_attach(*args, **kwargs):
            attach_calls.append(args[0])
            return orig_attach(*args, **kwargs)
        monkeypatch.setattr(mailbox, 'attach', counting_attach)

        orig_obs = manager._observation
        def crash_once(*args, **kwargs):
            raise OSError('crash after post before local receipt')
        with monkeypatch.context() as fault:
            fault.setattr(manager, '_observation', crash_once)
            with pytest.raises(OSError, match='crash after post'):
                manager.send('lm02', p1, 'same-key')
        assert len(attach_calls) == 1

        # Different package under the same (task_id, idem_key) with only :send-intent present is refused!
        with pytest.raises(ValueError, match='idem_key already bound to a different lab package'):
            manager.send('lm02', p2, 'same-key')

        # Retry with exact same package reconciles without re-uploading blobs
        reconciled = manager.send('lm02', p1, 'same-key')
        rid = reconciled['request_id']
        assert rid == expected
        assert len(attach_calls) == 1  # No re-upload!
        assert reconciled['published'] and [m['type'] for m in reconciled['messages']] == ['request']

        # Verify package_sha256 and release_digest recorded in both :send-intent and :request
        sealed_pkg = json.loads(store.artifact_bytes('lm02', 'lab-package:' + p1))
        expected_sha = hashlib.sha256(canonical(sealed_pkg).encode()).hexdigest()
        intent = json.loads(store.artifact_bytes('lm02', rid + ':send-intent'))
        req_obs = store.read('lm02', rid + ':request')['values']
        assert intent['package_sha256'] == expected_sha and intent['release_digest'] is None
        assert req_obs['package_sha256'] == expected_sha and req_obs['release_digest'] is None

        # Different package under same (task_id, idem_key) after :request exists is refused!
        with pytest.raises(ValueError, match='idem_key already bound to a different lab package'):
            manager.send('lm02', p2, 'same-key')

        # Mailbox.open_request still refuses conflicting package bytes under same request_id
        with pytest.raises(MailboxError, match='different package'):
            mailbox.open_request(rid, json.loads(store.artifact_bytes('lm02', 'lab-package:' + p2)))

        # Mailbox.queued_requests() preserves accepted/created order across restarts & excludes staged/terminal
        rid_2 = manager.send('lm02', p2, 'second-key')['request_id']
        staged_id = request_id_for('lm02', idem_key='staged-only')
        mailbox.open_request(staged_id, sealed_pkg)  # unpublished
        restarted_mb = Mailbox(tmp_path / 'mailbox')
        assert restarted_mb.queued_requests() == [rid, rid_2]
        agent = LabAgent(restarted_mb, 'spark-1', 'command')
        agent.accept(rid)
        agent.fail(rid, 'failed on spark')
        assert Mailbox(tmp_path / 'mailbox').queued_requests() == [rid_2]


# ---------------------------------------------------------------------------
# 5. LM-03 — Exact report routing, out-of-order collect, custody intact on failure
# ---------------------------------------------------------------------------
def test_lm03_exact_routing_out_of_order_collect_and_custody_intact_on_failure(
    tmp_path, contract_capsules, monkeypatch
):
    mailbox_dir = tmp_path / 'mailbox'
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(mailbox_dir))
    monkeypatch.setattr(lab_build, 'RECIPES', dict(lab_build.RECIPES))
    root = tmp_path / 'repo'
    base = _init_checkout(root)
    (root / 'engine.c').write_text('int version(void) { return 7; }\n', encoding='utf-8')

    d1 = dict(tiny_nodes()['nodes'][-1], node_id='deliver_a1')
    d1.pop('predecessors', None)
    d1.pop('inputs', None)
    d2 = dict(tiny_nodes()['nodes'][-1], node_id='deliver_a2')
    d2.pop('predecessors', None)
    d2.pop('inputs', None)
    (tmp_path / 'ca').mkdir()
    (tmp_path / 'cb').mkdir()
    contract_a = write_contract(tmp_path / 'ca', dict(format=node_contract.FORMAT, nodes=[d1, d2]))
    db = dict(tiny_nodes()['nodes'][-1], node_id='deliver_b1')
    db.pop('predecessors', None)
    db.pop('inputs', None)
    contract_b = write_contract(tmp_path / 'cb', dict(format=node_contract.FORMAT, nodes=[db]))

    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='task-a', objective='A custody', contract_id=contract_a,
                               constraints=dict(lab_delivery='custody')))
        store.create_task(dict(task_id='task-b', objective='B custody', contract_id=contract_b,
                               constraints=dict(lab_delivery='custody')))
        seed_plan(store, store.get_task('task-a'))
        seed_plan(store, store.get_task('task-b'))
        for tid, nid in [('task-a', 'deliver_a1'), ('task-a', 'deliver_a2'), ('task-b', 'deliver_b1')]:
            finalize_planned_node(store, tid, nid)
            final_binding.freeze_binding(store, tid, nid, ccs_roots=[contract_capsules])

        manager = LabManager(store, route='mailbox')
        sent = {}
        for key, tid, nid in [('A1', 'task-a', 'deliver_a1'), ('A2', 'task-a', 'deliver_a2'), ('B1', 'task-b', 'deliver_b1')]:
            monkeypatch.setenv('FACTORY_NODE_ID', nid)
            shipped = manager.source_bundle(tid, root, base, include_base=True)
            pkg_id = manager.compose(
                tid,
                lab_task(dict(stock=shipped['subject'], cache=shipped['subject'])),
                contract_id=contract_a if tid == 'task-a' else contract_b,
                node_id=nid,
            )['package_id']
            sent[key] = manager.send(tid, pkg_id, key)['request_id']

        # Custody delivery nodes NEVER wait in pending_reports
        nodes_a = plan_get(store, 'task-a')['nodes']
        nodes_b = plan_get(store, 'task-b')['nodes']
        assert pending_reports(store, 'task-a', nodes_a) == set()
        assert pending_reports(store, 'task-b', nodes_b) == set()
        assert custody_receipt(store, store.get_task('task-a'), nodes_a[0]) == sent['A1'] + ':request'
        assert custody_receipt(store, store.get_task('task-a'), nodes_a[1]) == sent['A2'] + ':request'
        assert custody_receipt(store, store.get_task('task-b'), nodes_b[0]) == sent['B1'] + ':request'

        # Out-of-order completion: B1 reported pass, A2 failed without report, A1 reported failed
        agent = LabAgent(manager.mailbox, 'spark', 'command')
        samples = tmp_path / 'samples.json'
        samples.write_text('[1,2]')
        for key in ('A1', 'A2', 'B1'):
            agent.accept(sent[key])
        b1_pkg = agent.mailbox.package(sent['B1'])
        head_tree = b1_pkg['subjects']['cache']['payload']['head_tree']
        b1_report = dict(good_report(), builds=dict(stock=dict(head_tree=head_tree), cache=dict(head_tree=head_tree)))
        agent.report(sent['B1'], b1_report, {'samples': samples})
        agent.fail(sent['A2'], 'OOM during benchmark')
        a1_report = dict(good_report(), outcome='failed', summary='parity mismatch',
                         checks=[dict(test_id='parity', check='gate_unset_parity', arm='C3', verdict='fail')])
        agent.report(sent['A1'], a1_report, {'samples': samples})

        # Exact routing refuses wrong task OR wrong delivery node without mutating any delivery
        with pytest.raises(ScopeDenied, match='another task'):
            manager.report('task-b', sent['A1'])
        with pytest.raises(ScopeDenied, match='delivery node'):
            manager.report('task-a', sent['A1'], expected_node_id='deliver_a2')
        assert store.query('task-a', kinds=['lab_report'])['items'] == []

    # Restart Store + LabManager and run collect_pending twice (out-of-order reports, idempotent once per request_id)
    with Store(tmp_path / 'factory') as restarted_store:
        events = []
        collect_pending(restarted_store, LabManager(restarted_store, route='mailbox'), events.append)
        collect_pending(restarted_store, LabManager(restarted_store, route='mailbox'), events.append)
        assert len(events) == 3
        by_req = {e['request_id']: e for e in events}
        assert by_req[sent['B1']]['state'] == 'reported' and by_req[sent['B1']]['task_id'] == 'task-b'
        assert by_req[sent['A2']]['state'] == 'failed' and by_req[sent['A2']]['task_id'] == 'task-a'
        assert by_req[sent['A1']]['state'] == 'reported' and by_req[sent['A1']]['task_id'] == 'task-a'

        assert restarted_store.read('task-b', sent['B1'] + ':report')['values']['verdict'] == 'pass'
        assert restarted_store.read('task-a', sent['A1'] + ':report')['values']['verdict'] == 'fail'
        assert restarted_store.read('task-a', sent['A2'] + ':terminal')['values']['blocker'] == 'OOM during benchmark'

        # Custody receipts remain intact and acknowledged despite Lab failures!
        nodes_a = plan_get(restarted_store, 'task-a')['nodes']
        assert custody_receipt(restarted_store, restarted_store.get_task('task-a'), nodes_a[0]) == sent['A1'] + ':request'
        assert custody_receipt(restarted_store, restarted_store.get_task('task-a'), nodes_a[1]) == sent['A2'] + ':request'


# ---------------------------------------------------------------------------
# 6. LC-02 & LC-03 — Decoupled Spark turnover while collection is paused + quarantine
# ---------------------------------------------------------------------------
def test_lc02_lc03_spark_turnover_while_collection_paused_and_teardown_quarantine(control_system):
    system = control_system
    # Source-only code_ready (engine=None -> image_manifest_digest=None in dispatch_next!)
    _, signal, _ = code_ready(system)
    source_only_signal = dict(signal, idem_key='lc-source-only')
    code = system['control'].code_ready(source_only_signal)
    assert code['ack'], code

    from test_lab_control_history import lineage
    from test_lab_control_policy import loop_request

    # Enqueue Run 1 and Run 2 targeting the same Spark
    def enqueue(idem):
        req = loop_request(proposal_id=idem, idem_key=idem, baseline_ref=None,
                           requested_tests=['speed'], requested_telemetry=['expert_tier'])
        res = system['control'].submit(
            code['code_id'],
            req,
            lineage=lineage(),
            arm_subjects=dict(A='base', B='candidate'),
            subjects=dict(base=code['source']['subject']),
        )
        assert res['ack'], res
        return res['run_id']

    run1_id = enqueue('run-1')
    run2_id = enqueue('run-2')
    run3_id = enqueue('run-3')

    d1 = system['control'].dispatch_next()
    assert d1['ack'] and d1['run_id'] == run1_id
    assert system['control'].dispatch_next()['state'] == 'waiting'  # Spark busy with Run 1

    # Cannot release before Run 1 reaches a durable terminal mailbox state
    premature = system['control'].release_after_terminal(run1_id)
    assert premature['ack'] is False and premature['error_code'] == 'RUN_NOT_TERMINAL'

    # Execute Run 1 on the Lab side ONLY (Factory collect() remains PAUSED!)
    from jiuwenswarm.factory.lab_agent import CommandAdapter, serve
    adapter = CommandAdapter(
        f'"{sys.executable}" "{system["script"]}" {{package}} {{output}} {{payloads}} normal',
        system['tmp'] / 'paused-collect-work',
        verify_blobs=True,
    )
    serve(system['agent'], adapter, once=True, log=lambda _: None)
    serve(system['agent'], adapter, once=True, log=lambda _: None)
    assert system['manager'].mailbox.thread(d1['request_id'])['state'] == 'reported'
    assert system['history'].get_feedback(d1['version_id'], 'run-1') is None  # Collection is still paused!

    # Decoupled turnover: enter cleanup & release Spark BEFORE Factory collect() runs
    cleaning = system['control'].release_after_terminal(run1_id)
    assert cleaning['ack'] and cleaning['state'] == 'cleaning'
    assert system['registry'].snapshot('spark-team-a')['state'] == 'cleaning'

    # Agent acknowledges container teardown
    consume_directives(system['agent'], d1['request_id'], lambda _: {'ack': True})
    released = system['control'].complete_cleanup(run1_id)
    assert released['ack'] and released['state'] == 'completed'
    assert released['target']['state'] == 'ready'

    # Spark immediately turns over to Run 2 while Run 1's report is still uncollected!
    d2 = system['control'].dispatch_next()
    assert d2['ack'] and d2['run_id'] == run2_id
    assert system['registry'].snapshot('spark-team-a')['run_id'] == run2_id

    # Factory collection resumes later for Run 1 without disturbing Run 2's active lease!
    collected1 = system['control'].collect(run1_id)
    assert collected1['ack'] and collected1['feedback']['report_validity'] == 'valid'
    assert system['history'].get_feedback(d1['version_id'], 'run-1') is not None
    assert system['registry'].snapshot('spark-team-a')['run_id'] == run2_id

    # Now Run 2 finishes in Lab, but teardown FAILS -> Spark MUST quarantine and block Run 3!
    serve(system['agent'], adapter, once=True, log=lambda _: None)
    serve(system['agent'], adapter, once=True, log=lambda _: None)
    assert system['manager'].mailbox.thread(d2['request_id'])['state'] == 'reported'
    c2 = system['control'].release_after_terminal(run2_id)
    assert c2['ack'] and c2['state'] == 'cleaning'

    # Agent reports uncertain/failed teardown for this exact directive
    directive_idem = system['control']._runs[run2_id]['cleanup_directive']['idem_key']
    system['agent'].answer(
        d2['request_id'],
        c2['cleanup_question'],
        'Container teardown failed; GPU memory state uncertain.',
        data=dict(
            ack=False,
            idem_key=directive_idem,
            action='teardown_container',
            result=dict(ack=False, cleanup_status='uncertain'),
        ),
    )
    quarantined = system['control'].complete_cleanup(run2_id)
    assert quarantined['state'] == 'quarantined'
    assert system['registry'].snapshot('spark-team-a')['state'] == 'quarantined'
    assert system['control'].dispatch_next()['state'] == 'waiting'  # Run 3 blocked!

    # Explicit host reconciliation unlocks Spark for Run 3
    unlocked = system['control'].reconcile_cleanup(
        run2_id, readiness_verified=True, reason='Verified host GPU clean after manual reset'
    )
    assert unlocked['ack'] and unlocked['target']['state'] == 'ready'
    d3 = system['control'].dispatch_next()
    assert d3['ack'] and d3['run_id'] == run3_id
