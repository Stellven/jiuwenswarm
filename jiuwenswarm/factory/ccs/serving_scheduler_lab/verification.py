"""Exercise the package's bounded CPU scheduling invariants."""
import reference as r


def invariants():
    requests = [dict(id=str(i), prompt_tokens=20+i, decode_tokens=7, arrival=i%3) for i in range(12)]
    spec = dict(requests=requests, token_budget=3, prefill_chunk=2, max_active=4, prefill_reserve=1, max_steps=1000)
    schedule = r.schedule(spec)
    yield ('finite-request-completion', schedule['complete'] and len(schedule['completed']) == 12,
           'Expected all twelve CPU reference requests to complete')
    trace = schedule['trace']
    yield 'bounded-token-budget', all(x['tokens'] <= 3 for x in trace), 'Checked the three-token limit at every step'
    yield 'bounded-admission', all(x['active'] <= 4 for x in trace), 'Checked the four-request limit at every step'
    yield ('completed-tokens', all(x['prefilled'] == x['prompt'] and x['decoded'] == 7 for x in schedule['completed']),
           'Checked prefill and decode token counts for each completed request')
    yield ('request-order', all(x['finished'] >= x['admitted'] >= x['arrival'] for x in schedule['completed']),
           'Checked arrival, admission and finish order for each completed request')
    analysis = r.analyze(dict(trace=trace, token_budget=3))
    yield ('exact-token-accounting',
           analysis['prefill_tokens'] == sum(x['prompt_tokens'] for x in requests) and analysis['decode_tokens'] == 84,
           'Compared trace totals with the requested prompt and decode tokens')

    rotation = r.schedule(dict(requests=[dict(id=str(i), prompt_tokens=1, decode_tokens=3) for i in range(4)],
                               token_budget=1, prefill_chunk=1, max_active=4, prefill_reserve=0, max_steps=100))
    yield ('decode-rotation', rotation['complete'] and
           {a['id'] for row in rotation['trace'] for a in row['allocations'] if a['phase'] == 'decode'} == set('0123'),
           'Expected all four competing decodes to receive the single token slot')
    fair = r.schedule(dict(requests=[dict(id='decode', prompt_tokens=1, decode_tokens=30),
                                     dict(id='new', prompt_tokens=8, decode_tokens=1, arrival=3)],
                           token_budget=2, prefill_chunk=1, max_active=2, prefill_reserve=1, max_steps=100))
    yield 'reservation-completion', fair['complete'], 'Expected both requests with reserved prefill to complete'
    finished = {x['id']: x['finished'] for x in fair['completed']}
    yield 'prefill-reservation-progress', finished['new'] < finished['decode'], 'Expected the late short request to finish first'
    limited = r.schedule(dict(spec, max_steps=1))
    yield ('bounded-step-truncation', not limited['complete'] and bool(limited['unfinished']),
           'Expected unfinished requests when the schedule is limited to one step')


def verify():
    checks = []
    for name, passed, detail in invariants():
        checks.append(dict(name=name, stage='native CC execution', status='pass' if passed else 'fail', detail=detail))
        if not passed:
            break
    done = checks[-1]['status'] == 'pass'
    result = dict(passed=done, checks=[row['name'] for row in checks], scope='CPU reference only', factory_qualification=False)
    return dict(done=done, checks=checks, result=result)
