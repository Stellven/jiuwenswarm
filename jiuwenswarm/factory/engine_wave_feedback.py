"""Verify the M2 GUI Lab winner and collect its optional decode diagnostics for RSI."""
from __future__ import annotations

import hashlib
import re
import json
import os
import sys
from pathlib import Path

from . import kernel_profile as kp
from . import gui_wave_lab as lab
from . import engine_experiment_lab as engine_lab
from .gui_kernel_profile import _tools, _verify
from .gui_wave_isolation import gpu_locks, lab_python
from .lab_build import sha256_file


def read_wave(directory, report_sha256, build, config):
    """The leaderboard is a prior. A new worker verifies parity in its own enrollment."""
    result = json.loads((directory / 'wave-result.json').read_bytes())
    raw = (directory / 'lab-report.json').read_bytes()
    report = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != report_sha256 or result['report_sha256'] != report_sha256
            or report['schema'] != 'factory.bluezone-lab-report/1' or result['status'] != 'completed'
            or result['wave_id'] != report['wave_id'] or report['target_profile'] != 'bluezone-sm89'
            or report['model']['sha256'] != config['model_sha256']
            or report['model']['kv'] != lab.KV):
        raise ValueError('Mismatched Factory Lab report, model or device profile')
    winner = result['winner']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,191}', winner['id']):
        raise ValueError('Unsafe Lab winner identity')
    row, = [r for r in report['results'] if r['id'] == winner['id']]
    card, = [r for r in row['gpu_results']['tier2'] if r['gpu'] == config['gpu_uuid']]
    tier = json.loads((directory / 'lab' / (row['id'] + '-tier2.json')).read_bytes())
    if (not row['parity'] or not all(r['parity'] is True for r in row['gpu_results']['tier2'])
            or row['decode_tok_s'] != winner['decode_tok_s'] or card not in tier['results']
            or winner['head_tree'] != build['head_tree'] or winner['head_tree'] != config['head_tree']
            or tier['id'] != row['id'] or tier['wave_id'] != report['wave_id']
            or tier['executable_sha256'] != build['executable_sha256']
            or tier['delivery']['bundle_sha256'] != config['bundle_sha256']
            or tier['runtime'] != build['runtime']
            or lab._rates(tier['samples'][card['gpu']]) != card['decode_tok_s']):
        raise ValueError('Lab winner does not match the enrolled Factory build')
    failed = [dict(id=r['id'], cell=r.get('cell'), reason=str(r.get('reason') or r.get('error') or
              r.get('failure') or 'build_failed')[:240]) for r in report['results']
              if r.get('status') == 'build_failed' or r.get('build_failed') or r.get('outcome') == 'build_failed']
    return dict(wave_id=report['wave_id'], report_sha256=report_sha256, winner=winner,
                gpu=card, runtime=tier['runtime'], build_failed=failed)


def profile_parent(prior, config, build, recipe):
    """Capture diagnostics separately under the same lease rules as scored measurements."""
    binary = Path(build['app']) / 'llama-server'
    cuda, model = Path(config['cuda']), Path(config['model'])
    workloads, reference = engine_lab._inputs(config, model)
    command, env, endpoint = engine_lab._launch(binary, model, cuda, config, recipe)
    gpu = config['gpu_uuid']
    tools, mounts = _tools('auto')
    workload = workloads[0]
    payload = lab._payload(workload)
    tokens = reference[workload['id']][0]['tokens'][:33]
    context = dict(candidate_id=prior['winner']['id'], target_profile='bluezone-sm89',
                   gpu_uuid=gpu, executable_sha256=build['executable_sha256'],
                   model_sha256=config['model_sha256'], workload_sha256=kp.workload_digest(payload),
                   launch_sha256=kp.digest([command, env]), parent_sha256=prior['report_sha256'])
    with gpu_locks([gpu], lock_dir=config['lock_dir']):
        engine_lab._is_idle(gpu)
        doc = lab_python('jiuwenswarm.factory.engine_wave_feedback',
                         [json.dumps([context, tools, command, env, endpoint, payload, tokens])],
                         devices=engine_lab._devices(gpu, config['gpu_index']),
                         readonly=(binary.parent, cuda, model, *mounts), timeout=420)
    return _verify(json.dumps(doc).encode(), dict(context=context, tokens=tokens, tier='auto'))


def receive(root, directory, pin):
    """Import a completed wave using enrolled local assets, never paths from a Lab response."""
    from . import engine_experiment as worker
    from .gui_kernel_profile import verified_evidence
    from .gui_wave_executor import campaign_report
    from .gui_wave_lab import _signature

    stage = root / 'preflight'
    config = worker.object_json((stage / 'cfg.json').read_bytes())
    cache = root / 'runtime' / 'cache'
    if Path(config['cache']).resolve(strict=True) != cache.resolve(strict=True):
        raise ValueError('Expected the campaign-local pinned build')
    build = worker.pinned_build(config, cache)
    worker.verify_inputs(config, worker.INPUTS)
    prior = read_wave(directory, pin, build, config)
    handoff = json.loads((directory / 'wave-handoff.json').read_bytes())
    campaign_report(directory, handoff['continuous_campaign_id'], pin)
    winner = prior['winner']
    name = winner['id']
    gpu = config['gpu_uuid']
    archived = json.loads((directory / 'lab' / (name + '-tier2.json')).read_bytes())['samples'][gpu]
    workloads, reference = engine_lab._inputs(config, Path(config['model']))
    measured = worker.object_json((stage / 'seed-result.json').read_bytes())
    sample_file = stage / 'measured' / 'samples.json'
    samples = json.loads(sample_file.read_bytes())
    recipe = json.loads((stage / 'recipe.json').read_bytes())
    if (sha256_file(sample_file) != measured['samples_sha256'] or measured['timing'] != 'client_stream'
            or measured['gpu_uuid'] != gpu or set(samples) != set(archived) or set(samples) != set(reference)
            or any(len(rows) != 2 or any(_signature(row) != _signature(archived[key][0])
                                        for row in rows) for key, rows in samples.items())
            or not lab._parity(archived, reference) or not lab._parity(samples, reference)):
        raise ValueError('Seed does not reproduce the certified workload outputs')
    profile_path = stage / 'profile.json'
    ref = winner.get('kernel_profile')
    if ref and ref.get('sha256') and ref.get('gpu_uuid') == gpu:
        evidence = verified_evidence(directory, name, ref)
        if not evidence or not evidence[2]['winner']:
            raise ValueError('Unverified Tier 3 receipt')
        raw, profile, _ = evidence
        # The GUI binds its profile to the handoff, leaderboard, inputs and samples.
        # Retain that identity rather than substituting the report digest.
        prior['gui_profile_parent'] = profile['context']['parent_sha256']
    else:
        if not profile_path.exists():
            capture = profile_parent(prior, config, build, recipe)
            with profile_path.open('x') as file:
                json.dump(capture, file, allow_nan=False)
        raw = profile_path.read_bytes()
        command, env, _ = engine_lab._launch(Path(build['app']) / 'llama-server', Path(config['model']),
                                             Path(config['cuda']), config, recipe)
        context = dict(candidate_id=name, target_profile='bluezone-sm89', gpu_uuid=gpu,
                       executable_sha256=build['executable_sha256'], model_sha256=config['model_sha256'],
                       workload_sha256=kp.workload_digest(lab._payload(workloads[0])),
                       launch_sha256=kp.digest([command, env]), parent_sha256=pin)
        tokens = reference[workloads[0]['id']][0]['tokens'][:33]
        profile = _verify(raw, dict(context=context, tokens=tokens, tier='auto'))
    return dict(prior=prior, profile=profile, profile_sha256=hashlib.sha256(raw).hexdigest())


if __name__ == '__main__' and sys.argv[1:2] == ['--receive']:
    print(json.dumps(receive(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]), allow_nan=False))
elif __name__ == '__main__':
    context, tools, command, env, endpoint, payload, tokens = json.loads(sys.argv[1])
    for key, path in tools.items():
        os.environ[f'FACTORY_LAB_{key.upper()}_BIN'] = path
    if (kp.digest([command, env]) != context['launch_sha256']
            or sha256_file(Path(command[command.index('-m') + 1])) != context['model_sha256']):
        raise ValueError('Diagnostic inputs changed')
    print(json.dumps(kp.collect(context, 'auto', command, env, endpoint, payload, tokens)))
