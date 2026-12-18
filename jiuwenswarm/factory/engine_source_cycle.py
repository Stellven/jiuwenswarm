"""Host-owned source selection, immutable sealing and isolated native prebuild."""
import argparse
import json
from pathlib import Path
import sys

from . import engine_experiment as worker
from . import engine_source_candidate as cc
from .release import digest_of


def prepare(action, route, proposal=None, job=None, evidence=None):
    settings = route['source']
    if action != 'discover' and isinstance(evidence, dict) and 'source_query' in evidence:
        raise ValueError('A targeted CUDA source query is read-only and cannot authorize an edit or build')
    path = Path(settings['parent_config']).resolve(strict=True)
    pin = route['config_sha256']
    config = worker.load_config(path, route)
    if (config['head_tree'] != route['head_tree'] or config['gpu_uuid'] != route['gpu_uuid']
            or config.get('case_id') != route['case_id'] or config.get('factory_id') != route['factory_id']):
        raise ValueError('Source enrollment does not match the approved parent')
    if action == 'optimize':
        from .engine_width import lower
        if not settings.get('autonomous') or settings.get('path') or route.get('adaptive'):
            raise ValueError('Separate optimization enrollment required')
        return lower(path, pin, settings['optimization'], evidence)
    if action == 'context':
        return cc.source_context(path, settings['path'], parent_config_sha256=pin)
    if action in ('profile', 'discover'):
        from .engine_runtime_profile import profile
        from .engine_source_discovery import discover, inspect_cuda_source, validate_cuda_source_query

        if action == 'discover' and (not settings.get('autonomous') or settings.get('path')):
            raise ValueError('Discovery requires a measured parent without a prescribed edit path')
        if 'source_query' in evidence:
            if proposal is not None or job is not None:
                raise ValueError('Targeted CUDA source discovery takes no edit proposal or Lab job')
            query = validate_cuda_source_query(evidence['source_query'])
            observed = profile(config, route, evidence, source_query=query)
            return inspect_cuda_source(config, pin, query, observed, evidence)
        observed = profile(config, route, evidence)
        if action == 'profile':
            return observed
        # The caller supplies receipt locators. Only the host reads and interprets
        # the measurements and log data used to rank source locations.
        observed_evidence = {key: evidence[key] for key in ('report', 'recipe', 'excluded_edits') if key in evidence}
        if 'tested' in route.get('adaptive', {}):
            observed_evidence['tested'] = route['adaptive']['tested']
        return discover(path, parent_config_sha256=pin, evidence={**observed_evidence, 'profile': observed})
    cc._validate_cc(proposal)
    if settings.get('optimization') or 'optimization' in proposal:
        from .engine_width import replay
        policy = proposal['optimization']
        if (not settings.get('autonomous') or settings.get('path') or route.get('adaptive')
                or settings['optimization']['ceiling'] != policy['argument']['limit']):
            raise ValueError('Optimization does not match the enrollment')
        replay(settings['optimization']['home'], policy)
    elif settings.get('autonomous'):
        if settings.get('path') or len(proposal['edits']) != 1:
            raise ValueError('Discovery must select exactly one measured source location')
        if not evidence or not evidence.get('managed'):
            raise ValueError('Autonomous source edits require the verified parent Lab receipt')
        discovered = prepare('discover', route, evidence=evidence)
        edit = proposal['edits'][0]
        if not any(row['path'] == edit['path'] and row['before_sha256'] == edit['before_sha256']
                   and row['content'].count(edit['before']) == 1 for row in discovered['candidates']):
            raise ValueError('Edit is outside the exact grounded discovery excerpts')
    elif [edit['path'] for edit in proposal['edits']] != [settings['path']]:
        raise ValueError('Source CC must edit only the enrolled file')
    adaptive = route.get('adaptive', {})
    if adaptive.get('ranked_cuda') or 'cuda_target' in proposal:
        if (not adaptive.get('ranked_cuda') or not adaptive.get('gpu_target')
                or proposal.get('cuda_target') != adaptive['gpu_target']):
            raise ValueError('CUDA source target differs from the selected dispatch')
    directory = Path(settings['directory'])
    if not directory.is_absolute() or directory.resolve() != directory:
        raise ValueError('Choose a canonical private candidate directory')
    if action in {'seal', 'stage'}:
        receipt = cc.seal_candidate(path, proposal, directory, parent_config_sha256=pin)
        if action == 'seal':
            return receipt
        return stage_matrix_candidate(route, config, directory, receipt)
    receipt = cc.verify_candidate(path, proposal, directory, parent_config_sha256=pin)
    binding = worker.validate_request(job)
    if not binding or not job['cross_run_decision'].get('source'):
        raise ValueError('Source build requires an admitted source decision')
    child = worker.load_config(directory / cc.CONFIG_FILE, job)
    jobs = Path(child['root']) / 'jobs'
    worker.private_directory(jobs.parent)
    worker.private_directory(jobs)
    worker.scheduler_admission(jobs, job, binding)
    cache = Path(child['cache'])
    worker.private_directory(cache)
    worker.verify_inputs(child, worker.INPUTS)
    build, sha = worker.build_once(child, directory, cache)
    if build['executable_sha256'] == route['executable_sha256']:
        raise ValueError('Source candidate did not produce a distinct executable')
    return dict(receipt, build_receipt_sha256=sha, build_key=build['build_key'],
                executable_sha256=build['executable_sha256'], parent_executable_sha256=route['executable_sha256'])


def stage_matrix_candidate(route, parent, directory, receipt):
    # Builder may produce a subject before a later Scheduler reservation. A
    # prebuild does not launch a measurement or add the candidate to a menu.
    worker_root = Path(parent['root'])
    if directory.parent != worker_root.parent:
        raise ValueError('Matrix source candidate requires a sibling private enrollment')
    child_path = directory / cc.CONFIG_FILE
    child = worker.load_config(child_path, {**route, 'config_sha256': receipt['config_sha256']})
    cache = Path(child['cache'])
    worker.private_directory(cache)
    with worker.lock(directory / '.stage.lock'):
        worker.verify_inputs(child, worker.INPUTS)
        build, sha = worker.build_once(child, directory, cache)
        if build['executable_sha256'] == route['executable_sha256']:
            raise ValueError('Source candidate did not produce a distinct executable')
        build_pin = cache / 'pinned-build.json'
        if not build_pin.exists():
            worker.atomic_json(build_pin, build)
        if worker.file_digest(build_pin) != sha:
            raise ValueError('Matrix source prebuild differs from its immutable build receipt')
        enrollment = dict(child, root=str(worker_root), prebuilt_sha256=sha,
                          source_candidate_sha256=digest_of(receipt))
        output = directory / 'matrix-worker-config.json'
        if output.exists():
            if worker.object_json(output.read_bytes()) != enrollment:
                raise ValueError('Matrix source candidate enrollment changed')
        else:
            worker.atomic_json(output, enrollment)
        return {**receipt, 'config_sha256': worker.file_digest(output), 'config': str(output),
                'build_receipt_sha256': sha,
                'subject': {**{key: build[key] for key in worker.BUILD_FIELDS},
                            'model_sha256': child['model_sha256']},
                'parent_executable_sha256': route['executable_sha256']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['optimize', 'context', 'profile', 'discover', 'seal', 'build', 'stage'])
    args = parser.parse_args()
    data = worker.object_json(sys.stdin.buffer.read(1048576))
    print(json.dumps(prepare(args.action, **data)))
