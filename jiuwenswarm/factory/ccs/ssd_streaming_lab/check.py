"""Check requested slices in order against the original bytes, or reconstruct the range plan and schedule."""
import json
import sys
from components import dispatch, ranges_validate, coalesce


RULES = {'evaluate': 'modeled_schedule',
 'plan': 'range_coverage',
 'read_fixture': 'fixture_slices'}


def reconstruct(operation, source, product):
    data = source['inputs']
    if operation != 'read_fixture':
        return {'result': dispatch(operation, data)}
    payload = data['data'].encode('utf-8')
    ranges = ranges_validate(data['ranges'])
    if any(offset + length > len(payload) for offset, length in ranges):
        raise ValueError('requested slice extends beyond fixture')
    merged = coalesce(ranges, data.get('max_gap', 0))
    row = product['result']
    peak, peak_bytes = row['peak_inflight'], row['peak_inflight_bytes']
    if type(peak) is not int or not 1 <= peak <= min(2, len(merged)):
        raise ValueError('peak in-flight reads outside worker bounds')
    if type(peak_bytes) is not int or not max(n for _, n in merged) <= peak_bytes <= sum(sorted((n for _, n in merged), reverse=True)[:peak]):
        raise ValueError('peak in-flight bytes outside submitted range bounds')
    return {'result': dict(scope='real CPU positional reads of owned temporary fixture; no SSD benchmark',
                           hex_data=[payload[o:o+n].hex() for o, n in ranges], coalesced_ranges=merged,
                           peak_inflight=peak, peak_inflight_bytes=peak_bytes)}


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
