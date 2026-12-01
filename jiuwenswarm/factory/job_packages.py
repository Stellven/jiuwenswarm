"""Job-oriented CC entry points sharing existing scoped host implementations.

Package composition changes discovery and workflow, never host authority. Only
explicit aliases are supported; callers cannot choose an arbitrary backend.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from xml.etree import ElementTree


def telemetry_identity(package_id, capability):
    """Use the host's sealed bundle manifest, never hash the current source tree."""
    identity = dict(invoked_capsule=package_id, invoked_capability=capability,
                    invoked_capsule_version=None, invoked_release_sha256=None)
    try:
        bundle = Path(os.environ['CC_BUNDLE_DIR']).resolve()
        raw = (bundle.parent / 'manifest.json').read_bytes()
        manifest = json.loads(raw)
        digest = hashlib.sha256(raw).hexdigest()
        declaration = manifest['declaration']
        if (bundle.name == 'bundle' and bundle.parent.name == digest
                and manifest['format'] == 'cc-release/2' and declaration['id'] == package_id):
            identity.update(invoked_capsule_version=declaration['version'], invoked_release_sha256=digest)
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return identity


def aliases(prefix, names):
    return {name: prefix + '.' + name for name in names.split()}


EVIDENCE = aliases('evidence', 'query read publish')
CYCLE = aliases('factory_loop', 'status select execute collect stop')
INTEGRATION = {
    **{'evidence_' + name: route for name, route in EVIDENCE.items()},
    **aliases('inspector', 'inspect preflight verify_effective_config inspect_strata'),
    **{'build_' + name: 'builder.' + name for name in ('submit','status','cancel','result')},
    **{'lab_' + name: 'lab.' + name for name in ('submit','status','cancel','result','ab_submit','ab_status','ab_result')},
}
CAPSULE_CHECK_ROWS = {
    'inspector.verify_effective_config': ('effective_config', 'The configuration probe succeeded and retained engine lines.'),
    'prefill_workbench.verify_profile': ('prefill_chunk_request', 'The static profile requests the specified chunk.'),
    'throughput_workbench.verify_profile': ('single_throughput_setting', 'The candidate matches the bounded single-setting change.'),
}
ROUTES = {
    'engine.strata_throughput_workbench': {
        'inspect_evidence': 'lab_evidence.inspect',
        **aliases('throughput_workbench', 'inspect apply design verify_profile'),
        **EVIDENCE, **aliases('inference_methods', 'diagnose ablation followup test_scope propose'),
        'loop_status': 'factory_loop.status',
        **aliases('factory_loop', 'select execute collect stop'),
    },
    'factory.integration_skill': INTEGRATION,
    'engine.expert_streaming': dict(INTEGRATION, **aliases('expert_streaming','applicability engagement')),
    'factory.inference_lab': {
        'inspect_evidence': 'lab_evidence.inspect',
        **aliases('inference_methods', 'diagnose ablation followup cache_protocol propose profile_plan analyze_profile evaluate_prediction test_scope'),
        **EVIDENCE, **CYCLE,
        'apply_prefill': 'strata_prefill.apply', 'apply_drafting': 'strata_components.apply',
        'qualify_prefill': 'job_packages.qualify_profile',
        **{'lab_' + name: 'lab.' + name for name in ('submit','status','result','cancel')},
    },
    'engine.strata_prefill_workbench': {
        **aliases('prefill_workbench','inspect design apply verify_profile submit status result'),
        **EVIDENCE, **aliases('inference_methods','diagnose ablation followup test_scope'),
        **{('loop_status' if name == 'status' else name): route for name,route in CYCLE.items()},
        'qualify_profile': 'job_packages.qualify_profile',
    },
}
for package_routes in ROUTES.values():
    package_routes['verify'] = 'job_packages.verify'


def qualify_profile(store, task_id, policy_id, base_profile, chunk_tokens):
    """Retain transform output, independently verify it and assess explicit policy.

    The transform is not its own verifier. A single agent capability composes
    these distinct operations and retains each receipt; no experiment is run.
    """
    from . import cc_qualification as qualification
    from .store import NotFound, encoded
    from .strata_prefill import apply
    task = store.get_task(task_id)
    configuration = task.get('constraints', {}).get('cc_qualification', {})
    if not isinstance(configuration, dict) or not isinstance(configuration.get('policies', []), list):
        raise ValueError('Invalid task qualification policy')
    policies = configuration.get('policies', [])
    if any(not isinstance(p, dict) for p in policies):
        raise ValueError('Invalid task qualification policy')
    matches = [p for p in policies if p.get('id') == policy_id]
    if len(matches) != 1:
        raise ValueError('Select exactly one existing task qualification policy')
    policy = matches[0]
    package = qualification.inspect_package(store, policy['release'])['package']
    if package['package_id'] != 'engine.strata_prefill_workbench':
        raise ValueError('Prefill qualification requires a workbench release admitted by the task')
    transformed = apply(base_profile, chunk_tokens)
    values = {'baseline_profile': base_profile, 'candidate_profile': transformed['profile']}
    identity = hashlib.sha256(encoded(dict(release=policy['release'], policy_id=policy_id, values=values)).encode()).hexdigest()
    evidence_id = 'job-prefill-profile-' + identity
    try:
        existing = store.read(task_id, evidence_id)
        if existing.get('kind') != 'prefill_profile_pair' or existing.get('values') != values:
            raise ValueError('Profile evidence identity is occupied by different evidence')
    except NotFound:
        store.append_observation(task_id, dict(obs_id=evidence_id, kind='prefill_profile_pair', values=values,
            limitations='Profile transformation output only; independent verification follows.'))
    verification = qualification.verify_unit(store, task_id, policy['release'], 'profile-single-change', evidence_id)
    assessment = qualification.assess_admission(store, task_id, policy_id, [verification['observation_id']])
    return dict(result=dict(profile=transformed['profile'], change=transformed['change'],
        profile_evidence_id=evidence_id, verification=verification, admission=assessment,
        execution_authorized=False, promotion_authorized=False, scope='bounded_configuration_invariant'))


def dispatch(store, task_id, operation, inputs):
    from .api import fields
    if operation != 'qualify_profile':
        raise ValueError('Unknown job operation')
    fields(inputs, {'policy_id','base_profile','chunk_tokens'}, {'policy_id','base_profile','chunk_tokens'})
    return qualify_profile(store, task_id, **inputs)


def _run_job_unit(root, unit):
    name, target = unit['id'], unit['target']
    row = dict(name=name, stage='fixture', status='fail', detail='')
    if unit['runner'] != 'pytest' or unit['auto_execute_on_import'] is not False:
        raise ValueError(f'{name}: expected an explicitly invoked pytest unit')
    pins = unit.get('files_sha256')
    if not isinstance(pins, dict) or target not in pins or Path(target).suffix != '.py':
        raise ValueError(f'{name}: no pinned digest for declared pytest target {target}')
    # Run the verified bytes from a private tree. Pytest must not reopen an
    # installed fixture that could have changed since its digest was checked.
    with tempfile.TemporaryDirectory() as scratch:
        suite = Path(scratch)
        for relative, expected in pins.items():
            path = Path(relative)
            installed = (root / path).resolve()
            test_file = (path.parts[:1] == ('tests',) and path.suffix == '.py'
                         and installed.suffix == '.py' and installed.is_relative_to(root / 'tests'))
            config_file = path == Path('pytest.ini') and installed == root / 'pytest.ini'
            if path.is_absolute() or '..' in path.parts or not (test_file or config_file) or not installed.is_file():
                return dict(row, detail=f'Declared pytest file is unavailable or outside the factory suite: {relative}')
            content = installed.read_bytes()
            actual = hashlib.sha256(content).hexdigest()
            if actual != expected:
                return dict(row, detail=f'{relative}: fixture digest mismatch (expected {expected}, found {actual})')
            dest = suite / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)

        pytest = shutil.which('pytest')
        if pytest is None:
            return dict(row, status='skipped', missing_tool='pytest', detail=f'{target}: pytest executable unavailable')
        # Preserve the repository layout used by tests locating the package from __file__.
        (suite / 'jiuwenswarm').symlink_to(root / 'jiuwenswarm', target_is_directory=True)
        report = suite / 'results.xml'
        env = dict(PATH=os.environ['PATH'], HOME=scratch, TMPDIR=scratch,
                   PYTHONPATH=os.pathsep.join((scratch, str(root))),
                   PYTHONDONTWRITEBYTECODE='1', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        result = subprocess.run([pytest, '-q', '-p', 'no:cacheprovider', '-o', 'addopts=',
                                 '--confcutdir', scratch, f'--junitxml={report}', str(suite / target)], cwd=root, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors='replace')
        if result.returncode:
            return dict(row, detail=f'{target}: pytest exited {result.returncode}\n{result.stdout[-2000:]}')
        if not report.is_file():
            return dict(row, detail=f'{target}: pytest produced no test report')
        cases = ElementTree.parse(report).findall('.//testcase')
        if not cases:
            return dict(row, detail=f'{target}: pytest reported zero test cases')
        for case in cases:
            for outcome in ('failure', 'error', 'skipped'):
                problem = case.find(outcome)
                if problem is not None:
                    detail = f'{target}: {case.get("name")} {outcome}: {problem.get("message", "")}'
                    return dict(row, status='skipped' if outcome == 'skipped' else 'fail', detail=detail)
        detail = f'{target} (sha256 {pins[target]}): {len(cases)} development fixture tests passed'
        return dict(row, status='pass', detail=detail)


def _verify_job(package_id, verification_material):
    from jiuwenswarm.ccv2.ccv2 import load, release_manifest_bytes, tree_files
    root = Path(__file__).resolve().parents[2]
    source = root / 'jiuwenswarm/factory/ccs' / package_id.rsplit('.', 1)[1]
    bundle = Path(os.environ['CC_BUNDLE_DIR']).resolve(strict=True)
    # The declared suites load this directory through Host.prepare. A suite
    # exercising a different release cannot establish a row for this invocation.
    declaration = load(source / 'cc.yaml')
    manifest = release_manifest_bytes(declaration, tree_files(source))
    if manifest != (bundle.parent / 'manifest.json').read_bytes():
        raise ValueError('Factory fixture sources do not match the invoked capsule release')
    material = declaration['materials'][verification_material]['path']
    document = json.loads((bundle / material).read_text())
    units = document['units']
    if document['profile'] != 'development-verification-v1' or not isinstance(units, list) or not units:
        raise ValueError('Expected a nonempty development-verification-v1 suite')
    names = [unit['id'] for unit in units]
    if any(not isinstance(name, str) or not name.strip() for name in names) or len(set(names)) != len(names):
        raise ValueError('Job verification units need distinct, nonempty names')
    checks = [_run_job_unit(root, unit) for unit in units]
    return dict(done=all(row['status'] == 'pass' for row in checks), checks=checks)


def main(package_id, *, verification_material='job_verification'):
    """Called by a package's constant-ID wrapper under the admitted interpreter."""
    from . import telemetry
    started = time.perf_counter()
    packet, capability, route = {}, None, None
    identity = telemetry_identity(package_id, None)
    telemetry.set_turn_env()
    try:
        packet = json.load(sys.stdin)
        capability = packet['capability']
        identity = telemetry_identity(package_id, capability)
        route = ROUTES[package_id][capability]
        if route == 'job_packages.verify':
            try:
                if packet['inputs'] != {}:
                    raise ValueError('Job verification takes no inputs')
                outputs = _verify_job(package_id, verification_material)
                result = dict(outcome='ok', outputs=outputs)
            except (ValueError, TypeError, KeyError, OSError, ElementTree.ParseError) as exc:
                result = dict(outcome='error', error=dict(code='VERIFICATION_ERROR', message=str(exc)))
        else:
            packet['capability'] = route
            process = subprocess.run([os.environ.get('FACTORY_PYTHON', sys.executable), '-m',
                'jiuwenswarm.factory.api', route], input=json.dumps(packet), capture_output=True,
                text=True, timeout=49, env=dict(os.environ, FACTORY_JOB_TELEMETRY=json.dumps(identity)))
            result = json.loads(process.stdout)
            if not isinstance(result, dict):
                raise ValueError('Invalid API result envelope')
            if result.get('outcome') == 'ok' and route in {'evidence.read','evidence.publish'}:
                result['outputs'] = {'record': result['outputs']}
            if result.get('outcome') == 'ok' and route in CAPSULE_CHECK_ROWS:
                name, detail = CAPSULE_CHECK_ROWS[route]
                outputs = result['outputs']
                # The backend already compared the requested and effective values. A probe
                # without any engine lines cannot carry a capsule check, even if it exited.
                passed = route != 'inspector.verify_effective_config' or bool(outputs['engine_lines'])
                outputs.update(done=passed, checks=[dict(
                    name=name, stage='native CC execution', status='pass' if passed else 'fail',
                    detail=detail if passed else 'The configuration probe returned no engine lines.',
                )])
    except subprocess.TimeoutExpired:
        result = {'outcome':'error','error':{'code':'TIMEOUT','message':'Job capability API deadline exceeded'}}
    except (ValueError, KeyError, TypeError):
        result = {'outcome':'error','error':{'code':'INVALID_INPUT','message':'Unknown package capability or invalid API packet/result'}}
    except OSError:
        result = {'outcome':'error','error':{'code':'PROCESS_FAILED','message':'Job capability API process unavailable'}}
    outputs = result.get('outputs', {})
    telemetry.emit(None, 'cc.job_call', os.environ.get('FACTORY_TASK_ID', ''), **identity,
        backend_capability=route, call_id=packet.get('call') if isinstance(packet, dict) else None,
        **telemetry.attempt_context(route, outputs),
        duration_ms=(time.perf_counter() - started) * 1000, outcome=result.get('outcome'),
        error_code=result.get('error', {}).get('code'), replay=False)
    print(json.dumps(result, allow_nan=False))
