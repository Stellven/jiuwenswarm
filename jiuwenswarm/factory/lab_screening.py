"""Resolve a Stage 1 policy from a pinned Factory screening handoff."""

import hashlib
import json


BIT_EXACT = 'bit_exact'
QUALITY = 'quality_non_inferiority'
POLICIES = frozenset({BIT_EXACT, QUALITY})
HANDOFF_FIELDS = frozenset({'handoff_manifest', 'handoff_choices'})


def gate_policy(settings, *, launch=None):
    """Read a specific delivery by exact choices, or honor the direct contract setting."""
    if not isinstance(settings, dict):
        raise ValueError('Stage 1 settings must be an object')
    declared = settings.get('gate_policy', BIT_EXACT)
    if not isinstance(declared, str) or declared not in POLICIES:
        raise ValueError('Unknown Stage 1 gate_policy')
    if not HANDOFF_FIELDS.intersection(settings):
        return declared
    manifest = settings.get('handoff_manifest')
    choices = settings.get('handoff_choices')
    if (not isinstance(manifest, dict) or manifest.get('schema') != 'factory.lab-handoff-manifest/1'
            or not isinstance(choices, dict) or not choices):
        raise ValueError('Stage 1 requires a screening handoff manifest and exact delivery choices')
    unsigned = {key: value for key, value in manifest.items() if key != 'manifest_sha256'}
    digest = hashlib.sha256(json.dumps(unsigned, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if manifest.get('manifest_sha256') != digest:
        raise ValueError('Stage 1 handoff manifest digest mismatch')
    plan = manifest.get('screening_plan')
    if not isinstance(plan, dict):
        raise ValueError('Stage 1 handoff manifest has no screening plan')
    rows = [plan.get(tier) for tier in ('tier1_main_effects', 'tier2_combinations')]
    if any(not isinstance(tier, list) or any(not isinstance(row, dict) for row in tier) for tier in rows):
        raise ValueError('Invalid Stage 1 handoff screening plan')
    matched = [row for tier in rows for row in tier if row.get('choices') == choices]
    if not matched:
        raise ValueError('Stage 1 delivery choices are unavailable in the handoff')
    # A selected single-slot winner can occur in both screening tiers.
    # Identical repeated delivery entries carry the same policy and launch.
    keys = {json.dumps({key: row.get(key) for key in ('gate_policy', 'env_flags', 'launch_flags')},
                       sort_keys=True, separators=(',', ':')) for row in matched}
    if len(keys) != 1:
        raise ValueError('Stage 1 delivery choices are ambiguous in the handoff')
    expected = matched[0].get('gate_policy')
    if not isinstance(expected, str) or expected not in POLICIES:
        raise ValueError('The Stage 1 delivery has no recognized gate_policy')
    if 'gate_policy' in settings and declared != expected:
        raise ValueError('Stage 1 gate_policy differs from the sealed handoff delivery')
    if launch is not None:
        _check_launch(matched[0], launch)
    return expected


def _check_launch(delivery, launch):
    env = launch.get('env', {})
    argv = launch.get('argv', [])
    env_flags = delivery.get('env_flags')
    launch_flags = delivery.get('launch_flags')
    if not isinstance(env_flags, dict) or not isinstance(launch_flags, dict):
        raise ValueError('Stage 1 handoff delivery is missing its launch settings')
    if any(env.get(key) != value for key, value in env_flags.items()):
        raise ValueError('Stage 1 candidate environment differs from its handoff delivery')
    for flag, expected in launch_flags.items():
        occurrences = []
        for index, arg in enumerate(argv):
            option, equals, value = arg.partition('=')
            if option == flag:
                observed = value if equals else argv[index + 1] if index + 1 < len(argv) else None
                occurrences.append(None if expected is None and not equals else observed)
        if occurrences != [expected]:
            raise ValueError(f'Stage 1 candidate launch setting differs from its handoff: {flag}')
