"""What the scheduler agent reads: the node briefing, the finalize brief, and the on-demand capsule and evidence reads."""
import copy
import json
from pathlib import Path
import shutil

import pytest

from jiuwenswarm.factory import node_contract, scheduler, scheduler_agent, scheduler_brief
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.node_finalize import check_final, draft_final, digest
from jiuwenswarm.factory.taskgraph import seed_plan

from test_node_contracts import write_contract
from test_node_finalize import CC, good_final, planned, preliminary_nodes, prelim  # noqa: F401 (planned is a fixture)
from test_node_kit_fixtures import contract_capsules

CONTRACTS = Path(scheduler.__file__).with_name('contracts')
BRIEFING = dict(summary='Gate the thing behind FACTORY_THING.',
                facts=['Stock outputs are byte-identical with the gate unset (run 12, evidence obs-1).'],
                pitfalls=['The verifier reads the working change, not a patch file.'],
                how_to_fill=['tolerance: the measured noise of the upstream run, at most 5.'])


def briefed_nodes():
    nodes = preliminary_nodes()
    nodes['nodes'][0]['briefing'] = copy.deepcopy(BRIEFING)
    return nodes


# ---- the briefing field ---------------------------------------------------------------------------------
@pytest.mark.usefixtures('contract_capsules')
def test_a_briefing_validates_is_carried_over_and_may_be_extended():
    nodes = briefed_nodes()
    assert node_contract.problems(nodes) == []
    p = nodes['nodes'][0]
    final = good_final(p)
    assert final['briefing'] == BRIEFING  # draft_final carries it
    assert check_final(p, final, known_ccs={CC}) == []
    final['briefing']['facts'].append('The upstream noise was 1.4 (obs-7).')
    assert check_final(p, final, known_ccs={CC}) == []
    del final['briefing']
    assert check_final(p, final, known_ccs={CC}) == []  # dropping it is not a weakening
    # The final contract document (with the briefing) passes the schema, and its digest covers the briefing.
    document = dict(nodes, nodes=[good_final(p)] + nodes['nodes'][1:])
    assert node_contract.problems(document) == []
    assert digest(good_final(p)) != digest(good_final(preliminary_nodes()['nodes'][0]))


@pytest.mark.parametrize('change', [
    lambda b: b.update(owner='x'), lambda b: b.update(facts='one string'), lambda b: b.update(summary='')])
def test_a_malformed_briefing_is_refused_by_the_schema(change):
    nodes = briefed_nodes()
    change(nodes['nodes'][0]['briefing'])
    assert any('briefing' in p for p in node_contract.problems(nodes))


def test_shipped_contracts_use_v2_for_execution():
    from jiuwenswarm.factory.contract import load, load_for_task, read_snapshot

    for path in sorted(CONTRACTS.glob('*.json')):
        nodes = node_contract.from_contract(read_snapshot(path))
        if nodes:
            if nodes['format'] == node_contract.LEGACY_FORMAT:
                with pytest.raises(ValueError, match=node_contract.V1_CONVERSION_REQUIRED):
                    load(path)
            else:
                assert node_contract.problems(nodes) == [], path.name
    for path in sorted(CONTRACTS.with_name('tasks').glob('*.json')):
        task = json.loads(path.read_text(encoding='utf-8'))
        if task.get('contract_id') in {'muse-2bit-demo-r8', 'muse-q2-ttft-v2'}:
            assert node_contract.from_contract(load_for_task(task, task['contract_id']))['format'] == node_contract.FORMAT


@pytest.mark.usefixtures('contract_capsules')
def test_the_worker_sees_the_briefing_of_a_finalized_node(store, tmp_path):
    store.create_task(dict(task_id='pb', objective='o', contract_id=write_contract(tmp_path, briefed_nodes()), constraints={}))
    seed_plan(store, store.get_task('pb'))
    store.advance_decision('pb', 0, {'hypothesis': 'work the planned nodes'})
    assert scheduler.finalize_brief(store, 'pb', 'integrate')['briefing'] == BRIEFING
    assert scheduler.finalize(store, 'pb', 'integrate', good_final(briefed_nodes()['nodes'][0]), 'r')['admitted']
    item = next(i for i in scheduler.next_work(store, 'pb')['runnable'] if i['node_id'] == 'integrate')
    assert item['briefing'] == BRIEFING
    assert scheduler.brief(scheduler.next_work(store, 'pb'))['runnable'][0]['briefing'] == BRIEFING


# ---- the brief ------------------------------------------------------------------------------------------
def test_the_brief_shows_the_task_the_plan_and_the_capsules(planned, monkeypatch):
    monkeypatch.delenv('JOBQ_DIR', raising=False)
    monkeypatch.delenv('FACTORY_MACHINE_STATE', raising=False)
    brief =scheduler.finalize_brief(planned, 'pf', 'integrate')
    assert brief['schema'] == 'factory.finalize-brief/2'
    assert 'factory.node-contracts' not in brief['task']['contract'].get('extensions', {})  # listed once, below
    assert {'purpose', 'scope', 'arms'} <= set(brief['task']['contract'])
    assert [n['node_id'] for n in brief['task']['node_contracts']] == ['integrate', 'build', 'deliver']
    this = [n for n in brief['plan']['nodes'] if n.get('this')]
    assert [n['node_id'] for n in this] == ['integrate'] and this[0]['objective'].startswith('Add the thing')
    assert brief['neighbours']['hands_to']['objective'] == 'Bundle the change for the lab.'
    capsule = brief['capsules'][CC]
    assert 'capabilities:' in capsule['cc_yaml']['text'] and capsule['files'] and capsule['docs']
    assert capsule['checker_tools_by_output'] == {'change': brief['preliminary']['ccs'][0]['checker']['tools']}
    assert any(f['path'] == 'cc.yaml' for f in capsule['files'])
    assert capsule['used_in_this_run'] == [] and brief['bounds'].get('trimmed') is None
    assert brief['machine'] == {'state': None, 'queue': {'this_task': []}}
    assert scheduler.catalog()[CC]['purpose']  # cc v2 capsules get a purpose from their doc


def test_model_brief_preserves_contract_and_pages_capsule_detail(planned, monkeypatch):
    monkeypatch.setattr(scheduler_brief, 'MODEL_BRIEF_BYTES', 48_000)
    brief = scheduler.finalize_brief(planned, 'pf', 'integrate', model_packet=True)
    assert brief['draft_final'] == draft_final(brief['preliminary'])
    assert brief['bounds']['brief_chars'] == 48_000
    assert scheduler_brief._size(brief) <= 48_000
    rows = scheduler_brief._capsules(
        {'fixture.unrelated': dict(version='1.2.3', purpose='Optional machinery', folder='other')},
        None, {}, 100, detail={CC},
    )
    assert rows['fixture.unrelated']['purpose'] == 'Optional machinery'
    assert 'factory.scheduler.capsule' in rows['fixture.unrelated']['reading']
    assert 'files' not in rows['fixture.unrelated']


def test_compact_model_brief_keeps_latest_note_for_the_node(planned, monkeypatch):
    from jiuwenswarm.factory.operator_notes import publish

    publish(planned.home, 'pf', 'earlier node guidance', node_id='integrate')
    current = publish(planned.home, 'pf', 'use the verified receipt', node_id='integrate')
    publish(planned.home, 'pf', 'another node’s guidance', node_id='deliver')
    publish(planned.home, 'pf', 'the run resumed')
    monkeypatch.setattr(scheduler_brief, 'MODEL_BRIEF_BYTES', 9_000)

    brief = scheduler_brief.finalize_brief(planned, 'pf', 'integrate', model_packet=True)

    assert brief['bounds']['paged']
    assert brief['latest_operator_note']['note_id'] == current['note_id']
    assert brief['latest_operator_note']['text'] == 'use the verified receipt'


def test_delivery_brief_excludes_lab_report_tool_and_shows_agent_only_form(store, tmp_path, contract_capsules):
    from jiuwenswarm.factory.contract import load_for_task

    cc, output = 'factory.lab_manager', 'lab_request'
    shutil.copytree(CONTRACTS.with_name('ccs') / 'lab_manager', contract_capsules / 'lab_manager')
    document = preliminary_nodes()
    delivery = document['nodes'][-1]
    delivery.update(stage='preliminary', verifier=dict(review=True), work=dict(eligible_ccs=[cc]),
                    ccs=[dict(cc=cc, outputs=[output], checker=dict(tools=[]))])
    task_id = 'lab-brief'
    store.create_task(dict(task_id=task_id, objective='Deliver retained evidence',
                           contract_id=write_contract(tmp_path, document)))
    task = store.get_task(task_id)
    seed_plan(store, task)
    brief = scheduler.finalize_brief(store, task_id, 'deliver')
    capsule = brief['capsules'][cc]
    assert capsule['capability_evidence']['check']['checker']
    assert capsule['checker_tools_by_output'] == {output: []}
    assert all(term in brief['rule'] for term in ('fully qualified', 'checker.tools: []', 'agent-only sign-off'))

    contract = load_for_task(task, task['contract_id'])
    final = brief['draft_final']
    for row, refusals in (
        (dict(capability='check', outputs=[output]), ("'capability' was unexpected", "'tool' is a required property")),
        (dict(tool='check', outputs=[output]), ("'check' does not match",)),
        (dict(tool=f'{cc}.check', outputs=[output]), ('no candidate-bound input for a lab_request output',)),
    ):
        wrong = copy.deepcopy(final)
        wrong['ccs'][0]['checker']['tools'] = [row]
        problems = scheduler.proposal_problems(contract, document, delivery, wrong, {cc})
        assert all(any(refusal in problem for problem in problems) for refusal in refusals), problems
    assert final['ccs'][0]['checker']['tools'] == []
    assert scheduler.proposal_problems(contract, document, delivery, final, {cc}) == []


def test_advisory_checker_rows_reuse_metadata_and_exclude_retired_releases(contract_capsules, monkeypatch):
    from jiuwenswarm.factory import node_check

    known = scheduler.catalog()
    known[CC].update(release='qualified-fixture', capabilities=[])
    checked = []

    def check_release(release, capability):
        checked.append((release, capability))
        raise node_check.RetiredVerifier(release, capability, 'replacement', 'fixture migration')

    monkeypatch.setattr(node_check, '_require_active_release', check_release)
    summaries = {}
    eligible = ['test.pack_thing']
    first = scheduler_brief._capsules(known, eligible, {}, 10, prelim(), summaries, advisory=True)
    tighter = scheduler_brief._capsules(known, eligible, {}, 0, prelim(), summaries, advisory=True)
    assert first[CC] == tighter[CC]
    assert tighter[CC]['checker_tools_by_output'] == {'change': []}
    assert checked == [('qualified-fixture', 'verify')]
    assert CC not in scheduler_brief._capsules(known, eligible, {}, 0, prelim(), {}, advisory=False)


def test_the_brief_records_where_a_capsule_was_bound_and_the_done_nodes(planned):
    final = good_final()
    assert scheduler.finalize(planned, 'pf', 'integrate', final, 'tolerance 2 from obs-1')['admitted']
    graph = scheduler._graph(planned, 'pf')
    contracts = node_contract.for_task(planned.get_task('pf'))
    used = scheduler_brief._bound_in_run(planned, 'pf', graph, contracts, 'build')
    assert [{k: u[k] for k in ('node_id', 'node_contract', 'state')} for u in used[CC]] == [
        dict(node_id='integrate', node_contract='integrate', state='proposed')]
    planned.append_observation('pf', dict(kind='capped_run', host_run=dict(by='test'), values=dict(
        recipe='build', request=dict(recipe='build', args=dict(jobs=4)), outcome='ok', seconds=12.5, node_id='integrate',
        result=dict(binary='/x/llama-server'), attempt_id='a1')))
    source = dict(job_id='original', run_id='earlier-run', recorded_at='2026-11-26T01:00:00Z', duration_seconds=1080)
    planned.append_observation('pf', dict(kind='capped_run', host_run=dict(by='test'), values=dict(
        recipe='convert', request=dict(recipe='convert'), outcome='ok', seconds=3.5, node_id='integrate',
        result=dict(census='x' * 200), attempt_id='a2', replayed_from=source)))
    runs = scheduler_brief.capped_runs(planned, 'pf', 'integrate', 8000)
    assert runs[0]['recipe'] == 'build' and runs[0]['args'] == {'jobs': 4} and runs[0]['seconds'] == 12.5
    assert runs[1]['replayed_from'] == source and runs[1]['seconds'] == 3.5


def test_the_brief_history_lists_operator_records_and_all_refusals(planned):
    weak = good_final()
    weak['ccs'][0]['checker']['tools'][0]['inputs']['expect_range'] = [1, 1000]
    scheduler.finalize(planned, 'pf', 'integrate', weak, 'looser')
    planned.append_observation('pf', dict(kind='operator_halt', host_run=dict(by='test'),
                                          values=dict(key='k', node_id='integrate', reason='two failed checks', evidence=[])))
    history = scheduler.finalize_brief(planned, 'pf', 'integrate')['history']
    assert history['refusals'][0]['node_id'] == 'integrate' and 'may only narrow' in ' '.join(history['refusals'][0]['problems'])
    assert history['operator']['halts'][0]['reason'] == 'two failed checks'
    assert history['this_node'] == dict(failures=[], earlier_finals=[], checks=[], capped_runs=[], traces={})


def test_a_large_brief_tightens_its_bounds_and_says_so(planned, monkeypatch):
    planned.append_observation('pf', dict(kind='operator_input', host_run=dict(by='operator import'), values=dict(
        key='big', path='/x', sha256='ab' * 32, bytes=1, how='h', results='r' * 50000)))
    full = len(json.dumps(scheduler.finalize_brief(planned, 'pf', 'integrate')))
    monkeypatch.setattr(scheduler_brief, 'BRIEF_CHARS', full - 1000)
    brief = scheduler.finalize_brief(planned, 'pf', 'integrate')
    assert 'trimmed' in brief['bounds'] and len(json.dumps(brief)) < full


@pytest.mark.usefixtures('contract_capsules')
def test_a_cut_capsule_doc_says_how_to_read_it_whole():
    entry = scheduler.catalog()[CC]
    view = scheduler_brief.capsule_view(CC, entry, file_chars=10)
    doc = view['docs'][0]
    assert len(doc['text']) == 10 and 'factory.scheduler.capsule' in doc['cut'] and doc['path'] in doc['cut']
    assert scheduler_brief.capsule_view(CC, entry, file_chars=0)['docs'][0]['cut'].startswith('Left out')


@pytest.mark.usefixtures('contract_capsules')
def test_a_contract_brief_carries_the_planner_briefing_with_its_neighbors(store, tmp_path):
    nodes = briefed_nodes()
    document = json.loads(open(write_contract(tmp_path, nodes)).read())
    document['contract_id'] = 'briefed-local'
    path = tmp_path / 'briefed-local.json'
    path.write_text(json.dumps(document), encoding='utf-8')
    store.create_task(dict(task_id='mv', objective='o', contract_id=str(path), constraints={}))
    seed_plan(store, store.get_task('mv'))
    by_id = {n['node_id']: n for n in nodes['nodes']}
    briefed = [k for k, n in by_id.items() if n.get('briefing')]
    assert briefed == ['integrate']
    for node_id in briefed:
        brief = scheduler.finalize_brief(store, 'mv', node_id)
        assert brief['briefing'] == by_id[node_id]['briefing'] and brief['task']['contract']['contract_id'] == 'briefed-local'
        assert len(brief['task']['node_contracts']) == len(by_id)
        assert set(brief['capsules']) <= set(by_id[node_id]['work']['eligible_ccs'])
        assert len(json.dumps(brief)) <= scheduler_brief.BRIEF_CHARS


# ---- on-demand reads ------------------------------------------------------------------------------------
def test_capsule_reads_list_and_read_and_stay_inside_the_folder(planned):
    listing = dispatch(planned.scoped('pf'), 'pf', 'scheduler.capsule', {'inputs': {'id': CC}})['capsule']
    assert any(f['path'] == 'cc.yaml' for f in listing['files'])
    one = scheduler_brief.capsule_read(CC, 'cc.yaml')
    assert one['text'].startswith('cc:') or 'capabilities:' in one['text']
    page = scheduler_brief.capsule_read(CC, 'cc.yaml', offset=10)
    assert page['text'] == one['text'][10:10 + scheduler_brief.FILE_CHARS]
    for bad in ('../node_check/cc.yaml', '/etc/passwd', 'C:/Windows/win.ini', '..\\x', 'no-such-file'):
        with pytest.raises(ValueError):
            scheduler_brief.capsule_read(CC, bad)
    with pytest.raises(ValueError, match='Unknown capsule'):
        scheduler_brief.capsule_read('no.such_capsule')
    with pytest.raises(ValueError):
        dispatch(planned.scoped('pf'), 'pf', 'scheduler.capsule', {'inputs': {'id': CC, 'extra': 1}})


def test_evidence_reads_return_a_whole_record_or_artifact(planned, tmp_path):
    record = planned.append_observation('pf', dict(kind='capped_run', host_run=dict(by='test'),
                                                   values=dict(recipe='serve', result=dict(log='x' * 100000))))
    got = dispatch(planned.scoped('pf'), 'pf', 'scheduler.evidence', {'inputs': {'id': record['obs_id']}})['record']
    assert got['record']['values']['result']['log'] == 'x' * 100000
    text = tmp_path / 'progress.log'
    text.write_text('line\n' * 60000)
    planned.put_artifact('pf', 'run-a-progress.log', text, 'text/plain', None)
    first = scheduler_brief.evidence_read(planned.scoped('pf'), 'pf', 'run-a-progress.log')
    assert first['chars'] == 300000 and len(first['text']) == scheduler_brief.READ_CHARS and first['next_offset']
    rest = scheduler_brief.evidence_read(planned.scoped('pf'), 'pf', 'run-a-progress.log', first['next_offset'])
    assert len(rest['text']) == 100000 and 'next_offset' not in rest
    with pytest.raises(Exception):
        scheduler_brief.evidence_read(planned.scoped('pf'), 'pf', 'no-such-record')


def test_the_scheduler_capsule_declares_every_capability_it_routes():
    import yaml
    folder = Path(scheduler_agent.CAPSULES) / 'scheduler'
    declared = yaml.safe_load((folder / 'cc.yaml').read_text(encoding='utf-8'))
    roles = json.loads((folder / 'roles.json').read_text(encoding='utf-8'))
    assert set(declared['capabilities']) == set(roles['capabilities']) == {'brief', 'propose', 'capsule', 'evidence', 'revise', 'cc_request', 'replan', 'end_run', 'reopen'}


def test_paged_capsule_retains_operation_audience_and_fixture_scope():
    entry = dict(version='1', folder='fixture', purpose='Recover output', capabilities=['apply','verify'],
                 release='a' * 64, registration='cc-registration:fixture',
                 capability_roles={'apply':'actor','verify':'checker'},
                 qualification_scope={'runtime_qualified': False, 'scientific_benefit':'not_evaluated'})
    rows = scheduler_brief._capsules({'fixture.test':entry}, [], {}, 0, detail=set())
    assert rows['fixture.test']['capability_roles'] == entry['capability_roles']
    assert rows['fixture.test']['qualification_scope'] == entry['qualification_scope']
    assert rows['fixture.test']['release'] == entry['release']
    assert rows['fixture.test']['registration'] == entry['registration']


def test_capsule_selection_scope_survives_compact_view(planned):
    known = scheduler.catalog()
    folder = scheduler_brief.ccs_root() / known[CC]['folder']
    path = folder / 'VERIFICATION-UNITS.json'
    unit = dict(id='cpu-fixture', capabilities=['build'], claim='Fixture build only',
                execution_requirements=['CPU toolchain'])
    declared = dict(scope='Local fixture', runtime_qualified=False, limits=['GPU unmeasured'], units=[unit])
    path.write_text(json.dumps(declared), encoding='utf-8')

    cached = {}
    summary = scheduler_brief._capsules(known, [], {}, 0, detail=set(), summaries=cached)[CC]
    detailed = scheduler.finalize_brief(planned, 'pf', 'integrate')['capsules'][CC]
    for capsule in (summary, detailed):
        assert capsule['declared_verification_scope'] == {path.name: declared}
    assert 'docs' not in summary and 'cc_yaml' not in summary
    assert 'Fixture build only' in scheduler_brief.capsule_read(CC, path.name)['text']

    path.write_text(json.dumps(dict(declared, scope='a' * 5000)), encoding='utf-8')
    assert scheduler_brief._capsules(known, [], {}, 0, detail=set(), summaries=cached)[CC] == summary
    scope = scheduler_brief._capsules(known, [], {}, 0, detail=set())[CC]['declared_verification_scope']
    assert len(scope['preview']) == scheduler_brief.VERIFICATION_SCOPE_LIMIT
    assert 'factory.scheduler.capsule' in scope['cut']


def test_capsule_verification_scope_ignores_paths_outside_package(tmp_path):
    folder = tmp_path / 'package'
    folder.mkdir()
    external = tmp_path / 'EXTERNAL-VERIFICATION.json'
    external.write_text(json.dumps(dict(scope='outside')), encoding='utf-8')
    declaration = {'materials': {'verification': {'path': '../EXTERNAL-VERIFICATION.json'}}}
    assert scheduler_brief._verification(folder, declaration) == {}
