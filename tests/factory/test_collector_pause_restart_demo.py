"""Deliverable #2: Collector pause & restart demo (A1, A2 for Task A; B1 for Task B) + negative falsifiers."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from jiuwenswarm.factory import lab_build, lab_collect
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_manager import LabManager, report_problems
from jiuwenswarm.factory.source_workbench import Workbench
from jiuwenswarm.factory.store import ScopeDenied, Store
from test_lab_manager import lab_task as make_lab_task, good_report


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _init_c_repo(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.email', 'test@factory')
    _git(root, 'config', 'user.name', 'Factory Test')
    (root / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.16)\nproject(demo C)\nadd_executable(app main.c util.c)\n'
    )
    (root / 'main.c').write_text('#include <stdio.h>\nint util(void);\nint main(void){printf("val %d\\n", util());return 0;}\n')
    (root / 'util.c').write_text('int util(void){return 1;}\n')
    _git(root, 'add', '.')
    _git(root, 'commit', '-q', '-m', 'base')
    return _git(root, 'rev-parse', 'HEAD')


def _make_source_candidate(store, manager, task_id, repo_dir, base, val, idem_key, node_id):
    (repo_dir / 'util.c').write_text(f'int util(void){{return {val};}}\n')
    wb = Workbench(store, task_id)
    receipt = wb.verify_change({'base_commit': base})
    assert receipt['base_commit'] == base and receipt['head_tree']
    bundle = manager.source_bundle(task_id, checkout=str(repo_dir), base=base, recipe='source-only',
                                   include_base=True, receipt=receipt)
    lab_task = make_lab_task({'stock': bundle['subject'], 'cache': bundle['subject']})
    composed = manager.compose(task_id, lab_task, node_id=node_id)
    sent = manager.send(task_id, composed['package_id'], idem_key, wait_for_report=False)
    return sent, composed['package_id'], bundle


def test_collector_pause_restart_demo_a1_a2_b1_and_negative_falsifiers(tmp_path):
    store = Store(tmp_path / 'factory-home')
    repo_a = store.home / 'agent-workspace' / 'repo_a'
    repo_b = store.home / 'agent-workspace' / 'repo_b'
    base_a = _init_c_repo(repo_a)
    base_b = _init_c_repo(repo_b)

    store.create_task(dict(task_id='task-A', objective='Option A MoE treatments', contract_id='star-deepseek-v2',
                           allowed_effects=['workspace.write'],
                           source=dict(subpath='repo_a', pre_integration_commit=base_a),
                           constraints=dict(local_commits=True, lab_delivery='custody')))
    store.create_task(dict(task_id='task-B', objective='Option B KV treatment', contract_id='star-deepseek-v2',
                           allowed_effects=['workspace.write'],
                           source=dict(subpath='repo_b', pre_integration_commit=base_b),
                           constraints=dict(local_commits=True, lab_delivery='custody')))

    manager = LabManager(store, route='mailbox')

    # Queue A1, A2 (Task A) and B1 (Task B) into one durable mailbox
    sent_a1, pkg_a1, _ = _make_source_candidate(store, manager, 'task-A', repo_a, base_a, 11, 'A1', 'deliver_a1')
    sent_a2, pkg_a2, _ = _make_source_candidate(store, manager, 'task-A', repo_a, base_a, 22, 'A2', 'deliver_a2')
    sent_b1, pkg_b1, _ = _make_source_candidate(store, manager, 'task-B', repo_b, base_b, 33, 'B1', 'deliver_b1')

    req_a1, req_a2, req_b1 = sent_a1['request_id'], sent_a2['request_id'], sent_b1['request_id']
    assert len({req_a1, req_a2, req_b1}) == 3

    # LM-02: Identical retry returns exact same receipt; changed payload under same key is rejected
    assert manager.send('task-A', pkg_a1, 'A1', wait_for_report=False)['request_id'] == req_a1
    with pytest.raises(ValueError, match='different lab package'):
        manager.send('task-A', pkg_a2, 'A1', wait_for_report=False)

    # Durable queue preserves accepted receipt order
    queued = manager.mailbox.queued_requests()
    assert queued == [req_a1, req_a2, req_b1]

    # Pause Factory collection: single LabAgent executes A1, confirms clean target, then runs A2 & B1 BEFORE A1 is collected!
    runner_script = tmp_path / 'mock_spark_runner.py'
    base_rep = good_report()
    runner_script.write_text(
        'import json, sys\n'
        'from pathlib import Path\n'
        'pkg = json.loads(Path(sys.argv[1]).read_text())\n'
        'out = Path(sys.argv[2])\n'
        '(out / "files").mkdir(parents=True, exist_ok=True)\n'
        '(out / "files" / "samples").write_text("[]")\n'
        'report = ' + repr(base_rep) + '\n'
        'if pkg["package_id"] == ' + repr(pkg_a2) + ':\n'
        '    report["checks"][0]["verdict"] = "fail"\n'
        'builds = {name: {"base_commit": sub["identity"]["base_commit"], "head_tree": sub["identity"]["head_tree"], "recipe": "source-only", "warm": False, "seconds": {"total": 0.5}} for name, sub in pkg["subjects"].items() if (sub.get("payload") or {}).get("format") == "source-bundle"}\nreport["builds"] = builds\n(out / "report.json").write_text(json.dumps(report))\n'
    )
    agent = LabAgent(manager.mailbox, 'spark-gx10-004d', 'command')
    adapter = CommandAdapter(f'{sys.executable} {runner_script} {{package}} {{output}}',
                             tmp_path / 'spark-work', build_sources=False)

    # Process A1, then A2, then B1 completely while Factory collector is PAUSED
    for _ in range(6):
        serve(agent, adapter, once=True, log=lambda _: None)

    t_a1 = agent.mailbox.thread(req_a1); assert t_a1['state'] == 'reported', t_a1
    assert agent.mailbox.thread(req_a2)['state'] == 'reported'
    assert agent.mailbox.thread(req_b1)['state'] == 'reported'

    # Restart Factory Store + LabManager and collect OUT OF ORDER: B1, A2 (fail), A1 (pass)
    restarted_store = Store(tmp_path / 'factory-home')
    restarted_mgr = LabManager(restarted_store, route='mailbox')

    res_b1 = restarted_mgr.report('task-B', req_b1)
    res_a2 = restarted_mgr.report('task-A', req_a2)
    res_a1 = restarted_mgr.report('task-A', req_a1)

    assert res_b1['valid'] and res_b1['report']['verdict'] == 'pass'
    assert res_a2['valid'] and res_a2['report']['verdict'] == 'fail'
    assert res_a1['valid'] and res_a1['report']['verdict'] == 'pass'

    # Replay B1 returns exact same canonical record without duplication
    assert restarted_mgr.report('task-B', req_b1) == res_b1

    # Wrong task routing refused without mutating any delivery
    with pytest.raises(ScopeDenied, match='belongs to another task'):
        restarted_mgr.report('task-A', req_b1)
    with pytest.raises(ScopeDenied, match='belongs to another task'):
        restarted_mgr.report('task-B', req_a1)

    # Wrong delivery node routing refused
    with pytest.raises(ScopeDenied, match='delivery node'):
        restarted_mgr.report('task-A', req_a1, expected_node_id='deliver_a2')

    # A2's custody receipt stays intact even after Lab failure
    a2_req_obs = restarted_store._db.execute(
        'SELECT "values" FROM observations WHERE task_id=? AND obs_id=?',
        ('task-A', f'{req_a2}:request'),
    ).fetchone()
    assert a2_req_obs is not None

    # Negative falsifier 1: missing Lab build receipt on a direct source handoff is refused by report_problems
    pkg_doc = restarted_mgr.mailbox.package(req_a1)
    bad_report = dict(restarted_mgr.mailbox.latest(req_a1, 'report')['body'], builds={})
    problems = report_problems(bad_report, pkg_doc)
    assert any('build receipt' in p.lower() or 'builds' in p.lower() for p in problems), problems

    # Negative falsifier 2: wrong base commit refused by Workbench.verify_change
    with pytest.raises(ValueError):
        Workbench(restarted_store, 'task-A').verify_change({'base_commit': '0' * 40})
