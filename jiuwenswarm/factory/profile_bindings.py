"""Match sealed CC declarations to observed decode operators."""

from collections import defaultdict
import re

from jiuwenswarm.ccv2.ccv2 import validate_profile_bindings


def operator_shares(profile):
    """Aggregate kernel time without treating duplicate rows as independent evidence."""
    shares = defaultdict(float)
    seen = set()
    for row in profile['top_kernels']:
        identity = row['op_type'], row['name']
        if identity in seen:
            raise ValueError('Duplicate kernel in profile')
        seen.add(identity)
        shares[row['op_type']] += row['pct_of_decode']
    return shares


def quantization(profile):
    value = profile.get('provenance', {}).get('quant')
    if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', value):
        canonical = value.lower()
        if canonical not in {'any', 'unknown'}:
            return canonical


def matching_share(bindings, profile, shares):
    validate_profile_bindings(bindings)
    provenance = profile.get('provenance', {})
    if (provenance.get('target_profile') not in bindings['hardware_targets']
            or profile['bottleneck_class'] not in bindings['bottleneck_classes']
            or bindings['quant_scope'] != ['any'] and quantization(profile) not in bindings['quant_scope']):
        return 0.0
    return min(100.0, sum(shares.get(op, 0.0) for op in bindings['op_types']))


def catalog_bindings(root=None):
    from .capsules import CCS, declarations, remember_source
    from .cc_declaration import parse_declaration

    bindings, seen = {}, {}
    for path in declarations(CCS if root is None else root):
        declaration = parse_declaration(path.read_bytes())
        if not isinstance(declaration, dict) or not declaration.get('id'):
            continue
        cc = declaration['id']
        if remember_source(seen, cc, path.parent) and 'profile_bindings' in declaration:
            bindings[cc] = declaration['profile_bindings']
    return bindings


def release_bindings(slots, *, store=None, root=None, legacy=None):
    """Use exact sealed declarations for pinned slots and catalogue metadata for legacy slots."""
    from jiuwenswarm.ccv2.ccv2 import Host

    bindings = (catalog_bindings(root) if legacy is None
                else {cc: scope for cc, scope in legacy.items() if isinstance(cc, str)})
    if store is not None:
        runtime = Host(getattr(store, '_store', store).home / 'ccstore')
        for slot in slots:
            if slot.cc_id and slot.cc_release:
                declaration, _ = runtime.release(slot.cc_release)
                if declaration['id'] != slot.cc_id:
                    raise ValueError('Slot CC release does not match its capsule ID')
                bindings[(slot.cc_id, slot.cc_release)] = declaration.get('profile_bindings')
    return bindings
