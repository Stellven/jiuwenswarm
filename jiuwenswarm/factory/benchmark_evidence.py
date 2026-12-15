"""Common receipt checks for Cockpit benchmark observations."""

import re
from pathlib import PurePath


def observed(*receipts):
    for receipt in receipts:
        evidence = receipt.get('benchmark_provenance')
        if isinstance(evidence, dict):
            if evidence.get('kind', 'historical_measured') not in ('historical_measured', 'live_measured'):
                return False
            if evidence.get('measurement_status', 'measured') != 'measured':
                return False
        if receipt.get('measurement_status', 'measured') != 'measured':
            return False
    return True


def client_stream(*receipts):
    for receipt in receipts:
        if not observed(receipt) or receipt.get('stream', True) is not True:
            return False
        if (receipt.get('unit') not in (None, 'ms')
                or receipt.get('boundary') not in (None, 'client_request_to_first_token')
                or receipt.get('timing_source') not in (None, 'client_stream_first_token')):
            return False
    return True


def target_name(value):
    if isinstance(value, dict):
        value = value.get('profile') or value.get('name') or value.get('id')
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if value in ('unknown', 'unavailable'):
        return None
    return {
        'sm89': 'bluezone-sm89', 'sm_89': 'bluezone-sm89',
        'gb10': 'spark-gb10', 'hw/dgx-spark': 'spark-gb10',
    }.get(value, value) or None


def model_name(value):
    if isinstance(value, dict):
        value = value.get('name') or value.get('model_id') or value.get('id')
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.lower() in ('unknown', 'unavailable'):
        return None
    if value.lower().endswith('.gguf'):
        value = re.sub(r'[-_.](?:iq[1-4]|q[2-8]|mxfp4|f16|bf16|f32)[^.]*$', '', PurePath(value).stem, flags=re.I)
    return {
        'granite-4.0-h-tiny': 'Granite-4.0-H-Tiny',
        'mimo': 'MiMo', 'mimo-mxfp4': 'MiMo', 'mimo-iq2-xs': 'MiMo', 'mimo-iq2_xs': 'MiMo',
    }.get(value.lower(), value)


def receipt_target(row):
    return target_name(row.get('target_profile') or row.get('target'))


def receipt_model(row):
    return model_name(row.get('model') or row.get('model_name') or row.get('model_id'))


def sample_records(value):
    """Yield metadata-bearing samples from a flat series or workload map."""
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))
    elif isinstance(value, dict):
        for samples in value.values():
            if isinstance(samples, list):
                yield from sample_records(samples)
