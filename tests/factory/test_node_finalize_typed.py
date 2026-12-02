"""Never weaker, by JSON type: typed comparison, finite numbers, bounded quantities, set and sequence fields, and a
lossless preliminary-to-final edit record (review item 5) plus shape validation before comparison (item 10)."""
import copy
import json
import math

import pytest

from jiuwenswarm.factory import node_contract, scheduler
from jiuwenswarm.factory.node_finalize import (apply_edits, canonical, check_final, diff, draft_final, edits,
                                               invert_edits, preliminary_problems, same)

from test_node_finalize import CC, good_final, measured_nodes, planned, preliminary_nodes, prelim  # noqa: F401

from test_node_kit_fixtures import contract_capsules

pytestmark = pytest.mark.usefixtures('contract_capsules')

KNOWN = {CC, 'factory.node_check', 'eval.paired_accuracy', 'factory.lab_manager', 'test.pack_thing'}


def with_pinned(**inputs):
    p = prelim()
    p['ccs'][0]['checker']['tools'][0]['inputs'].update(inputs)
    return p


def test_typed_equality():
    assert not same(True, 1) and not same(1, 1.0) and not same(0, False) and not same([1, 2], [2, 1])
    assert same({'a': 1, 'b': [True]}, {'b': [True], 'a': 1})


@pytest.mark.parametrize('before,after', [
    (True, 1), (1, True), (0, False), (1, 1.0),
    ({'deep': {'flag': True}}, {'deep': {'flag': 1}}),
    ({'order': [1, 2]}, {'order': [2, 1]}),
    ('sha256:ab12', 'sha256:AB12'),
    ({'value': 5, 'unit': 'ms'}, {'value': 5, 'unit': 's'}),
])
def test_pinned_opaque_values_stay_exact_and_every_swap_is_recorded(before, after):
    p = with_pinned(opaque=before)
    final = good_final(p)
    final['ccs'][0]['checker']['tools'][0]['inputs']['opaque'] = after
    found = check_final(p, final, known_ccs=KNOWN)
    assert any('ccs.test.build_thing.checker.tools.change.verify.inputs.opaque' in f for f in found), found
    assert any(c['path'].startswith('ccs.test.build_thing.checker.tools.change.verify.inputs.opaque') for c in diff(p, final))
    ops = edits(p, final)
    assert any(op['path'][:7] == ['ccs', 0, 'checker', 'tools', 0, 'inputs', 'opaque'] for op in ops)
    assert canonical(apply_edits(p, ops)) == canonical(final)


@pytest.mark.parametrize('value', [math.nan, math.inf, -math.inf])
def test_non_finite_numbers_are_refused_at_ingress(value):
    final = good_final()
    final['ccs'][0]['checker']['tools'][0]['inputs']['tolerance'] = value
    found = check_final(prelim(), final, known_ccs=KNOWN)
    assert found and all(f.startswith('final ') for f in found) and any('finite' in f for f in found)
    nodes = measured_nodes()
    measure = next(n for n in nodes['nodes'] if n['node_id'] == 'measure_accuracy')
    bounded = draft_final(measure)
    bounded['outputs'][0]['criteria'].append('Checkpoints at 50 and 100 questions.')
    bounded['ccs'][0]['checker']['tools'][0]['inputs']['margin_pts'] = value  # a lower bound never takes NaN or infinity
    assert any('finite' in f for f in check_final(measure, bounded, known_ccs=KNOWN))


def _measure():
    nodes = measured_nodes()
    measure = next(n for n in nodes['nodes'] if n['node_id'] == 'measure_accuracy')
    final = draft_final(measure)
    final['outputs'][0]['criteria'].append('Checkpoints at 50 and 100 questions.')
    return measure, final


@pytest.mark.parametrize('key,value,ok', [
    ('margin_pts', 5, True), ('margin_pts', 4, True), ('margin_pts', 0, False), ('margin_pts', 0.001, True), ('margin_pts', 4.5, True),
    ('margin_pts', 5.0001, False), ('margin_pts', 6, False), ('margin_pts', [4, 5], False), ('margin_pts', True, False),
    ('margin_pts', {'value': 4, 'unit': 'pts'}, False),
    ('min_letter_mass', 0.5, True), ('min_letter_mass', 0.9, True), ('min_letter_mass', 0.4999, False),
])
def test_lower_and_higher_bounds_both_directions_and_endpoints(key, value, ok):
    measure, final = _measure()
    final['ccs'][0]['checker']['tools'][0]['inputs'][key] = value
    found = check_final(measure, final, known_ccs=KNOWN)
    assert (found == []) is ok, found


@pytest.mark.parametrize('value,ok', [([10, 100], True), ([20, 80], True), ([50, 50], True), ([9, 100], False),
                                      ([10, 101], False), (55, False), ([10.0, 100.0], True)])
def test_inside_bound_narrows_only(value, ok):
    final = good_final()
    final['ccs'][0]['checker']['tools'][0]['inputs']['expect_range'] = value
    found = check_final(prelim(), final, known_ccs=KNOWN)
    assert (found == []) is ok, found


def test_a_bound_with_a_unit_keeps_the_unit_and_form():
    nodes = preliminary_nodes()
    p = nodes['nodes'][0]
    p['ccs'][0]['checker']['tools'][0]['inputs']['budget'] = {'value': 100, 'unit': 'MiB'}
    p['bounds']['ccs.test.build_thing.checker.tools.change.verify.inputs.budget'] = {'direction': 'lower', 'unit': 'MiB'}
    assert preliminary_problems(p) == [] and node_contract.problems(nodes) == []
    for value, ok in (({'value': 90, 'unit': 'MiB'}, True), ({'value': 100, 'unit': 'MiB'}, True),
                      ({'value': 90, 'unit': 'GiB'}, False), (90, False), ({'value': 110, 'unit': 'MiB'}, False)):
        final = good_final(p)
        final['ccs'][0]['checker']['tools'][0]['inputs']['budget'] = value
        assert (check_final(p, final, known_ccs=KNOWN) == []) is ok, value
    wrong = copy.deepcopy(p)
    wrong['bounds']['ccs.test.build_thing.checker.tools.change.verify.inputs.budget'] = {'direction': 'lower', 'unit': 'GiB'}
    assert any("declares unit 'GiB'" in f for f in preliminary_problems(wrong))
    opaque = copy.deepcopy(p)
    opaque['ccs'][0]['checker']['tools'][0]['inputs']['pack'] = 'sha256:ab'
    opaque['bounds']['ccs.test.build_thing.checker.tools.change.verify.inputs.pack'] = 'lower'
    assert any('declared numeric quantity' in f for f in preliminary_problems(opaque))
    unpinned = copy.deepcopy(p)
    unpinned['bounds']['ccs.test.build_thing.checker.tools.change.verify.inputs.absent'] = 'lower'
    assert any('none is pinned' in f for f in preliminary_problems(unpinned))


def test_a_criteria_slot_needs_a_genuinely_new_criterion():
    for criteria in (['Off by default.', 'Off by default.'], ['Off by default.', '   '], ['Off by default.']):
        final = good_final()
        final['outputs'][0]['criteria'] = criteria
        assert any('new concrete criterion' in f for f in check_final(prelim(), final, known_ccs=KNOWN)), criteria


def _two_outputs():
    p = prelim()
    p['outputs'].append(dict(name='notes', kind='evidence', criteria=['Names the gate.']))
    p['work']['eligible_ccs'].append('test.pack_thing')
    p['ccs'].append(dict(cc='test.pack_thing', outputs=['notes'], checker={'tools': [dict(tool='test.pack_thing.verify',
                             seal=True, stage='native CC execution', outputs=['notes'])]}))
    p['inputs'].append({'name': 'goal', 'from': 'task:objective'})
    return p


@pytest.mark.parametrize('change,message', [
    (lambda f: (f['outputs'].pop(1), f['ccs'].pop(1)), 'output notes dropped'),
    (lambda f: f['ccs'].pop(1), 'revision removed bound CC test.pack_thing'),
    (lambda f: f['ccs'][1]['checker']['tools'].clear(), 'revision removed checker tool for this output'),
    (lambda f: f['ccs'][1]['checker']['tools'][0].pop('stage'), 'checker stage must remain at least native CC execution'),
    (lambda f: f['ccs'][1]['checker']['tools'][0].update(seal=False), 'retain the checker seal'),
    (lambda f: f['ccs'][1]['checker']['tools'][0].update(tool='test.build_thing.other'), 'checker-only capability of test.pack_thing'),
    (lambda f: f['inputs'].reverse(), 'inputs must stay'),
    (lambda f: f['outputs'][1].update(kind='diff'), 'sealing requires an evidence output'),
])
def test_removed_or_changed_parts_are_refused(change, message):
    p = _two_outputs()
    final = good_final(p)
    change(final)
    found = check_final(p, final, known_ccs=KNOWN)
    assert any(message in f for f in found), found


def test_a_partial_cc_assignment_is_refused_even_when_the_port_still_has_a_checker():
    p = _two_outputs()
    p['ccs'][0]['outputs'].append('notes')
    final = good_final(p)
    assert check_final(p, final, known_ccs=KNOWN) == []
    final['ccs'][0]['outputs'].remove('notes')
    assert any('revision removed checked outputs' in problem for problem in check_final(p, final, known_ccs=KNOWN))


def test_a_cataloged_actor_tool_cannot_be_used_as_a_checker(contract_capsules):
    p = prelim()
    final = good_final(p)
    assert check_final(p, final, known_ccs=KNOWN) == []
    path = contract_capsules / 'thing' / 'roles.json'
    roles = json.loads(path.read_text())
    roles['capabilities']['verify']['for'] = 'actor'
    path.write_text(json.dumps(roles))
    assert f'{CC}.verify must be a checker-only capability of {CC}' in check_final(p, final, known_ccs=KNOWN)


@pytest.mark.parametrize('key,message', [
    ('checkout', 'checkout and diff_path are set by the host'),
    ('unknown', "unknown pinned checker inputs ['unknown']"),
])
def test_a_slot_cannot_bypass_checker_input_policy(key, message):
    p = prelim()
    p['slots'].append(dict(id='extra', at=f'ccs.{CC}.checker.tools.change.verify.inputs.{key}',
                           kind='text', **{'from': 'the scheduler proposal'}))
    final = good_final(p)
    final['ccs'][0]['checker']['tools'][0]['inputs'][key] = 'fixture value'
    assert f'{CC}.verify: {message}' in check_final(p, final, known_ccs=KNOWN)


def test_reordering_ordered_inputs_is_visible_in_the_edits():
    p = _two_outputs()
    final = good_final(p)
    final['inputs'].reverse()
    ops = [op for op in edits(p, final) if op['path'][0] == 'inputs']
    assert ops and all(isinstance(op['path'][1], int) for op in ops)


@pytest.mark.parametrize('mutate,message', [
    (lambda f: f['outputs'].append({'kind': 'diff'}), "'name' is a required property"),
    (lambda f: f['outputs'].append(copy.deepcopy(f['outputs'][0])), 'appears once'),
    (lambda f: f['authority_ceiling'].update(workspace='everything'), 'workspace'),
    (lambda f: f['verifier'].update(review='yes'), 'review'),
    (lambda f: f.update(extra=1), 'Additional properties'),
    (lambda f: f.update(outputs='change'), 'outputs'),
    (lambda f: f['ccs'].append({}), "'cc' is a required property"),
])
def test_malformed_proposals_are_refused_before_comparison(mutate, message):
    final = good_final()
    mutate(final)
    found = check_final(prelim(), final, known_ccs=KNOWN)
    assert found and all(f.startswith('final ') for f in found) and any(message in f for f in found), found
    assert check_final(prelim(), ['not', 'a', 'contract']) == ['the final contract must be an object']


def test_edits_rebuild_both_contracts_exactly():
    p = _two_outputs()
    final = good_final(p)
    final['outputs'][0]['criteria'].insert(0, 'A new first criterion.')
    final['ccs'][0]['checker']['tools'][0]['inputs']['flags'] = {'strict': True}
    final['briefing'] = {'summary': 'Read the gate first.'}
    final['node_limits']['turns'] = 7
    ops = edits(p, final)
    ops = json.loads(json.dumps(ops))  # as recorded
    assert canonical(apply_edits(p, ops)) == canonical(final)
    assert canonical(apply_edits(final, invert_edits(ops))) == canonical(p)
    tampered = copy.deepcopy(p)
    tampered['node_limits']['turns'] = 19
    with pytest.raises(ValueError, match='recorded value differs'):
        apply_edits(tampered, ops)
    assert edits(p, copy.deepcopy(p)) == []


def test_an_admitted_final_records_lossless_edits(planned):
    final = good_final()
    assert scheduler.finalize(planned, 'pf', 'integrate', final, 'tolerance from the noise')['admitted']
    record = scheduler.recorded_finals(planned, 'pf')[-1]
    assert record['edits']['format'] == 'factory.json-edits/1'
    assert canonical(apply_edits(prelim(), record['edits']['ops'])) == canonical(record['final'])


def test_a_malformed_proposal_is_recorded_as_malformed(planned):
    bad = good_final()
    bad['outputs'].append({'kind': 'diff'})
    result = scheduler.finalize(planned, 'pf', 'integrate', bad, 'r')
    assert not result['admitted'] and result['outcome'] == 'malformed'
    assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), '  ')['outcome'] == 'malformed'
    weak = good_final()
    weak['ccs'][0]['checker']['tools'][0]['inputs']['expect_range'] = [1, 1000]
    assert scheduler.finalize(planned, 'pf', 'integrate', weak, 'r')['outcome'] == 'refused'


def test_one_node_review_covers_every_output():
    from jiuwenswarm.factory.node_contract import obligation_problems
    p = _two_outputs()
    p['outputs'].append(dict(name='run_config', kind='evidence', criteria=['Both configurations pin the image.']))
    p['verifier'] = {'review': False}
    assert any('run_config' in message for message in obligation_problems(p))
    final = good_final(p)
    final['verifier']['review'] = True
    assert obligation_problems(final) == []
    assert check_final(p, final, known_ccs=KNOWN) == []
