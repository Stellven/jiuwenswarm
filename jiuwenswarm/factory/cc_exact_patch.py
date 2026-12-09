"""Qualify an exact implementation patch against a task-enrolled CCv2 operation."""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

from jiuwenswarm.ccv2.ccv2 import Host, IGNORED, is_pinned_image, load, port
from jiuwenswarm.ccv2.roles import read_audience_roles

from . import cc_factory as factory
from .store import NotFound, PersistenceFailed, encoded

MAX_DIFF = 1024 * 1024


def proposal(store, task_id, request):
    from .rsi_cc_requests import patch_proposal

    value = patch_proposal(store, task_id, request)
    if not value or request['kind'] != 'fix':
        raise ValueError('An exact patch needs an admitted RSI fix proposal')
    source = {key: value[key] for key in ('cc', 'parent_release', 'patch_artifact_id', 'patch_sha256', 'check_profile')}
    return dict(source, kind='exact_patch', sha256=source['patch_sha256'])


def profile_for(store, task_id, source):
    config, _ = factory._task_config(store, task_id)
    profiles = config.get('patch_profiles')
    if not isinstance(profiles, dict) or source['check_profile'] not in profiles:
        raise ValueError('Task has no enrolled check profile for this patch')
    profile = profiles[source['check_profile']]
    native_image = isinstance(profile, dict) and profile.get('route') == 'ccv2-native-image'
    fields = 'cc parent_release operation route regression happy'
    factory._fields(profile, fields + ' runner_image' if native_image else fields)
    if native_image and not is_pinned_image(profile['runner_image']):
        raise ValueError('Native patch qualification requires an immutable runner image digest')
    if (profile['cc'], profile['parent_release']) != (source['cc'], source['parent_release']):
        raise ValueError('Patch profile is enrolled for a different capsule or parent release')
    factory._name(profile['operation'])
    if profile['route'] not in ('ccv2-fixture', 'ccv2-image', 'ccv2-native-image'):
        raise ValueError('Unsupported exact patch qualification route')
    regression, happy = profile['regression'], profile['happy']
    error_case = isinstance(regression, dict) and 'parent_error' in regression
    factory._fields(regression, 'inputs parent_error expected_outputs' if error_case else 'inputs parent_outputs expected_outputs')
    factory._fields(happy, 'inputs expected_outputs')
    if any(not isinstance(value, dict) for case in (regression, happy) for value in case.values()):
        raise ValueError('Patch profile checks need CCv2 input and output objects')
    if error_case:
        factory._fields(regression['parent_error'], 'code')
        factory._text(regression['parent_error']['code'], 160)
    elif encoded(regression['parent_outputs']) == encoded(regression['expected_outputs']):
        raise ValueError('Regression must distinguish the expected defect from the repaired behavior')
    return profile


def patch_bytes(store, task_id, source):
    try:
        artifact = store.read_artifact(task_id, source['patch_artifact_id'])
    except (NotFound, PersistenceFailed) as exc:
        raise ValueError('The pinned patch artifact is missing or corrupt') from exc
    if artifact['size'] > MAX_DIFF or artifact['sha256'] != source['patch_sha256']:
        raise ValueError('Patch artifact differs from its enrollment or exceeds 1 MiB')
    data = store.artifact_bytes(task_id, source['patch_artifact_id'])
    if not data or factory._sha(data) != source['patch_sha256']:
        raise ValueError('Exact patch bytes differ from the proposal')
    return data


def _apply(bundle, data, deadline):
    # Use a private Git directory. Explicit work-tree selection keeps Git from
    # discovering an enclosing checkout or treating path prefixes as outside it.
    with tempfile.TemporaryDirectory(prefix='cc-patch-git-') as root:
        git_dir = str(Path(root) / 'index.git')
        def git(*args, patch=None):
            process = subprocess.run(['git', *args], cwd=bundle, input=patch, capture_output=True,
                                     timeout=factory._remaining(deadline))
            if process.returncode:
                raise ValueError('Exact patch failed to apply cleanly: ' +
                                 process.stderr.decode('utf-8', errors='replace')[:250])
            return process.stdout

        git('init', '--quiet', '--bare', '--template=', git_dir)
        apply = ['--git-dir=' + git_dir, '--work-tree=' + str(bundle), '-c', 'core.autocrlf=false',
                 '-c', 'apply.ignoreWhitespace=no',
                 'apply', '--whitespace=nowarn', '-p1']
        rows = git(*apply, '--numstat', '-z', '-', patch=data).split(b'\0')
        if len(rows) < 2:
            raise ValueError('Empty exact patch')
        for row in rows[:-1]:
            counts = row.split(b'\t', 2)
            if len(counts) != 3 or not all(number.isdigit() for number in counts[:2]):
                raise ValueError('Expected a text unified diff')
            relative = counts[2].decode('utf-8')
            if (re.search(r'[\\:\x00-\x1f]', relative) or
                    any(part in {'.', '..', ''} | IGNORED for part in relative.split('/'))):
                raise ValueError('Patch must apply entirely inside the sealed bundle')
        git(*apply, '--check', '-', patch=data)
        git(*apply, '-', patch=data)
    for path in bundle.rglob('*'):
        if path.is_symlink() or (not path.is_file() and not path.is_dir()):
            raise ValueError('Exact patches must produce regular bundle files')


def _route(declaration, bundle, profile, allowed_effects):
    operation = profile['operation']
    capability = declaration['capabilities'].get(operation)
    if not capability or 'using' not in capability or 'serves' in capability:
        raise ValueError('Patch check requires an existing callable operation')
    effects = set(capability['changes'])
    if not effects <= set(allowed_effects) or not effects <= {'process.exec'}:
        raise ValueError('Patch operation exceeds the enrolled execution effects')
    binding = declaration['bindings'][capability['using']]
    if profile['route'] == 'ccv2-native-image':
        if binding['kind'] != 'native':
            raise ValueError('The native runner image route requires a native binding')
        if set(capability['needs']) - {'python'}:
            raise ValueError('The native runner image route cannot supply host resource prerequisites')
        if any(port(spec, declaration['defs'])['kind'] == 'handle'
               for ports in (capability['takes'], capability['gives']) for spec in ports.values()):
            raise ValueError('The native runner image route does not admit resource handles')
    elif profile['route'] == 'ccv2-image':
        if binding['kind'] != 'image':
            raise ValueError('Patch image route requires a digest-pinned image binding')
    else:
        # Python imports from its script directory. Exclude any extra modules,
        # loaders or startup files before running the bounded expression runtime.
        files = {'fixture_program.py', 'cc.yaml', 'SKILL.md', 'CHECKER.md', 'REFERENCES.json',
                 'TOOLS.json', 'FAULTS.json', 'TRAINING.json', 'roles.json'}
        if (binding != {'kind': 'native', 'command': ['{python}', '{bundle}/fixture_program.py']}
                or {path.name for path in bundle.iterdir() if path.is_file()} != files
                or any(path.is_dir() for path in bundle.iterdir())
                or (bundle / 'fixture_program.py').read_bytes() != factory.RUNTIME.read_bytes()):
            raise ValueError('Patch fixture route requires the sealed bounded CC Factory runtime')
    return sorted(effects)


def _cases(profile, parent, child):
    regression, happy = profile['regression'], profile['happy']
    return (('parent_regression', parent, regression['inputs'], regression.get('parent_outputs'), regression.get('parent_error')),
            ('child_regression', child, regression['inputs'], regression['expected_outputs'], None),
            ('child_happy', child, happy['inputs'], happy['expected_outputs'], None))


def _check_receipt(row, release, operation, inputs, outputs, grants, error=None, *, native_runner_image=None):
    if (not row or row['release'] != release or row['capability'] != operation or
            encoded(row['provenance'].get('inputs')) != encoded(inputs) or
            row['effects']['granted'] != grants or
            row['provenance'].get('native_runner_image') != native_runner_image):
        raise ValueError('Exact patch native operation did not match its enrolled call')
    if native_runner_image and (row['effects'].get('assurance') != 'container' or
                                'network_disabled' not in row['effects'].get('enforced', [])):
        raise ValueError('Native patch receipt lacks network-isolated container execution evidence')
    if error:
        if (row['state'] != 'failed' or row['reason'] != error['code'] or
                row['provenance'].get('operation_error') != error['code'] or len(row['diagnostics']) != 1):
            raise ValueError('Parent did not report the enrolled operation error')
    elif row['state'] != 'succeeded' or row['completeness'] != 'complete' or encoded(row['outputs']) != encoded(outputs):
        raise ValueError('Exact patch native operation did not return the enrolled outcome')


def build(store, task_id, job, candidate):
    source = job['source']
    previous = job['previous_release']
    if source['cc'] != candidate['cc'] or source['parent_release'] != previous:
        raise ValueError('Exact patch targets a different parent release')
    profile = profile_for(store, task_id, source)
    data = patch_bytes(store, task_id, source)
    effects = store.get_task(task_id)['allowed_effects']
    host = Host(store.home / 'ccstore', session_grants=effects)
    parent, original = host.release(previous)
    if parent['id'] != source['cc']:
        raise ValueError('Parent release belongs to a different capsule')
    grants = _route(parent, original, profile, effects)
    with tempfile.TemporaryDirectory(prefix='cc-exact-patch-') as root:
        bundle = Path(root) / 'bundle'
        shutil.copytree(original, bundle)
        _apply(bundle, data, job['deadline'])
        try:
            child = load(bundle / 'cc.yaml')
        except yaml.YAMLError as exc:
            raise ValueError('Patched cc.yaml is invalid') from exc
        if tuple(map(int, child['version'].split('.'))) <= tuple(map(int, parent['version'].split('.'))):
            raise ValueError('An exact fix must increase the capsule version')
        if dict(child, version=parent['version']) != parent:
            raise ValueError('An implementation fix must preserve the declared capsule interface and bindings')
        if read_audience_roles(child, bundle) != read_audience_roles(parent, original):
            raise ValueError('An implementation fix must preserve material and operation audience roles')
        _route(child, bundle, profile, effects)
        if 'runner_image' in profile:
            release = host.prepare(bundle, native_runner=(profile['operation'], profile['runner_image']))
        else:
            release = host.prepare(bundle)
    candidate['release'] = release
    calls = {}
    runner = {'native_runner_image': profile['runner_image']} if 'runner_image' in profile else {}
    for name, digest, inputs, outputs, error in _cases(profile, previous, release):
        receipt = host.call(digest, profile['operation'], inputs, grants=grants,
                            timeout=min(30, factory._remaining(job['deadline'])), **runner)
        _check_receipt(receipt, digest, profile['operation'], inputs, outputs, grants, error, **runner)
        calls[name] = receipt['key']
    proof = factory._save(store, task_id, factory.QUALIFICATION, dict(
        task_id=task_id, request_id=job['request_id'], job_id=job['job_id'], cc=source['cc'], target=source['cc'],
        release=release, previous_release=previous, source=source, operation=profile['operation'],
        route=profile['route'], profile_sha256=factory._digest(profile), calls=calls,
        policy_id=factory.PATCH_POLICY, verdict='passed', scope='exact_patch_operation', **runner))
    candidate.update(status='experimental', qualification_id=proof['obs_id'])
    return candidate


def verify(store, task_id, request_id, proof, refs, job, request):
    source = proposal(store, task_id, request)
    if (source != job['source'] or source != proof['source'] or proof['cc'] != source['cc'] or
            proof['target'] != source['cc'] or request['target']['cc'] != source['cc'] or
            proof['previous_release'] != request['target_release'] or proof['previous_release'] != source['parent_release']):
        raise ValueError('Patch qualification identity differs from the admitted request')
    patch_bytes(store, task_id, source)
    profile = profile_for(store, task_id, source)
    if (factory._digest(profile) != proof['profile_sha256'] or profile['operation'] != proof['operation']
            or profile['route'] != proof['route'] or proof.get('native_runner_image') != profile.get('runner_image')):
        raise ValueError('Patch qualification differs from the enrolled check')
    host = Host(store.home / 'ccstore')
    declaration, bundle = host.release(proof['release'])
    grants = _route(declaration, bundle, profile, store.get_task(task_id)['allowed_effects'])
    runner = {'native_runner_image': profile['runner_image']} if 'runner_image' in profile else {}
    if runner and host.native_runner_for(proof['release'], profile['operation']) != profile['runner_image']:
        raise ValueError('Exact patch child has lost its enrolled runner image')
    for name, digest, inputs, outputs, error in _cases(profile, proof['previous_release'], proof['release']):
        _check_receipt(host.status(proof['calls'][name]), digest, proof['operation'], inputs, outputs, grants, error, **runner)
    return dict(policy_id=factory.PATCH_POLICY, verification_ids=refs, verdict='eligible', reasons=[],
                identity=dict(package_id=declaration['id'], release=proof['release'], version=declaration['version']),
                capabilities=[profile['operation']], runtime_qualified=False, scientific_benefit='not_evaluated',
                execution_authorized=False, promotion_authorized=False, status='experimental',
                claim_scope='Pinned regression and happy-path checks on ' + profile['route'], **runner)
