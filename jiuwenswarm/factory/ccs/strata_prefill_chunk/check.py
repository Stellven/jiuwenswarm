"""Recompute the chunk counts or the single-setting profile change."""
import json
import sys
from jiuwenswarm.factory.strata_prefill import dispatch


RULES = {'apply': 'single_chunk_change', 'coverage': 'chunk_counts'}


def reconstruct(operation, source, product):
    if operation == 'apply' and '--dspark' in source['base_profile']['args']:
        args = source['base_profile']['args']
        if args[args.index('--dspark') + 1] != 'none':
            raise ValueError('drafting must be disabled for the chunk comparison')
    return dispatch(source, operation)


def check(inputs):
    row = dict(name='check_inputs', stage='native CC execution')
    try:
        operation = inputs['operation']
        if operation not in RULES:
            raise ValueError(f'unsupported product operation {operation!r}')
        row['name'] = RULES[operation]
        source, product = inputs['source'], inputs['product']
        if not isinstance(source, dict) or not isinstance(product, dict):
            raise ValueError('source and product must be objects')
        expected = reconstruct(operation, source, product)
        if json.dumps(expected, sort_keys=True, allow_nan=False) != json.dumps(product, sort_keys=True, allow_nan=False):
            raise ValueError(f'{operation} product differs from reconstructed evidence')
        row.update(status='pass', detail=f'{operation} product matches its sources')
    except (KeyError, OSError, ModuleNotFoundError) as exc:
        row.update(status='inconclusive', missing_tool=f'required input or tool: {exc}', detail=str(exc))
    except (ValueError, TypeError, IndexError, OverflowError, AttributeError) as exc:
        row.update(status='fail', detail=str(exc))
    return dict(done=row['status'] == 'pass', checks=[row])


if __name__ == '__main__':
    packet = json.load(sys.stdin)
    print(json.dumps(dict(outcome='ok', outputs=check(packet['inputs'])), allow_nan=False))
