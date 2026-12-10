"""Wave C + Host-Direct tests: SC-05 zero-LLM auto-finalize, SC-01 delivered != accept, SC-03 multi-deliver, SC-07 reuse, CC-06 roster, host-direct execution & agent_context."""
import subprocess
from pathlib import Path

from jiuwenswarm.factory import reuse, scheduler, scheduler_brief, scheduler_direct
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.source_workbench import Workbench
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import _apply_patch


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_cc06_catalog_cache_drops_nested_and_filters_mimo_roster():
    scheduler.clear_catalog_cache()
    full = scheduler.catalog()
    assert not any('/components/' in row['folder'] for row in full.values())
    mimo = scheduler.catalog(profile='mimo_spark')
    assert 'factory.source_workbench' in mimo
    assert 'factory.lab_manager' in mimo
    assert 'factory.builder' not in mimo
    assert 'factory.integration_skill' not in mimo
    assert not any(cid.startswith('factory.methodology_') for cid in mimo)
    pruned = scheduler_brief._roster_known(full, eligible=['factory.source_workbench'], used=[], planner_advice=True)
    assert 'factory.source_workbench' in pruned
    assert 'factory.builder' not in pruned
    assert len(pruned) < len(full)


def test_sc01_sc03_next_work_and_brief_expose_delivered_nodes_independently(tmp_path):
    store = Store(tmp_path / 'home')
    store.create_task(dict(task_id='t-multi', objective='Multi delivery test', contract_id='',
                           constraints=dict(lab_delivery='custody')))
    d = store.advance_decision('t-multi', 0, dict(action=dict(type='investigate'), evidence_ids=[]))
    _apply_patch(store, 't-multi', dict(add=[
        dict(node_id='deliver_a', kind='deliver', title='Deliver A', depends_on=[]),
        dict(node_id='deliver_b', kind='deliver', title='Deliver B', depends_on=[]),
        dict(node_id='deliver_c', kind='deliver', title='Deliver C', depends_on=[]),
    ]), 0, d['rev'])
    store.append_observation('t-multi', dict(
        obs_id='custody-c', kind='lab_request',
        values=dict(request_id='labreq-c', package_id='labpkg-c', state='requested'),
        source_artifacts=[], limitations='none', host_run={'by': 'test'},
    ))
    _apply_patch(store, 't-multi', dict(update=[dict(node_id='deliver_c', state='done', evidence_ids=['custody-c'])]),
               1, d['rev'])
    work = scheduler.next_work(store, 't-multi')
    assert work['delivered_nodes'] == ['deliver_c']
    assert set(work['pending_deliveries']) == {'deliver_a', 'deliver_b'}
    assert work['delivered'] is False
    b = scheduler.brief(work)
    assert b['delivered'] is False
    assert b['delivered_nodes'] == ['deliver_c']
    assert set(b['pending_deliveries']) == {'deliver_a', 'deliver_b'}


def test_sc07_cross_run_reuse_receipt_and_skip_stable_failure(tmp_path):
    store = Store(tmp_path / 'home')
    store.create_task(dict(task_id='t-1', objective='Run 1', contract_id='mimo'))
    store.create_task(dict(task_id='t-2', objective='Run 2', contract_id='mimo'))

    key_ok = reuse.operation_compat_key('inspect', source_digest='abc123', cc_releases={'factory.engine_inspector': 'r1'})
    reuse.record_reusable_outcome(store, key_ok, 'inspect', 't-1', 'inspect_engine', 'obs-ok-1', 'succeeded',
                                  metadata={'summary': 'inspected'})
    hit = reuse.lookup_reusable(store, key_ok, 'inspect', exclude_task_id='t-2')
    assert hit['action'] == 'reuse_receipt'
    assert hit['record']['record_id'] == 'obs-ok-1'

    key_fail = reuse.operation_compat_key('diff', source_digest='bad123', cc_releases={'factory.source_workbench': 'r1'})
    reuse.record_reusable_outcome(store, key_fail, 'diff', 't-1', 'integrate', 'obs-fail-1', 'stable_failure',
                                  metadata={'reason': 'git apply rejected', 'owner': 'actor'})
    skip = reuse.lookup_reusable(store, key_fail, 'diff', exclude_task_id='t-2')
    assert skip['action'] == 'skip_stable_failure'
    assert skip['record']['metadata']['owner'] == 'actor'


def test_agent_context_exposes_callable_tools_and_prior_lessons(tmp_path):
    store = Store(tmp_path / 'home')
    store.create_task(dict(task_id='t-ctx', objective='Optimize MoE residency', contract_id='mimo',
                           constraints={'read_tasks': ['t-prev']}))
    reuse.record_reusable_outcome(store, 'compat-1', 'diff', 't-prev', 'branch_a', 'obs-prev', 'stable_failure',
                                  metadata={'reason': 'exceeded 16GB reserve', 'owner': 'actor'})
    final = dict(
        ccs=[dict(cc='engine.build_expert_weight_cache', outputs=['change'], checker=dict(tools=[]))],
        verifier=dict(review=False),
    )
    node = dict(node_id='branch_a1', kind='integrate', objective='EMA hot-expert residency cache')
    ctx = scheduler_direct.build_agent_context(store, store.get_task('t-ctx'), node, final)
    assert 'locate_hooks' in ctx['callable_tools']['engine.build_expert_weight_cache']
    assert 'local_patch_check' in ctx['callable_tools']['engine.build_expert_weight_cache']
    assert ctx['deterministic_verify'] is True
    assert any(l['reason'] == 'exceeded 16GB reserve' for l in ctx['prior_lessons'])
