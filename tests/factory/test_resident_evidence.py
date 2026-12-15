"""Offline driver transcripts for the resident llama.cpp screen."""
import json

import pytest

from jiuwenswarm.factory.release import digest_of
from jiuwenswarm.factory.resident_evidence import RejectedComparison, replay, replay_isolated


def _encode(rows):
    return b''.join(json.dumps(row).encode() + b'\n' for row in rows)


def native_bytes(plan, pid=123):
    """Simulate the driver wire format, independently of the production replay."""
    rows = [dict(event='load', pid=pid, gpu_uuid=plan['gpu_uuid'], load_ms=80)]
    warmup = dict(standard=11.5, flash=8.5)
    elapsed = 80 + sum(warmup.values())
    for index, context in enumerate(plan['contexts']):
        for variant in ['standard', 'flash', 'flash', 'standard'] * plan['rounds']:
            n = context['n_predict']
            decode = [2.0 if variant == 'standard' else 1.0] * (n - 1)
            rows.append(dict(event='visit', pid=pid, iteration=len(rows), context=context['id'], variant=variant,
                             prompt_tokens=1, tokens=list(range(index, index + n)), decode_ms=decode,
                             attention_ops=24 * (n - 1) if variant == 'standard' else 0,
                             flash_ops=24 * (n - 1) if variant == 'flash' else 0,
                             reset='new_context', graph='rebuilt'))
            elapsed += sum(decode) + 5
    rows.append(dict(event='done', pid=pid, visits=len(rows) - 1, model_loads=1, warmup_ms=warmup, total_ms=elapsed))
    return _encode(rows)


@pytest.fixture
def plan():
    return dict(gpu_uuid='GPU-01234567-89ab-cdef-0123-456789abcdef', rounds=2, max_variation=0.05,
                contexts=[dict(id='short', prompt='A', n_predict=16, n_ctx=512),
                          dict(id='long', prompt='B', n_predict=32, n_ctx=2048)])


def test_replays_every_context_round_and_return_to_baseline(plan):
    observed = replay(native_bytes(plan), plan)
    assert observed['mode'] == 'resident'
    assert observed['model_loads'] == 1 and observed['load_ms'] == 80
    assert observed['warmup_ms'] == 20 and observed['total_ms'] == 732
    assert observed['order'] == ['standard', 'flash', 'flash', 'standard'] * 4
    assert observed['contexts']['short']['tokens_sha256'] == digest_of(list(range(16)))
    assert observed['contexts']['short']['standard']['samples'] == 60
    assert observed['contexts']['long']['flash']['samples'] == 124
    assert observed['contexts']['long']['flash']['visits'] == 4
    assert observed['contexts']['long']['speedup'] == 2
    assert 'acceptance' not in observed


@pytest.mark.parametrize('position, change', [
    (0, dict(gpu_uuid='GPU-other')), (0, dict(pid=True)), (0, dict(load_ms=float('nan'))),
    (1, dict(iteration=True)), (1, dict(flash_ops=1)), (1, dict(attention_ops=0)),
    (1, dict(prompt_tokens=512)), (1, dict(tokens=[True] * 16)), (1, dict(graph='cached')),
    (2, dict(pid=124)), (2, dict(flash_ops=0)), (2, dict(attention_ops=1)), (2, dict(reset='skipped')),
    (2, dict(tokens=list(range(1, 17)))), (2, dict(decode_ms=[1] * 14)),
    (2, dict(decode_ms=[True] * 15)), (2, dict(decode_ms=[float('inf')] * 15)),
    (2, dict(decode_ms=[0] * 15)), (3, dict(variant='standard')), (3, dict(prompt_tokens=2)),
    (3, dict(decode_ms=[1.5] * 15)), (4, dict(decode_ms=[3] * 15)), (4, dict(contaminated=True)),
    (8, dict(tokens=[1] * 16)), (9, dict(context='short')), (-1, dict(total_ms=85)),
    (-1, dict(model_loads=True)), (-1, dict(visits=15)), (-1, dict(pid=456)),
    (-1, dict(warmup_ms=dict(standard=1.0))), (-1, dict(warmup_ms=dict(standard=1.0, flash=False))),
    (-1, dict(warmup_ms=dict(standard=1.0, flash=0))), (-1, dict(warmup_ms=dict(standard=100.0, flash=1.0))),
])
def test_rejects_inconsistent_or_unstable_evidence(plan, position, change):
    events = [json.loads(line) for line in native_bytes(plan).splitlines()]
    events[position].update(change)
    with pytest.raises(ValueError):
        replay(_encode(events), plan)


def test_rejects_partial_duplicate_or_ambiguous_events(plan):
    raw = native_bytes(plan)
    for invalid in (b'', raw[:-10], raw.split(b'\n', 1)[1], raw + raw, raw + b'\n',
                    raw.replace(b'"model_loads": 1', b'"model_loads": 2, "model_loads": 1'),
                    raw[:-1] + b' ' * (2 << 20)):
        with pytest.raises(ValueError):
            replay(invalid, plan)


def isolated_bytes(plan, pid=1):
    """A fresh process in its own PID namespace for every visit."""
    load, *visits, done = map(json.loads, native_bytes(plan, pid).splitlines())
    runs = []
    for row in visits:
        variant = row['variant']
        warmup = done['warmup_ms'][variant]
        elapsed = load['load_ms'] + warmup + sum(row['decode_ms']) + 5
        finish = dict(done, visits=1, warmup_ms={variant: warmup}, total_ms=elapsed)
        runs.append(_encode([load, dict(row, iteration=1), finish]))
    return runs


def test_isolated_control_replays_the_same_order_and_counts_each_launch(plan):
    resident = replay(native_bytes(plan), plan)
    isolated = replay_isolated(isolated_bytes(plan), plan)
    assert isolated['mode'] == 'isolated'
    assert isolated['model_loads'] == 16 and isolated['pids'] == [1] * 16
    assert isolated['load_ms'] == 16 * resident['load_ms']
    assert isolated['warmup_ms'] == 8 * resident['warmup_ms']
    assert isolated['total_ms'] == resident['total_ms'] + 15 * resident['load_ms'] + 7 * resident['warmup_ms']
    assert isolated['order'] == resident['order']
    assert isolated['contexts'] == resident['contexts']


def test_isolated_control_requires_one_complete_process_log_per_visit(plan):
    runs = isolated_bytes(plan)
    samples = list(map(json.loads, runs[3].splitlines()))
    for change in (dict(iteration=4), dict(tokens=[0] * 16), dict(attention_ops=15),
                   dict(decode_ms=[0.9] * 15), dict(pid=2)):
        broken = _encode([samples[0], dict(samples[1], **change), samples[2]])
        with pytest.raises(ValueError):
            replay_isolated(runs[:3] + [broken] + runs[4:], plan)
    for warmup in ({'flash': 1.0}, {'standard': 1.0, 'flash': 1.0}, {'standard': 20.0}):
        broken = _encode([samples[0], samples[1], dict(samples[2], warmup_ms=warmup)])
        with pytest.raises(ValueError):
            replay_isolated(runs[:3] + [broken] + runs[4:], plan)
    for incomplete in (runs[1:], runs[::-1], runs + [runs[-1]], [native_bytes(plan)] * len(runs)):
        with pytest.raises(ValueError):
            replay_isolated(incomplete, plan)


def test_complete_rejection_explains_each_arm_and_preserves_only_diagnostic_timings(plan):
    events = list(map(json.loads, native_bytes(plan).splitlines()))
    events[2]['tokens'][7] += 1
    events[4]['tokens'][7] += 1  # The return to baseline also differs.
    events[9]['decode_ms'] = [1.5] * 31
    with pytest.raises(RejectedComparison) as error:
        replay(_encode(events), plan)
    facts = error.value.diagnostics
    assert facts['rejections'] == dict(short=['flash_output_mismatch', 'standard_output_mismatch'],
                                       long=['standard_unstable_timing'])
    assert facts['total_ms'] == 732 and facts['load_ms'] == 80 and facts['model_loads'] == 1
    short = facts['contexts']['short']
    assert short['baseline_tokens_sha256'] == digest_of(list(range(16)))
    assert 'tokens_sha256' not in short and 'speedup' not in short
    assert short['flash']['mean_ms_per_token'] == 1
    long = facts['contexts']['long']
    assert long['tokens_sha256'] == digest_of(list(range(1, 33)))
    assert long['standard']['variation'] > plan['max_variation'] and 'speedup' not in long


def test_rejected_isolated_control_still_reports_all_loads(plan):
    runs = isolated_bytes(plan)
    rows = list(map(json.loads, runs[1].splitlines()))
    rows[1]['decode_ms'] = [0.5] * 15
    runs[1] = _encode(rows)
    with pytest.raises(RejectedComparison) as error:
        replay_isolated(runs, plan)
    facts = error.value.diagnostics
    assert facts['rejections'] == {'short': ['flash_unstable_timing']}
    assert facts['model_loads'] == 16 and facts['contexts']['long']['flash']['visits'] == 4


def test_late_malformed_event_invalidates_earlier_diagnostics(plan):
    events = list(map(json.loads, native_bytes(plan).splitlines()))
    events[2]['tokens'][0] += 1
    events[-2]['reset'] = 'skipped'
    with pytest.raises(ValueError) as error:
        replay(_encode(events), plan)
    assert not isinstance(error.value, RejectedComparison)
