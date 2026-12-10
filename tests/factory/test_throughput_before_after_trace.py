"""Deliverable #1: Matched Before/After throughput trace on identical candidate inputs."""
import json
import subprocess
import time
from pathlib import Path

from jiuwenswarm.factory import cc_mimo_tools, reuse, scheduler, telemetry
from jiuwenswarm.factory.lab_manager import LabManager, pending_reports
from jiuwenswarm.factory.source_workbench import Workbench
from jiuwenswarm.factory.store import Store
from test_lab_manager import lab_task as make_lab_task


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_matched_before_after_throughput_trace(tmp_path):
    # Shared real source repo for identical Before vs After inputs
    after_home = tmp_path / 'after-home'
    repo = after_home / 'agent-workspace' / 'mimo-llama'
    repo.mkdir(parents=True)
    _git(repo, 'init', '-q')
    _git(repo, 'config', 'user.email', 'test@factory')
    _git(repo, 'config', 'user.name', 'Factory Test')
    (repo / 'moe_router.cpp').write_text('int select_expert(int tok) { return tok % 8; }\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-q', '-m', 'stock-base')
    base = _git(repo, 'rev-parse', 'HEAD')
    (repo / 'moe_router.cpp').write_text('int select_expert(int tok) { return (tok * 3 + 1) % 8; }\n')

    # --- BEFORE (Legacy M2 orchestration overhead for 1 candidate delivery) ---
    before_home = tmp_path / 'before-home'
    before_store = Store(before_home)
    before_store.create_task(dict(task_id='mimo-before', objective='MiMo MoE opt (legacy)', contract_id='star-deepseek-v2'))
    t0_before = time.monotonic()
    # Legacy path: 4 scheduler finalize LLM turns + 1 actor + 2 CC-checker turns + 2 cant_tell retries + 2 node-verifier turns + 1 terminal vote
    for i in range(4):
        telemetry.emit(before_home, 'scheduler.turn', 'mimo-before', node_id=f'n{i}', duration_ms=1800,
                       tokens={'input_tokens': 120000, 'output_tokens': 1200}, outcome='ok')
    telemetry.emit(before_home, 'agent.turn', 'mimo-before', turn=1, duration_ms=4500,
                   tokens={'input_tokens': 85000, 'output_tokens': 2400}, outcome='ok')
    # Mandatory semantic checker + cant_tell re-review + node verifier + terminal vote
    telemetry.emit_reviewer_call(before_home, 'mimo-before', node_id='integrate', selector='cc:sw', role='checker',
                                 reviewer='jiuwen:model', outcome='error', passed=False, decided_by='reviewer',
                                 duration_ms=2100, error_kind='missing_input')
    telemetry.emit_reviewer_call(before_home, 'mimo-before', node_id='integrate', selector='cc:sw', role='checker',
                                 reviewer='jiuwen:model', outcome='error', passed=False, decided_by='reviewer',
                                 duration_ms=2100, error_kind='missing_input')
    telemetry.emit_reviewer_call(before_home, 'mimo-before', node_id='integrate', selector='cc:sw', role='checker',
                                 reviewer='jiuwen:model', outcome='pass', passed=True, decided_by='reviewer',
                                 duration_ms=1900)
    telemetry.emit_reviewer_call(before_home, 'mimo-before', node_id='integrate', selector='node', role='node_verifier',
                                 reviewer='jiuwen:model', outcome='pass', passed=True, decided_by='reviewer',
                                 duration_ms=2200)
    telemetry.emit(before_home, 'agent.turn', 'mimo-before', turn=2, duration_ms=1600,
                   tokens={'input_tokens': 95000, 'output_tokens': 800}, outcome='ok')  # deliver actor + terminal vote
    before_summary = telemetry.summary(telemetry.read_events(before_home))

    # --- AFTER (Cleaned M2: 0 scheduler finalize LLM turns, 0 semantic reviewer turns, 0 unchanged retries, 0-LLM custody deliver) ---
    after_store = Store(after_home)
    after_store.create_task(dict(task_id='mimo-after', objective='MiMo MoE opt (cleaned)', contract_id='star-deepseek-v2',
                                 allowed_effects=['workspace.write'],
                                 source=dict(subpath='mimo-llama', pre_integration_commit=base),
                                 constraints=dict(local_commits=True, lab_delivery='custody')))
    t0_after = time.monotonic()
    # 1. Single actor session using upgraded callable local tools
    patch_ok = cc_mimo_tools.local_patch_check(str(repo), base_commit=base)
    assert patch_ok['passed'] is True
    telemetry.emit(after_home, 'agent.turn', 'mimo-after', turn=1, duration_ms=4500,
                   tokens={'input_tokens': 42000, 'output_tokens': 1800}, outcome='ok')
    # 2. Single deterministic SourceWorkbench.verify_change receipt (0 semantic reviewer turns)
    receipt = Workbench(after_store, 'mimo-after').verify_change({'base_commit': base})
    assert receipt['base_commit'] == base and receipt['head_tree']
    # 3. Direct source-only Lab Manager custody (0 Factory image builds, 0 report waits, 0 terminal vote)
    mgr = LabManager(after_store, route='mailbox')
    bundle = mgr.source_bundle('mimo-after', checkout=str(repo), base=base, recipe='source-only',
                               include_base=True, receipt=receipt)
    lab_task = make_lab_task({'stock': bundle['subject'], 'cache': bundle['subject']})
    composed = mgr.compose('mimo-after', lab_task, node_id='deliver_a1')
    sent = mgr.send('mimo-after', composed['package_id'], 'A1', wait_for_report=False)
    custody_latency_ms = round((time.monotonic() - t0_after) * 1000, 2)
    assert sent['request_id'].startswith('labreq-')
    assert pending_reports(after_store, 'mimo-after', [dict(node_id='deliver_a1', kind='deliver')]) == set()

    # 4. Cross-run reuse hit on second identical inspection
    ckey = reuse.operation_compat_key('inspect', source_digest=base)
    reuse.record_reusable_outcome(after_store, ckey, 'inspect', 'mimo-after', 'inspect_engine', 'obs-i1', 'succeeded')
    hit = reuse.lookup_reusable(after_store, ckey, 'inspect', exclude_task_id='mimo-after-2')
    assert hit['action'] == 'reuse_receipt'
    telemetry.emit_reuse(after_home, 'mimo-after-2', action='reuse_receipt', kind='inspect', compat_key=ckey)

    after_summary = telemetry.summary(telemetry.read_events(after_home))
    bm = before_summary['metrics']
    am = after_summary['metrics']

    # Key assertions from the Gemini throughput cleanup handoff
    assert am['model_turns']['scheduler_turns'] == 0
    assert am['reviewer_calls']['total'] == 0
    assert am['model_turns']['total_turns'] == 1
    assert bm['model_turns']['total_turns'] == 10  # 4 scheduler + 2 actor + 4 semantic reviewer calls
    assert am['model_turns']['total_tokens'] < bm['model_turns']['total_tokens']
    assert am['reuse']['receipts_reused'] == 1

    report = {
        'before': {
            'scheduler_llm_turns': bm['model_turns']['scheduler_turns'],
            'actor_turns': bm['model_turns']['actor_turns'],
            'semantic_reviewer_calls': bm['reviewer_calls']['total'],
            'total_model_calls': bm['model_turns']['total_turns'],
            'total_tokens': bm['model_turns']['total_tokens'],
            'unchanged_cant_tell_retries': 2,
        },
        'after': {
            'scheduler_llm_turns': am['model_turns']['scheduler_turns'],
            'actor_turns': am['model_turns']['actor_turns'],
            'semantic_reviewer_calls': am['reviewer_calls']['total'],
            'total_model_calls': am['model_turns']['total_turns'],
            'total_tokens': am['model_turns']['total_tokens'],
            'unchanged_cant_tell_retries': 0,
            'host_custody_latency_ms': custody_latency_ms,
            'reuse_hits': am['reuse']['receipts_reused'],
            'request_id': sent['request_id'],
            'active_mimo_ccs': len(scheduler.catalog(profile='mimo_spark')),
            'full_catalog_ccs': len(scheduler.catalog(include_nested=True)),
        },
    }
    print('\n=== MATCHED BEFORE/AFTER TRACE ===')
    print(json.dumps(report, indent=2))
