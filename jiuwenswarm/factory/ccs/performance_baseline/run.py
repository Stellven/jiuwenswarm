"""Standalone CC native transport; standard library only, no factory API bridge."""
import json
import sys
from components import TOOLS

MAX_BYTES = 32 * 1024 * 1024


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError('nonfinite JSON constant')


try:
    raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('request exceeds 32MiB')
    packet = json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    capability = packet['capability']
    if capability not in TOOLS or type(packet['inputs']) is not dict:
        raise ValueError('unsupported capability or inputs')
    output = TOOLS[capability](**packet['inputs'])
    outputs = {'result': output}
    if capability == 'verify_vectors':
        checks = []
        for name, comparison, error in (
            ('output_vectors', 'output_passed', 'maximum_absolute_error'),
            ('producer_reference', 'producer_reference_matches', 'producer_reference_maximum_error'),
        ):
            if output['reference_recomputed']:
                status = 'pass' if output[comparison] else 'fail'
                detail = (f"Compared {name} with the recomputed FP64 reference using {output['criterion']}. "
                          f"Maximum absolute error was {output[error]}.")
            else:
                status, detail = 'skipped', output['reason']
            checks.append(dict(name=name, stage='native CC execution', status=status, detail=detail))
        outputs.update(done=output['status'] == 'verified', checks=checks)
    result = {'outcome': 'ok', 'outputs': outputs}
except (ValueError, TypeError, KeyError, OverflowError, RecursionError, OSError) as exc:
    result = {'outcome': 'error', 'error': {'code': 'INVALID_NUMERICAL_INPUT', 'message': str(exc)[:300]}}
print(json.dumps(result, allow_nan=False, separators=(',', ':'), sort_keys=True))
