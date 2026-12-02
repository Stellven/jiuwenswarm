"""Node verifier hardening: admitted finals, dispatch bindings, candidate identity, verifier inputs, obligations,
request generations, reviewer packets and the lab-report runtime stage. Offline; no model, no lab hardware."""
import copy
import json
import subprocess

import pytest

from jiuwenswarm.factory import final_binding, node_check, node_contract, scheduler
from jiuwenswarm.factory.scheduler_brief import ccs_root
from jiuwenswarm.factory.node_check import CheckError, NodeChecks
from jiuwenswarm.factory.taskgraph import operator_patch, plan_get, plan_patch, seed_plan

from test_node_check import PASS, Reviewer, git
from test_node_contracts import tiny_nodes, write_contract
from test_node_kit_fixtures import RoleReviewer, check_diff, complete_diff
from test_node_finalize import CC, good_final, preliminary_nodes

VERIFY = '''import json, subprocess, sys
packet = json.load(sys.stdin)
inputs = packet["inputs"]
diff = open(inputs["diff_path"]).read() if inputs.get("diff_path") else subprocess.run(
    ["git", "-C", inputs["checkout"], "diff", "HEAD"], capture_output=True, text=True).stdout
ok = "BAD" not in diff
checks = [dict(name="no_bad_marker", status="pass" if ok else "fail", stage="native CC execution", detail="")]
print(json.dumps(dict(outcome="ok", outputs=dict(done=ok, checks=checks))))
'''
THING = '''cc: '2'
id: test.build_thing
version: 1.0.0
materials:
  method:
    path: METHOD.md
bindings:
  default:
    kind: native
    command: ['{python}', '{bundle}/run.py']
capabilities:
  verify:
    does: Check a thing diff.
    takes:
      checkout: text
      diff_path: {kind: text, optional: true}
      expect_range: {kind: json, optional: true}
      tolerance: {kind: json, optional: true}
      opaque: {kind: json, optional: true}
      budget: {kind: json, optional: true}
      pack: {kind: json, optional: true}
      flags: {kind: json, optional: true}
      skip_slow_checks: {kind: json, optional: true}
    gives:
      done: json
      checks: json
    needs: [python]
    changes: [workspace.read, process.exec]
'''
CHECKOUT_ONLY = THING.replace('test.build_thing', 'test.checkout_only').replace(
    "      diff_path: {kind: text, optional: true}\n", '')
PACK = '''cc: '2'
id: test.pack_thing
version: 1.0.0
bindings:
  default:
    kind: native
    command: ['{python}', '{bundle}/run.py']
capabilities:
  verify:
    does: Check a pack.
    takes:
      pack: text
      tolerance: {kind: json, optional: true}
    gives:
      done: json
      checks: json
      result: {kind: json, optional: true}
    needs: [python]
    changes: [process.exec]
'''
PACK_VERIFY = """import json, sys
from pathlib import Path

pack = Path(json.load(sys.stdin)["inputs"]["pack"])
size = len(pack.read_bytes())
row = dict(name="census", status="pass" if size else "fail", stage="native CC execution", detail=f"{size} bytes")
print(json.dumps(dict(outcome="ok", outputs=dict(done=bool(size), checks=[row], result=dict(size_bytes=size)))))
"""


@pytest.fixture
def ccs(tmp_path, monkeypatch):
    from test_node_kit_fixtures import classify_capsule
    root = tmp_path / 'ccs'
    for name, yaml_text, script in (('thing', THING, VERIFY), ('checkout_only', CHECKOUT_ONLY, VERIFY),
                                    ('pack', PACK, PACK_VERIFY)):
        (root / name).mkdir(parents=True)
        (root / name / 'cc.yaml').write_text(yaml_text)
        (root / name / 'run.py').write_text(script)
        (root / name / 'METHOD.md').write_text('# Method\nKeep the feature off by default.\n')
        classify_capsule(root / name)
    original = node_check.capsule_folder
    def lookup(cc, roots=None):
        return original(cc, [root] if roots is None and cc.startswith('test.') else roots)
    monkeypatch.setattr(node_check, 'capsule_folder', lookup)
    from jiuwenswarm.factory import scheduler_brief
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: root)
    return root


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / 'checkout'
    repo.mkdir()
    git(tmp_path, 'init', '-q', str(repo))
    (repo / 'a.c').write_text('int a;\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'base')
    return repo


def new_task(store, tmp_path, task_id, nodes, constraints=None):
    (tmp_path / task_id).mkdir()
    store.create_task(dict(task_id=task_id, objective='o', contract_id=write_contract(tmp_path / task_id, nodes),
                           constraints=constraints or {}))
    seed_plan(store, store.get_task(task_id))
    store.advance_decision(task_id, 0, {'hypothesis': 'SECRET-BUILDER-REASONING work the planned nodes'})


def node_of(store, task_id, node_id):
    return next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)


def update(store, task_id, **change):
    return plan_patch(store, task_id, {'update': [change]}, plan_get(store, task_id)['rev'], 1)


@pytest.fixture
def prelim(store, tmp_path, ccs, checkout):
    """integrate (preliminary: the scheduler binds a capsule and fills a tolerance) -> build -> deliver."""
    new_task(store, tmp_path, 'pf', preliminary_nodes())
    return store, NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs]), checkout


# ---- item 1: the admitted final at check start, running and done ------------------------------------------------
def test_a_preliminary_node_is_not_checked_run_or_closed_before_its_final(prelim):
    store, checks, checkout = prelim
    (checkout / 'a.c').write_text('int a = 1;\n')
    with pytest.raises(CheckError, match='no current admitted final'):
        checks.start('pf', 'integrate', checkout=checkout, background=False)
    with pytest.raises(ValueError, match='cannot run: .*admitted final'):
        update(store, 'pf', node_id='integrate', state='running')
    with pytest.raises(ValueError, match='cannot be done: needs its admitted final'):
        update(store, 'pf', node_id='integrate', state='done', evidence_ids=['pf'])
    with pytest.raises(ValueError, match='scheduler finalizes'):
        final_binding.require_final(store, 'pf', 'integrate', purpose='dispatch')
    assert final_binding.current_final(store, 'pf', 'integrate') is None


def test_the_node_closes_only_with_a_check_derived_from_its_final(prelim):
    store, checks, checkout = prelim
    admitted = scheduler.finalize(store, 'pf', 'integrate', good_final(), 'tolerance 2')
    final = final_binding.current_final(store, 'pf', 'integrate')
    assert final['digest'] == admitted['digest'] and final['check'] == node_contract.check_spec(good_final())
    assert final['check'] != node_contract.check_spec(preliminary_nodes()['nodes'][0])  # stricter: a tolerance and a criterion
    final_binding.freeze_binding(store, 'pf', 'integrate', ccs_roots=checks.ccs_roots)
    update(store, 'pf', node_id='integrate', state='running')
    (checkout / 'a.c').write_text('int a = 1;\n')
    ids, result = complete_diff(checks, 'pf', checkout)
    assert result['passed'] and result['generation']['final'] == admitted['digest'] and result['binding']
    part = node_check.signoffs(store, 'pf', node_of(store, 'pf', 'integrate'))[CC]
    row, = part['measurements']
    assert row['entry']['inputs']['tolerance'] == 2
    assert final_binding.binding_record(store, 'pf', 'integrate', row['binding'])['final_digest'] == admitted['digest']
    graph = update(store, 'pf', node_id='integrate', state='done', evidence_ids=ids)
    assert next(n for n in graph['nodes'] if n['node_id'] == 'integrate')['state'] == 'done'


def test_a_siblings_final_checks_never_stand_in(prelim):
    store, checks, checkout = prelim
    scheduler.finalize(store, 'pf', 'integrate', good_final(), 'tolerance 2')
    finalized = node_of(store, 'pf', 'integrate')['check']
    rev = plan_get(store, 'pf')['rev']
    with pytest.raises(ValueError, match='keep the kind and checks'):
        plan_patch(store, 'pf', {'add': [dict(node_id='integrate_b', kind='integrate', title='again', node_contract='integrate',
                                              check=finalized)]}, rev, 1)
    prelim_check = node_contract.check_spec(preliminary_nodes()['nodes'][0])
    plan_patch(store, 'pf', {'add': [dict(node_id='integrate_b', kind='integrate', title='again', node_contract='integrate',
                                          check=prelim_check)]}, rev, 1)
    (checkout / 'a.c').write_text('int a = 1;\n')
    with pytest.raises(CheckError, match='no current admitted final'):
        checks.start('pf', 'integrate_b', checkout=checkout, background=False)


def test_reopen_drops_the_final_and_its_check(prelim):
    store, checks, checkout = prelim
    scheduler.finalize(store, 'pf', 'integrate', good_final(), 'tolerance 2')
    (checkout / 'a.c').write_text('int a = 1;\n')
    old_ids, old = complete_diff(checks, 'pf', checkout)
    assert old['passed']
    operator_patch(store, 'pf', 'reopen', 'integrate', 'rerun')
    node = node_of(store, 'pf', 'integrate')
    assert 'final_contract' not in node and node['check'] == node_contract.check_spec(preliminary_nodes()['nodes'][0])
    with pytest.raises(ValueError, match='admitted final'):
        update(store, 'pf', node_id='integrate', state='done', evidence_ids=[old['obs_id']])
    changed = good_final()
    changed['ccs'][0]['checker']['tools'][0]['inputs']['tolerance'] = 1
    refused = scheduler.finalize(store, 'pf', 'integrate', changed, 'change a pinned checker input')
    assert not refused['admitted'] and any('pinned input' in p for p in refused['problems'])
    tighter = good_final()
    tighter['outputs'][0]['criteria'].append('The reopened change still preserves the default.')
    second = scheduler.finalize(store, 'pf', 'integrate', tighter, 'tighter after the reopen')
    assert second['admitted'], second
    assert final_binding.current_final(store, 'pf', 'integrate')['generation'] > 0
    with pytest.raises(ValueError, match='sign-off'):  # the pre-reopen check no longer counts
        update(store, 'pf', node_id='integrate', state='done', evidence_ids=[old['obs_id']])
    ids, again = complete_diff(checks, 'pf', checkout)
    assert again['passed'] and not again.get('cached') and again['generation']['final'] == second['digest']
    update(store, 'pf', node_id='integrate', state='done', evidence_ids=ids)


def test_a_legacy_contract_runs_as_written(store, tmp_path, ccs, checkout):
    new_task(store, tmp_path, 'lg', tiny_nodes())
    marker = final_binding.require_final(store, 'lg', 'integrate', purpose='its check')
    assert marker['legacy'] and marker['final']['node_id'] == 'integrate'
    (checkout / 'a.c').write_text('int a = 1;\n')
    ids, result = complete_diff(NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs]), 'lg', checkout)
    assert result['passed'] and result['binding']
    update(store, 'lg', node_id='integrate', state='running')
    update(store, 'lg', node_id='integrate', state='done', evidence_ids=ids)


# ---- item 3: the dispatch binding ---------------------------------------------------------------------------
def child_nodes():
    """integrate (as written) -> build (preliminary: binds a capsule) -> deliver."""
    nodes = tiny_nodes()
    build = nodes['nodes'][1]
    build.update(stage='preliminary', work=dict(eligible_ccs=[CC]),
                 slots=[dict(id='bind', at='ccs', kind='ccs', **{'from': 'catalog'})])
    return nodes


def build_final():
    from jiuwenswarm.factory.node_finalize import draft_final
    final = draft_final(child_nodes()['nodes'][1])
    final['verifier']['review'] = True
    return final


def pass_integrate(store, task_id, checks, checkout, text='int a = 1;\n'):
    (checkout / 'a.c').write_text(text)
    ids, result = complete_diff(checks, task_id, checkout)
    update(store, task_id, node_id='integrate', state='done', evidence_ids=ids)
    return result['measurements'][0]


def test_binding_freezes_the_parent_output_and_a_parent_reopen_invalidates_it(store, tmp_path, ccs, checkout):
    new_task(store, tmp_path, 'bd', child_nodes(), dict(finalize_ahead_of_dependencies=True))
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    proposal = scheduler.finalize(store, 'bd', 'build', build_final(), 'bind the evidence capsule')
    assert proposal['admitted'], proposal
    with pytest.raises(ValueError, match='dependency integrate is proposed'):  # a preview, not a dispatch
        final_binding.dispatch_binding(store, 'bd', 'build')
    first = pass_integrate(store, 'bd', checks, checkout)
    binding = final_binding.freeze_binding(store, 'bd', 'build')
    assert binding['inputs']['change']['check'] == first['obs_id'] and binding['dependencies'][0]['node_id'] == 'integrate'
    assert CC in binding['releases'] and binding['final_digest']
    final_binding.require_binding_current(store, 'bd', 'build', binding)
    operator_patch(store, 'bd', 'reopen', 'integrate', 'replace the change')
    assert 'final_contract' not in node_of(store, 'bd', 'build')  # the proposed, finalized child is unfinalized too
    with pytest.raises(ValueError, match='no longer current'):
        final_binding.require_binding_current(store, 'bd', 'build', binding)
    assert final_binding.current_final(store, 'bd', 'build') is None


def test_two_producers_of_one_input_are_ambiguous(store, tmp_path, ccs, checkout):
    new_task(store, tmp_path, 'tw', child_nodes())
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    pass_integrate(store, 'tw', checks, checkout)
    integrate = node_of(store, 'tw', 'integrate')
    plan_patch(store, 'tw', {'add': [dict(node_id='integrate_b', kind='integrate', title='twin', node_contract='integrate',
                                          check=integrate['check'])]}, plan_get(store, 'tw')['rev'], 1)
    (checkout / 'a.c').write_text('int a = 2;\n')
    ids, twin = complete_diff(checks, 'tw', checkout, node='integrate_b')
    update(store, 'tw', node_id='integrate_b', state='done', evidence_ids=ids)
    update(store, 'tw', node_id='build', depends_on=['integrate', 'integrate_b'])
    scheduler.finalize(store, 'tw', 'build', build_final(), 'bind')
    with pytest.raises(ValueError, match='exactly one dependency implementing integrate, found 2'):
        final_binding.dispatch_binding(store, 'tw', 'build')


def test_capsule_content_drift_under_the_same_version_breaks_the_binding(prelim, ccs):
    store, checks, checkout = prelim
    scheduler.finalize(store, 'pf', 'integrate', good_final(), 'tolerance 2')
    (checkout / 'a.c').write_text('int a = 1;\n')
    ids, result = complete_diff(checks, 'pf', checkout)
    (ccs / 'thing' / 'METHOD.md').write_text('# Method\nAnything goes.\n')  # same version 1.0.0
    with pytest.raises(ValueError, match='capsule test.build_thing content'):
        update(store, 'pf', node_id='integrate', state='done', evidence_ids=ids)


# ---- item 4: closure binds the candidate that passed ----------------------------------------------------------
def test_a_checkout_changed_after_its_pass_cannot_close(store, tmp_path, ccs, checkout):
    new_task(store, tmp_path, 'cd', tiny_nodes())
    (checkout / 'a.c').write_text('int a = 1;\n')
    ids, result = complete_diff(NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs]), 'cd', checkout)
    (checkout / 'a.c').write_text('int a = 2; /* BAD */\n')  # no new check
    with pytest.raises(ValueError, match='no longer holds the work'):
        update(store, 'cd', node_id='integrate', state='done', evidence_ids=ids)
    (checkout / 'a.c').write_text('int a = 1;\n')
    update(store, 'cd', node_id='integrate', state='done', evidence_ids=ids)


def test_a_patch_is_not_credited_to_a_checkout_only_verifier(store, ccs, checkout, tmp_path):
    store.advance_decision('t', 0, {'hypothesis': 'h'})
    plan_patch(store, 't', {'add': [dict(node_id='n', kind='integrate', title='x',
                                         check=dict(verifier='test.checkout_only.verify', stage='native CC execution'))]}, 0, 1)
    patch = tmp_path / 'change.diff'
    patch.write_text('--- a/a.c\n+++ b/a.c\n@@ -1 +1 @@\n-int a;\n+int a = 9;\n')
    with pytest.raises(CheckError, match='reads the checkout, not a patch'):
        NodeChecks(store, ccs_roots=[ccs]).start('t', 'n', checkout=checkout, diff_path=patch, background=False)


def succeeded_build(store, task_id, node_id, image):
    attempt = store.create_attempt(task_id, dict(kind='build', idem_key=f'b-{node_id}', fingerprint='f',
                                                 request={'node_id': node_id}))
    store.transition_attempt(task_id, attempt['attempt_id'], 'running')
    store.transition_attempt(task_id, attempt['attempt_id'], 'succeeded')
    store.put_artifact(task_id, attempt['attempt_id'] + ':receipt', json.dumps(dict(image_id=image)).encode(),
                       'application/json', attempt['attempt_id'])
    return attempt['attempt_id']


def test_an_image_must_come_from_this_node_or_an_upstream_build(store):
    store.advance_decision('t', 0, {'hypothesis': 'h'})
    image_check = {'outputs': [dict(name='image', kind='image')]}
    plan_patch(store, 't', {'add': [dict(node_id='a', kind='integrate', title='a', check=image_check),
                                    dict(node_id='b', kind='integrate', title='b', check=image_check),
                                    dict(node_id='c', kind='integrate', title='c', check=image_check, depends_on=['a'])]},
               0, 1)
    built = succeeded_build(store, 't', 'a', 'sha256:aa')
    checks = NodeChecks(store)
    sibling = checks.start('t', 'b', refs=dict(build_attempt_id=built, image_id='sha256:aa'))
    assert not sibling['passed'] and 'submitted for node a' in sibling['reason']
    assert sibling['failure']['outcome'] == 'fail' and sibling['failure']['candidate']['refs']['build_attempt_id'] == built
    own = checks.start('t', 'a', refs=dict(build_attempt_id=built, image_id='sha256:aa'))
    assert own['passed'] and 'reused_build_of' not in own['found']
    update(store, 't', node_id='a', state='done', evidence_ids=[own['obs_id']])
    shared = checks.start('t', 'c', refs=dict(build_attempt_id=built, image_id='sha256:aa'))
    assert shared['passed'] and shared['found']['reused_build_of'] == 'a'  # built once, reuse recorded


# ---- item 6: verifier inputs ----------------------------------------------------------------------------------
@pytest.fixture
def pack_node(store, ccs, tmp_path):
    store.advance_decision('t', 0, {'hypothesis': 'h'})
    plan_patch(store, 't', {'add': [dict(node_id='p', kind='measure', title='pack',
                                         check={'outputs': [dict(name='pack', kind='evidence',
                                                                 verifier='test.pack_thing.verify',
                                                                 stage='native CC execution')]})]}, 0, 1)
    pack = tmp_path / 'a.gguf'
    pack.write_bytes(b'candidate pack')
    record = store.append_observation('t', dict(kind='measurement', values=dict(node_id='p', pack=str(pack))))
    return store, NodeChecks(store, ccs_roots=[ccs]), record['obs_id'], pack


def test_a_declared_subject_input_is_accepted_and_recorded(pack_node):
    store, checks, cited, pack = pack_node
    result = checks.start('t', 'p', refs={'evidence_ids': [cited]}, verifier_inputs={'pack': str(pack)},
                          background=False)
    assert result['passed'] and result['inputs_sha256'] == node_check._sha({'pack': str(pack)})
    row, = node_check.checks_for(store, 't', 'p')
    assert row['subject_inputs'] == ['pack']
    assert row['file_digests'][str(pack)] == node_check._sha(pack.read_bytes())


def test_a_changed_pack_is_checked_against_its_new_bytes(pack_node):
    store, checks, cited, pack = pack_node
    inputs = dict(refs={'evidence_ids': [cited]}, verifier_inputs={'pack': str(pack)}, background=False)
    first = checks.start('t', 'p', **inputs)
    assert first['passed']
    pack.write_bytes(b'')
    second = checks.start('t', 'p', **inputs)
    assert second['outcome'] == 'fail' and first['check_id'] != second['check_id']
    assert second['verifier']['checks'][0]['detail'] == '0 bytes'


def test_another_pack_or_a_policy_switch_is_refused(pack_node):
    store, checks, cited, pack = pack_node
    other = pack.with_name('other.gguf')
    other.write_bytes(b'other pack')
    with pytest.raises(CheckError, match='not among the cited records'):
        checks.start('t', 'p', refs={'evidence_ids': [cited]}, verifier_inputs={'pack': str(other)}, background=False)
    with pytest.raises(CheckError, match='tolerance is an optional \\(policy\\) input'):
        checks.start('t', 'p', refs={'evidence_ids': [cited]}, verifier_inputs={'pack': str(pack), 'tolerance': 9},
                     background=False)
    with pytest.raises(CheckError, match='skip is not an input'):
        checks.start('t', 'p', refs={'evidence_ids': [cited]}, verifier_inputs={'pack': str(pack), 'skip': True},
                     background=False)


# ---- item 7: every obligation has a mandatory decider ------------------------------------------------------
def test_criteria_need_a_mandatory_decision():
    node = dict(node_id='n', evidence_obligations=['semantic_assessment'],
                outputs=[dict(name='r', kind='evidence', criteria=['The census matches.'])],
                ccs=[dict(cc='test.pack_thing', outputs=['r'], checker={'tools': []})], verifier=dict(review=False))
    assert any('no mandatory decision' in f for f in node_contract.obligation_problems(node))
    assert all('semantic_assessment' in item for item in node_contract.obligation_problems(node, host_checked={'r'}))
    node['ccs'][0]['checker'] = {'tools': [{'tool':'test.pack_thing.verify', 'outputs': ['r']}]}
    assert any('independent review' in f for f in node_contract.obligation_problems(node))
    node['verifier']['review'] = True
    assert node_contract.obligation_problems(node) == []


@pytest.mark.parametrize('status', ['skipped', 'inconclusive', 'info'])
def test_mandatory_rows_exclude_information_but_require_checks(store, tmp_path, ccs, checkout, status):
    nodes = tiny_nodes()
    nodes['nodes'][0]['evidence_obligations'] = ['mandatory_checks']
    new_task(store, tmp_path, 'mandatory', nodes)
    script = ccs / 'thing/run.py'
    extra = f'checks=checks + [dict(name="fixture", status="{status}", stage="fixture")]'
    script.write_text(script.read_text().replace('checks=checks', extra))
    (checkout / 'a.c').write_text('int improved;')
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    part = check_diff(checks, 'mandatory', checkout)
    candidates = {'change': {'checkout': str(checkout)}}
    if status == 'info':
        assert part['passed'] and part['tool_rows'][-1]['status'] == 'info'
        assert checks.start('mandatory', 'integrate', 'node', candidates=candidates, background=False)['passed']
    else:
        assert not part['passed'] and 'mandatory_checks' in part['reason']
        with pytest.raises(ValueError, match='passing sign-off'):
            checks.start('mandatory', 'integrate', 'node', candidates=candidates, background=False)


def test_host_judged_evidence_must_belong_to_the_node(store, tmp_path, ccs):
    nodes = tiny_nodes()
    nodes['nodes'][1]['outputs'].append(dict(name='notes', kind='evidence'))
    new_task(store, tmp_path, 'ev', nodes)
    checks = NodeChecks(store)
    unrelated = store.append_observation('ev', dict(kind='measurement', values=dict(node_id='integrate', x=1)))
    mine = store.append_observation('ev', dict(kind='measurement', values=dict(node_id='build', x=2)))
    # build depends on integrate; check its evidence output directly (host checks do not need the dependency here)
    node = node_of(store, 'ev', 'build')
    entry = next(e for e in node['check']['outputs'] if e['name'] == 'notes')
    bad = checks.host_check(store.get_task('ev'), node, entry, {'evidence_ids': [unrelated['obs_id']]})
    assert not bad['passed'] and 'not linked to node build' in bad['reason']
    good = checks.host_check(store.get_task('ev'), node, entry, {'evidence_ids': [mine['obs_id']]})
    assert good['passed']


# ---- item 8: request generations --------------------------------------------------------------------------
def test_only_the_latest_request_decides_even_when_an_older_one_finishes_last(store, tmp_path, ccs, checkout, monkeypatch):
    new_task(store, tmp_path, 'rq', tiny_nodes())
    monkeypatch.setattr(node_check, '_spawn', lambda *a, **k: None)
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    (checkout / 'a.c').write_text('int a = 1;\n')
    a = check_diff(checks, 'rq', checkout, background=True)
    (checkout / 'a.c').write_text('int a = 2; /* BAD */\n')
    b = check_diff(checks, 'rq', checkout, background=True)
    def finish(reservation):
        packet = checks._root() / reservation['check_id'] / 'request.json'
        return checks._decide(json.loads(packet.read_text()))
    assert finish(b)['outcome'] == 'fail'
    (checkout / 'a.c').write_text('int a = 1;\n')
    old = finish(a)
    assert old['passed']
    with pytest.raises(ValueError, match='no_bad_marker'):
        update(store, 'rq', node_id='integrate', state='done', evidence_ids=[old['obs_id']])


def test_a_late_result_across_a_reopen_decides_nothing(store, tmp_path, ccs, checkout, monkeypatch):
    new_task(store, tmp_path, 'lr', tiny_nodes())
    monkeypatch.setattr(node_check, '_spawn', lambda *a, **k: None)
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    (checkout / 'a.c').write_text('int a = 1;\n')
    queued = check_diff(checks, 'lr', checkout, background=True)
    operator_patch(store, 'lr', 'reopen', 'integrate', 'driver fix')
    result = checks._decide(json.loads((checks._root() / queued['check_id'] / 'request.json').read_text()))
    assert result['outcome'] == 'error' and 'reopen' in result['reason']
    assert node_check.signoffs(store, 'lr', node_of(store, 'lr', 'integrate')) == {}


def test_a_reviewer_timeout_is_an_error_and_the_same_bytes_are_checked_again(store, tmp_path, ccs, checkout):
    class Timeout(RoleReviewer):
        def __call__(self, prompt, **session):
            raise subprocess.TimeoutExpired('reviewer', 1)

    new_task(store, tmp_path, 'to', tiny_nodes())
    (checkout / 'a.c').write_text('int a = 1;\n')
    timeout = check_diff(NodeChecks(store, reviewer=Timeout(), ccs_roots=[ccs]), 'to', checkout)
    assert timeout['outcome'] == 'error' and 'TimeoutExpired' in timeout['reason']
    reviewer = RoleReviewer()
    retry = check_diff(NodeChecks(store, reviewer=reviewer, ccs_roots=[ccs]), 'to', checkout)
    assert retry['passed'] and not retry.get('cached') and len(reviewer.packets) == 1


def test_a_failed_check_exposes_what_the_scheduler_needs(store, tmp_path, ccs, checkout):
    new_task(store, tmp_path, 'fl', tiny_nodes())
    (checkout / 'a.c').write_text('int a = 2; /* BAD */\n')
    failed = check_diff(NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs]), 'fl', checkout)
    history = node_check.part_failures(store, 'fl', node_of(store, 'fl', 'integrate'))
    assert history[0]['obs_id'] == failed['obs_id'] and history[0]['findings']
    assert failed['tool_rows'][0]['name'] == 'no_bad_marker'
    assert 'no_bad_marker' in history[0]['findings'][0]['what']
    assert failed['measurements'][0]['diff_sha256'] and failed['measurements'][0]['head']


# ---- item 9: reviewer packets -------------------------------------------------------------------------------
def test_an_evidence_reviewer_never_sees_builder_reasoning(store):
    store.advance_decision('t', 0, {'hypothesis': 'SECRET-DECISION-REASONING'})
    plan_patch(store, 't', {'add': [dict(node_id='ev', kind='report', title='records',
                                         check={'outputs': [dict(name='records', kind='evidence', review=True)]})]}, 0, 1)
    note = store.put_artifact('t', 'notes', b'SECRET-ARTIFACT-PREVIEW', 'text/plain', None)
    data = store.put_artifact('t', 'numbers', json.dumps({'tokens_per_s': 5, 'reasoning': 'SECRET-JSON'}).encode(),
                              'application/json', None)
    measured = store.append_observation('t', dict(kind='measurement', values=dict(tokens_per_s=7,
                                                                                  rationale='SECRET-OBS-RATIONALE')))
    reviewer = Reviewer(PASS)
    result = NodeChecks(store, reviewer=reviewer).start(
        't', 'ev', refs={'evidence_ids': ['t:decision:1', note['artifact_id'], data['artifact_id'], measured['obs_id']]},
        background=False)
    prompt = reviewer.prompts[0]
    assert result['passed'] and 'tokens_per_s' in prompt
    assert not any(s in prompt for s in ('SECRET-DECISION', 'SECRET-ARTIFACT', 'SECRET-JSON', 'SECRET-OBS'))
    assert store.artifact_bytes('t', result['review']['packet_artifact']).decode() == prompt


def test_a_blocking_reviewer_cannot_pass_a_partial_view(store, ccs, checkout, monkeypatch):
    store.advance_decision('t', 0, {'hypothesis': 'h'})
    plan_patch(store, 't', {'add': [dict(node_id='n', kind='integrate', title='x', check=dict(review=True))]}, 0, 1)
    monkeypatch.setattr(node_check, 'MAX_DIFF', 40)
    (checkout / 'a.c').write_text('int a = 1;\n' + 'int filler;\n' * 20 + 'int b = 2; /* failing change */\n')
    result = NodeChecks(store, reviewer=Reviewer(PASS)).start('t', 'n', checkout=checkout, background=False)
    assert not result['passed'] and 'partial view' in result['reason'] and result['review']['coverage'] == 'partial'


# ---- owner: no lab work inside the graph -------------------------------------------------------------------
def test_a_lab_stage_verifier_is_refused_inside_the_graph(store, ccs, checkout):
    store.advance_decision('t', 0, {'hypothesis': 'h'})
    plan_patch(store, 't', {'add': [dict(node_id='m', kind='integrate', title='x',
                                         check=dict(verifier='test.build_thing.verify', stage='hardware measurement'))]},
               0, 1)
    (checkout / 'a.c').write_text('int a = 1;\n')
    with pytest.raises(CheckError, match='lab-stage check'):
        NodeChecks(store, ccs_roots=[ccs]).start('t', 'm', checkout=checkout, background=False)


# ---- item 13: the runtime stage from the lab manager's validated report ---------------------------------------
@pytest.fixture
def lab_report(store, monkeypatch):
    package = dict(package_id='pkg1', contract=dict(id='c', sha256='cafe'),
                   lab_task=dict(lab_task_id='lt1', tests=[dict(id='parity', check='gate_parity', arms=['cache']),
                                                           dict(id='ttft', arms=['cache'], measure=['ttft_ms'])],
                                 subjects=dict(cache=dict(kind='container_image', identity=dict(id='sha256:img')))))
    store.put_artifact('t', 'lab-package:pkg1', json.dumps(package).encode(), 'application/json', None)
    store.put_artifact('t', 'sealed-stage', json.dumps(dict(image_id='sha256:img')).encode(), 'application/json', None)
    values = dict(request_id='req1', package_id='pkg1', valid=True, problems=[], lab_task_id='lt1', contract='c',
                  contract_sha256='cafe', outcome='completed', lab='lab', summary='s', setup={},
                  results=[dict(test_id='ttft', arm='cache', metric='ttft_ms', unit='ms', value=80)],
                  checks=[dict(test_id='parity', check='gate_parity', verdict='pass')], not_run=[], files=[])
    store.append_observation('t', dict(obs_id='req1:report', kind='lab_report', values=values))
    document = dict(nodes=[dict(node_id='deliver', kind='deliver')], staged_release=dict(runtime_evidence='lab_report'))
    monkeypatch.setattr(node_check, '_staged_document', lambda task: (document, document['staged_release']))
    monkeypatch.setattr(node_check, '_predecessor', lambda *a: dict(node_id='deliver'))
    monkeypatch.setattr(node_check, 'accepted_stage',
                        lambda *a: (None, dict(verifier=dict(sealed_artifact='sealed-stage'))))
    delivery = dict(node_id='deliver', found=dict(request_id='req1', package_id='pkg1', contract_sha256='cafe'))
    return store, delivery, values


def test_the_runtime_stage_reads_a_validated_lab_report(lab_report):
    store, delivery, values = lab_report
    assert node_check.runtime_evidence_source(store.get_task('t')) == 'lab_report'
    measured = NodeChecks(store)._lab_report_measurement('t', dict(node_id='measure'), delivery,
                                                         {'evidence_ids': ['req1:report']})
    assert measured['source'] == 'lab_report' and measured['results'][0]['value'] == 80


@pytest.mark.parametrize('change,message', [
    (lambda v, d: v['checks'].clear(), 'no passing verdict for parity/gate_parity'),
    (lambda v, d: v['checks'][0].update(verdict='fail'), 'no passing verdict'),
    (lambda v, d: v.update(outcome='partial'), 'needs a completed report'),
    (lambda v, d: v.update(valid=False, problems=['files/x: not attached']), 'rejected this report'),
    (lambda v, d: d['found'].update(package_id='pkg2'), 'does not answer the accepted delivery'),
])
def test_release_stays_closed_on_a_bad_or_mismatched_report(lab_report, change, message):
    store, delivery, values = lab_report
    values, delivery = copy.deepcopy(values), copy.deepcopy(delivery)
    values['request_id'] = delivery['found']['request_id'] = 'req2'
    change(values, delivery)
    store.append_observation('t', dict(obs_id='req2:report', kind='lab_report', values=values))
    with pytest.raises(CheckError, match=message):
        NodeChecks(store)._lab_report_measurement('t', dict(node_id='measure'), delivery, {'evidence_ids': ['req2:report']})


def test_release_stays_closed_on_a_stale_image(lab_report, monkeypatch):
    store, delivery, _ = lab_report
    store.put_artifact('t', 'sealed-other', json.dumps(dict(image_id='sha256:other')).encode(), 'application/json', None)
    monkeypatch.setattr(node_check, 'accepted_stage', lambda *a: (None, dict(verifier=dict(sealed_artifact='sealed-other'))))
    with pytest.raises(CheckError, match='another image'):
        NodeChecks(store)._lab_report_measurement('t', dict(node_id='measure'), delivery, {'evidence_ids': ['req1:report']})


def test_scheduler_completion_refuses_a_changed_worktree_and_old_generation(prelim):
    from jiuwenswarm.factory.scheduler_actions import complete_verified_node

    store, checks, checkout = prelim
    assert scheduler.finalize(store, 'pf', 'integrate', good_final(), 'Inspect the exact diff')['admitted']
    source = checkout / 'a.c'
    source.write_text('int a = 1;\n')
    ids, verdict = complete_diff(checks, 'pf', checkout)
    assert verdict['passed'] and len(ids) == 2
    before = plan_get(store, 'pf')
    source.write_text('int a = 2;\n')
    assert complete_verified_node(store, 'pf') is None
    assert plan_get(store, 'pf') == before
    source.write_text('int a = 1;\n')
    operator_patch(store, 'pf', 'reopen', 'integrate', 'This candidate needs a new generation')
    assert scheduler.finalize(store, 'pf', 'integrate', good_final(), 'Recheck in the new generation')['admitted']
    before = plan_get(store, 'pf')
    assert complete_verified_node(store, 'pf') is None
    assert plan_get(store, 'pf') == before


def test_scheduler_completion_uses_the_accepted_diff_for_integration(prelim):
    from jiuwenswarm.factory.parallel import accepted_diffs
    from jiuwenswarm.factory.scheduler_actions import complete_verified_node

    store, checks, checkout = prelim
    assert scheduler.finalize(store, 'pf', 'integrate', good_final(), 'Inspect the exact diff')['admitted']
    (checkout / 'a.c').write_text('int a = 1;\n')
    _, verdict = complete_diff(checks, 'pf', checkout)
    assert complete_verified_node(store, 'pf') == 'integrate'
    check_id, output, digest, data = accepted_diffs(store, 'pf', node_of(store, 'pf', 'integrate'))[0]
    from hashlib import sha256
    assert output == 'change' and check_id == verdict['measurements'][0]['obs_id']
    assert sha256(data).hexdigest() == digest == verdict['measurements'][0]['diff_sha256']
    assert b'+int a = 1;' in data
