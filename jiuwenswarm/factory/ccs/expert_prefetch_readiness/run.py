import json
from pathlib import Path
import sys
from urllib.parse import unquote, urlparse

from prefetch import summarize


def dispatch(packet):
    inputs = packet['inputs']
    uri = urlparse(inputs['evidence']['uri'])
    if uri.scheme != 'file' or uri.netloc:
        raise ValueError('Expected a materialized evidence artifact')
    path = Path(unquote(uri.path))
    if path.stat().st_size > 24 * 1024**2:
        raise ValueError('Native predictor evidence exceeds 24 MiB')
    report = summarize(json.loads(path.read_bytes()))
    if packet['capability'] == 'analyze':
        return {'report': report}
    if packet['capability'] == 'verify':
        saved = json.dumps(inputs['report'], sort_keys=True, allow_nan=False)
        matches = saved == json.dumps(report, sort_keys=True, allow_nan=False)
        check = dict(name='prefetch_readiness', stage='native CC execution', status='pass' if matches else 'fail',
                     detail=f'Submitted report {"matches" if matches else "differs from"} the recomputed expert prefetch readiness summary.')
        verification = {'done': matches}
        return {'verification': verification, 'done': matches, 'checks': [check]}
    raise ValueError('Unknown native predictor analysis capability')


if __name__ == '__main__':
    try:
        reply = {'outcome': 'ok', 'outputs': dispatch(json.load(sys.stdin))}
    except (OSError, TypeError, KeyError, ValueError) as exc:
        reply = {'outcome': 'error', 'error': {'code': 'INVALID_EVIDENCE', 'message': str(exc)}}
    print(json.dumps(reply, allow_nan=False))
