"""The brief stays inside its serialized byte budget and never drops the preliminary contract or the input
identities (review item 12)."""
import json

from jiuwenswarm.factory import scheduler, scheduler_brief

from test_node_finalize import planned  # noqa: F401


def size(brief):
    return len(json.dumps(brief, ensure_ascii=False, default=str).encode('utf-8'))


def long_history(store, count=300):
    for index in range(count):
        store.append_observation('pf', dict(kind='operator_halt', host_run=dict(by='test'), values=dict(
            key=f'k{index}', node_id='integrate', reason='two failed checks: ' + 'é' * 900, evidence=[])))


def test_a_long_history_is_paged_inside_the_byte_budget(planned, monkeypatch):
    long_history(planned)
    full = size(scheduler.finalize_brief(planned, 'pf', 'integrate'))
    budget = full // 3
    monkeypatch.setattr(scheduler_brief, 'BRIEF_CHARS', budget)
    brief = scheduler.finalize_brief(planned, 'pf', 'integrate')
    assert size(brief) <= budget
    assert brief['preliminary']['stage'] == 'preliminary' and 'source' in brief['inputs']
    paged = brief['bounds']['paged']
    halts = next(p for p in paged if p['at'] == 'history.operator.halts')
    assert halts['kept'] < halts['of'] == 300 and halts['omitted_ids']
    kept = brief['history']['operator']['halts']
    assert kept and kept[-1]['key'] == 'k299'  # the newest stay


def test_a_tiny_budget_keeps_only_the_core(planned, monkeypatch):
    long_history(planned, 20)
    monkeypatch.setattr(scheduler_brief, 'BRIEF_CHARS', 6000)
    brief = scheduler.finalize_brief(planned, 'pf', 'integrate')
    assert set(scheduler_brief.CORE) <= set(brief) | {'state'}
    assert brief['preliminary']['node_id'] == 'integrate' and 'source' in brief['inputs']
    assert size(brief) <= 6000 or 'over_budget' in brief['bounds']
