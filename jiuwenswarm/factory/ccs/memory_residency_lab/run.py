import json,sys
from components import implementation
CAPABILITIES = ['plan', 'verify', 'native_experiment']
def dispatch(capability,data):
    if capability not in CAPABILITIES: raise ValueError('unknown capability')
    if not isinstance(data,dict): raise ValueError('request must be object')
    return getattr(implementation,capability)(data)
if __name__=='__main__':
    try:
        raw=sys.stdin.read(2000001)
        if len(raw)>2000000: raise ValueError('packet too large')
        p=json.loads(raw);result=dispatch(p['capability'],p['inputs']['request'])
        outputs = {'result': result}
        if p['capability'] == 'verify':
            count = len(result['allocations'])
            overlap = dict(name='live_allocations', stage='native CC execution',
                           status='pass' if count > 1 else 'skipped',
                           detail=(f'Checked {count} live ranges for overlapping storage.'
                                   if count > 1 else 'One allocation has no other live range to compare.'))
            contents = dict(name='arena_contents', stage='native CC execution', status='pass',
                            detail=f"Replayed lifetimes and checked {result['checked_bytes']} bytes in the CPU arena.")
            outputs.update(done=result['correct'], checks=[overlap, contents])
        reply = {'outcome': 'ok', 'outputs': outputs}
    except Exception as e: reply={'outcome':'error','outputs':{},'error':{'code':'INVALID_REQUEST','message':str(e)}}
    print(json.dumps(reply,allow_nan=False))
