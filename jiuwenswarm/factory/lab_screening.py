"""Resolve a Stage 1 policy from a pinned Factory screening handoff."""

import hashlib
import json


BIT_EXACT = 'bit_exact'
QUALITY = 'quality_non_inferiority'
POLICIES = frozenset({BIT_EXACT, QUALITY})
HANDOFF_FIELDS = frozenset({'handoff_manifest', 'handoff_choices'})


def decode_screen_enabled(contract):
    policy = (contract.get('extensions') or {}).get('factory.lab-control')
    return isinstance(policy, dict) and 'decode_screen' in policy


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
    from .lab_quality import requires_quality
    if expected == BIT_EXACT and any(requires_quality(row.get('cdr_traits')) for row in matched):
        raise ValueError('Active D1/D5/D8 traits require the held-out quality gate_policy')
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


PERFORMANCE_STAGES = {'stage2a': (128, 3), 'stage2b': (256, 5)}
HELD_OUT_LENGTHS = (512, 2048, 8192)
PERFORMANCE_METRICS = {'decode_tokens_per_second': 'tokens/s', 'client_ttft_ms': 'ms', 'peak_memory': 'bytes'}


def performance_panel(contract, tests, stage):
    """Validate a sealed performance workload served by one launch per arm."""
    from .release import digest_of

    if stage not in PERFORMANCE_STAGES or len(tests) != 1:
        raise ValueError('Screening performance requires one pinned test per panel')
    generated, repeats = PERFORMANCE_STAGES[stage]
    test, = tests
    pin = test['workload']
    workload = contract.get('workload') or {}
    requests = workload.get('requests') or []
    expected_count = (3, 4) if stage == 'stage2a' else (3,)
    if (workload.get('tool') != 'llama-server' or test.get('profiled') is not False
            or test.get('repeats') != repeats or len(requests) not in expected_count
            or any(req.get('input') != pin['ref'] for req in requests)
            or len({req.get('id') for req in requests}) != len(requests)
            or not all(isinstance(req.get('id'), str) and req['id'] for req in requests)):
        raise ValueError(f'{stage} requires a panel of {expected_count} distinct requests with {repeats} repeats')
    metrics = contract.get('measurement', {}).get('metrics', {})
    if any((metrics.get(metric) or {}).get('unit') != unit for metric, unit in PERFORMANCE_METRICS.items()):
        raise ValueError(f'{stage} must request client TTFT, decode throughput and per-process peak VRAM')
    prompts = []
    lengths = []
    for req in requests:
        params = req.get('params') or {}
        tokens = (req.get('expect') or {}).get('rendered_prompt_tokens')
        prompt = params.get('prompt')
        generation = params.get('n_predict', params.get('max_tokens'))
        if (not isinstance(prompt, str) or not prompt.strip() or type(tokens) is not int or tokens <= 0
                or type(generation) is not int or generation != generated
                or params.get('max_tokens', generated) != generated or params.get('n_predict', generated) != generated
                or params.get('temperature') != 0 or type(params.get('temperature')) not in (int, float)
                or params.get('stream') is not True or params.get('cache_prompt') is not False
                or params.get('ignore_eos') is not True or params.get('stop') not in (None, [])):
            raise ValueError(f'{stage} requires pinned fresh greedy streaming requests of {generated} output tokens')
        prompts.append(prompt)
        lengths.append(tokens)
    if len(set(prompts)) != len(prompts) or (stage == 'stage2b' and tuple(sorted(lengths)) != HELD_OUT_LENGTHS):
        raise ValueError(f'{stage} requires distinct prompts at the specified token lengths')
    digest = digest_of(prompts)
    if (pin.get('sha256') != digest
            or (contract.get('inputs') or {}).get(pin['ref'], {}).get('sha256') != digest):
        raise ValueError(f'{stage} workload digest differs from the sealed inline prompt panel')
    return requests
