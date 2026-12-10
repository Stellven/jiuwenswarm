"""Offline tests for past-data campaign_advisor, 4-variant preflight, api.py objective
normalization, and cc_mimo_tools fast C++ defect guards (Run 2B / Run 2C).

Zero live OpenAI calls, zero real Lab execution.
"""
from __future__ import annotations

from pathlib import Path
import subprocess

from jiuwenswarm.factory import campaign_advisor, cc_mimo_tools, scheduler
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import _apply_patch, _node, plan_get


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@local', *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_campaign_advisor_reads_past_data_and_preflights_four_variants_offline(tmp_path):
    """Simple user intent + past-run store data -> 4 disjoint variants -> full offline preflight
    with 0 Scheduler model turns, 4 isolated worktrees, and 4 host-direct custody deliveries."""
    hist_home = tmp_path / 'history'
    with Store(hist_home) as hist_store:
        hist_store.create_task(dict(task_id='past-run2', objective='Past MiMo campaign', allowed_effects=[]))
        hist_store.record_reuse(
            'compat-2b', 'deliver', 'past-run2', 'deliver_b', 'labreq-2b:report', 'stable_failure',
            metadata=dict(stage='link', cause='undefined reference to llama_moe_cache::copy(..., bool)'),
        )
        hist_store.append_observation('past-run2', dict(
            obs_id='labreq-2c:report',
            kind='lab_report',
            values=dict(
                request_id='labreq-2c',
                outcome='failed',
                valid=True,
                summary='tools/server/server-context.cpp:1084: LOG_INFV missing verbosity arg',
            ),
        ))

        report = campaign_advisor.preflight_four_variant_campaign(
            tmp_path / 'preflight',
            'Optimize MiMo decode speed on Spark GB10 using uniform IQ2_XS and selective mixed packs with full GPU offload and speculative decoding.',
            history_store=hist_store,
        )

    assert report['ok'] is True
    assert len(report['variants']) == 4
    assert report['scheduler_model_turns'] == 0
    assert report['deliver_actor_turns'] == 0
    assert report['worktree_count'] == 4
    assert len(report['direct_deliveries']) == 4
    packs = [v['pack'] for v in report['variants']]
    assert 'Uniform IQ2_XS' in packs
    assert any('Selective' in p for p in packs)


def test_scheduler_propose_normalizes_overlong_objective_at_api_boundary(tmp_path, monkeypatch):
    """Eliminates the ~55s malformed first-proposal retry when Scheduler LLM expands objective > 300 chars."""
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='t-obj', objective='Obj norm', allowed_effects=[]))
        check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Done.'])],
            ccs=[],
            verifier=dict(review=True),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-obj',
                {'add': [_node(dict(node_id='n1', kind='integrate', title='n1', depends_on=[], check=check), 0)]},
                0,
                0,
                seed=True,
                planner='test',
            )
        node = plan_get(store, 't-obj')['nodes'][0]
        prelim = scheduler.preliminary_for(store.get_task('t-obj'), node, None)
        final = draft_final(prelim)
        final['ccs'] = [dict(cc='factory.evidence', outputs=['result'], checker=dict(tools=[]))]
        final['objective'] = 'Expanded verbose objective ' + ('x' * 400)

        issued = scheduler.issue_turn(store, 't-obj', 'n1', attempt=1, deadline_s=120)
        monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
        monkeypatch.setenv('FACTORY_SCHEDULER_TURN', issued['token'])
        res = dispatch(
            store.scoped('t-obj'),
            't-obj',
            'scheduler.propose',
            {'inputs': dict(node_id='n1', final=final, rationale='Bind evidence CC')},
        )
        assert res['result']['admitted'] is True, res


def test_local_patch_check_catches_run2b_header_overload_and_run2c_log_infv_fast(tmp_path):
    """Sub-second static guards in cc_mimo_tools.local_patch_check catch Run 2B and Run 2C defects."""
    repo = tmp_path / 'llama'
    repo.mkdir()
    _git(repo, 'init', '-q')
    (repo / 'llama-moe-cache.h').write_text('struct llama_moe_cache {\n    bool copy(int a);\n};\n', encoding='utf-8')
    (repo / 'llama-moe-cache.cpp').write_text('#include "llama-moe-cache.h"\nbool llama_moe_cache::copy(int a) { return a > 0; }\n', encoding='utf-8')
    (repo / 'server-context.cpp').write_text('void run_step() {}\n', encoding='utf-8')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'base')
    base = _git(repo, 'rev-parse', 'HEAD')

    (repo / 'llama-moe-cache.h').write_text(
        'struct llama_moe_cache {\n    bool copy(int a);\n    bool preload_expert_async(int a, bool async_mode);\n};\n',
        encoding='utf-8',
    )
    (repo / 'server-context.cpp').write_text(
        'void run_step() { LOG_INFV("batch_layout_mapper: active %d", 1); }\n',
        encoding='utf-8',
    )

    res = cc_mimo_tools.local_patch_check(str(repo), base_commit=base)
    assert res['passed'] is False
    assert any('LOG_*V' in i for i in res['issues']), res['issues']
    assert any('preload_expert_async' in i for i in res['issues']), res['issues']
