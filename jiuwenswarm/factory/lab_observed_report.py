"""Build and check evidence-backed completion and version smoke reports.

Inputs are captured runner evidence, never commands. See LAB-MANAGER.md.
"""
import base64
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path, PurePosixPath

STORY = 'studio-pinned-build-spark-acceptance'
VERSION = 'mimo-engine-memory-delivery-smoke'
RUNTIME = 'runtime-observation.json'
RAW = 'execution-response.json'
MAX_OBSERVATION = 4 << 20
MODE_EXTENSION = 'factory.observed-evidence-v1'


def _object(value):
    return value if isinstance(value, dict) else {}


def _integer(value):
    return type(value) is int and value >= 0


def _same(left, right):
    # JSON true and 1 must never compare equal in evidence bindings.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _load(data, name):
    if not isinstance(data, bytes) or len(data) > MAX_OBSERVATION:
        raise ValueError(f'files/{name}: expected at most {MAX_OBSERVATION} bytes')
    from .evidence_digest import strict_json
    try:
        obj = strict_json(data)
        json.dumps(obj, ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError(f'files/{name}: invalid JSON') from None
    if not isinstance(obj, dict):
        raise ValueError(f'files/{name}: expected a JSON object')
    return obj


def _runtime(package, rid, run, raw, arm, spec):
    rel = package.get('release') or {}
    doc = rel.get('document') or {}
    engine = doc.get('engine') or {}
    contract = package['contract']
    pins = dict(request_id=rid, package_id=package['package_id'], contract_sha256=contract['sha256'],
                release_digest=rel.get('digest'), arm=arm, request=spec.get('id'),
                profile=contract['document']['target']['profile'])
    if engine.get('manifest') or not doc.get('source'):
        pins['manifest_digest'] = _object(engine.get('manifest')).get('digest')
    for kind, field in [('config', 'config_digest'), ('executable', 'executable_sha256')]:
        if pin := _object(engine.get(kind)).get('sha256' if kind == 'executable' else 'digest'):
            pins[field] = pin
    attempt = package['lab_task'].get('extensions', {}).get('spark.agent-v1', {}).get('attempt_id')
    if attempt:
        pins['attempt_id'] = attempt
    problems = [f'runtime/{key}: missing or differs from package' for key, pin in pins.items()
                if pin is None or not _same(run.get(key), pin)]
    if not isinstance(run.get('invocation_id'), str) or not run['invocation_id'] or raw.get('invocation_id') != run['invocation_id']:
        problems.append('response/invocation_id: missing or differs from runtime')
    launch = _object(doc.get('launch')).get('arms', {}).get(arm)
    if not launch or not _same(run.get('launch'), launch):
        problems.append('runtime/launch: effective argv, environment, limits or mounts differ from sealed launch')
    workload = contract['document'].get('workload', {})
    tool = workload.get('tool')
    if tool != 'llama-server' or run.get('tool') != tool:
        problems.append('runtime/tool: cannot establish that the contracted llama-server ran')
    sealed = _object(launch)
    model_path = _object(run.get('model')).get('target')
    requested_argv = [model_path if arg == '{model}' else arg for arg in workload.get('argv', [])]
    if requested_argv != sealed.get('argv'):
        problems.append('contract/workload/argv: differs from the sealed launch')
    required_env = {**workload.get('env', {}), **package['lab_task']['arms'].get(arm, {}).get('env', {})}
    if any(sealed.get('env', {}).get(k) != v for k, v in required_env.items()):
        problems.append('contract/workload/env: effective launch differs from the requested arm environment')
    limits = contract['document'].get('limits', {})
    for key in ('memory_bytes', 'swap_bytes', 'cpus'):
        if key in limits and not _same(limits[key], _object(_object(launch).get('limits')).get(key)):
            problems.append(f'runtime/launch/limits/{key}: differs from the pinned measurement contract')
    if not isinstance(run.get('runner'), str) or not run['runner']:
        problems.append('runtime/runner: missing runner identity')
    try:
        start, end = [datetime.fromisoformat(run[key]) for key in ('started_at', 'ended_at')]
        if start.tzinfo is None or end.tzinfo is None or end < start:
            raise ValueError
        budget = package['lab_task'].get('constraints', {}).get('wall_clock_s')
        if budget is not None and (end - start).total_seconds() > budget:
            problems.append('runtime/ended_at: elapsed execution exceeds the requested wall-clock budget')
    except (TypeError, KeyError, ValueError):
        problems.append('runtime/started_at,ended_at: missing, unordered or timezone unavailable')
    if run.get('state') != 'completed':
        problems.append(f"runtime/state: {str(run.get('state', 'unavailable'))[:80]}")
    return problems, launch or {}


def observed_checks(package):
    """The sealed task determines which evidence obligations the Manager must verify."""
    return {test.get('check') for test in package.get('lab_task', {}).get('tests', [])} & {
        'tokens_present', 'version_memory_bound'}


def seal_evidence_mode(package):
    """Bind the requested evidence mode before the Manager hashes a new smoke package."""
    task = package['lab_task']
    if not package.get('release') or not observed_checks(package) or 'spark.agent-v1' in task.get('extensions', {}):
        return
    mode = task.setdefault('extensions', {}).setdefault(MODE_EXTENSION, 'real')
    if mode not in ('real', 'synthetic'):
        raise ValueError(f'lab_task/extensions/{MODE_EXTENSION}: expected real or synthetic')


def required_token_count(package, spec):
    """A generation cap is distinct from a contractual exact output count."""
    expected = spec.get('expect', {})
    if 'generated_tokens' in expected:
        return expected['generated_tokens']
    # The original Stories plan explicitly requires all 12 tokens, but its v1
    # request expressed the number only in n_predict. Preserve that obligation.
    if package.get('contract', {}).get('id') == STORY:
        return spec.get('params', {}).get('n_predict')
    return None


def _story(package, launch, spec, run, raw):
    doc = package['contract']['document']
    release = package.get('release', {}).get('document', {})
    errors, samples = [], {}
    model = _object(run.get('model'))
    pins = (release.get('pack') or {}).get('members', [])
    contract_model = doc.get('subject', {}).get('model', {}).get('files', [])
    keys = ('name', 'size', 'sha256')
    if len(pins) != 1 or any(not _same(model.get(k), pins[0].get(k)) or pins[0].get(k) is None for k in keys):
        errors.append('runtime/model: measured model name, size or SHA-256 differs from the sealed pack')
    if contract_model and (len(contract_model) != 1 or any(
            contract_model[0].get(k) is not None and not _same(model.get(k), contract_model[0][k]) for k in keys)):
        errors.append('runtime/model: differs from contract subject')
    argv, target = launch.get('argv', []), model.get('target')
    targets = {m.get('target') for m in launch.get('mounts', []) if m.get('role') == 'pack' and m.get('readonly') is True}
    if not isinstance(target, str) or not any(
            isinstance(t, str) and (t == target or str(PurePosixPath(t) / str(model.get('name'))) == target) for t in targets
    ) or not any(arg in ('-m', '--model') and path == target for arg, path in zip(argv, argv[1:])):
        errors.append('runtime/model/target: loaded path is not bound to sealed model argument and read-only mount')
    real = (package['lab_task'].get('extensions', {}).get(MODE_EXTENSION) == 'real'
            or run.get('evidence_mode') == 'real')
    if run.get('state') == 'completed':
        for field in ('engine_started', 'model_loaded', 'inference_ran'):
            if (field in run or real) and run.get(field) is not True:
                errors.append(f'runtime/{field}: recorded lifecycle does not support a completed inference')
    if run.get('ready') is not True:
        errors.append('runtime/ready: model readiness not observed')
    request = _object(raw.get('request'))
    params = spec.get('params', {})
    if any(not _same(request.get(k), v) or k not in request for k, v in params.items()):
        errors.append('response/request: differs from the contracted generation settings')
    if set(request) - set(params) - {'prompt', 'return_tokens', 'n_probs', 'post_sampling_probs'}:
        errors.append('response/request: contains additional unverified generation parameters')
    prompt = request.get('prompt')
    input_pin = doc.get('inputs', {}).get(spec.get('input'), {})
    if not isinstance(prompt, str) or ('prompt' not in params and not input_pin.get('sha256')):
        errors.append('response/request/prompt: missing actual or pinned prompt')
    elif input_pin and (hashlib.sha256(prompt.encode()).hexdigest() != input_pin.get('sha256')
                        or len(prompt.encode()) != input_pin.get('size')):
        errors.append('response/request/prompt: bytes differ from the pinned input')
    if not all(k in params for k in ('seed', 'temperature', 'n_predict')):
        errors.append('contract/workload/requests/params: generation settings incomplete')
    answer = _object(raw.get('response'))
    if raw.get('error'):
        errors.append('response/error: runner reported an error')
    status_required = real or 'http_status' in raw
    usable_response = not raw.get('error')
    if status_required and not _same(raw.get('http_status'), 200):
        usable_response = False
        errors.append('response/http_status: missing or unsuccessful native completion HTTP status')
    if real or 'response_body_base64' in raw:
        try:
            body = base64.b64decode(raw.get('response_body_base64'), validate=True)
            if not _same(_load(body, 'native completion body'), answer):
                raise ValueError('different parsed content')
        except (ValueError, TypeError, RecursionError):
            usable_response = False
            errors.append('response/response_body_base64: captured HTTP bytes do not establish the parsed result')
    if answer.get('error') or answer.get('truncated') is True:
        errors.append('response/error,truncated: failed completion or truncated workload')
    if request.get('return_tokens') is not True:
        errors.append('response/request/return_tokens: native ID reporting was not requested')
    expected = params.get('n_predict')
    settings = _object(answer.get('generation_settings'))
    for k in ('seed', 'temperature', 'n_predict'):
        if k not in settings or isinstance(settings[k], bool) or settings[k] != params.get(k):
            errors.append(f'response/generation_settings/{k}: effective setting missing or different')
    count = answer.get('tokens_predicted')
    if usable_response and _integer(count):
        samples['generated_tokens'] = count
    from ..lab_agent.token_evidence import token_evidence_errors
    errors.extend(token_evidence_errors(answer, expected, exact_count=required_token_count(package, spec)))
    return samples, errors, 'tokens_present'


def _version(package, launch, spec, run, raw):
    samples, errors = {}, []
    argv = launch.get('argv', [])
    if spec.get('params') and not _same(raw.get('request'), spec['params']):
        errors.append('response/request: version probe settings missing or different')
    if '--version' not in argv or not _same(raw.get('argv'), argv):
        errors.append('response/argv: version command differs from sealed command')
    output = [raw.get(k) for k in ('stdout', 'stderr')]
    version = re.compile(r'^version: .+ \(build [0-9]+, commit [^()\s]+\)$', re.MULTILINE)
    if not _same(raw.get('exit_code'), 0) or not any(isinstance(text, str) and version.search(text) for text in output):
        errors.append('response/exit_code,stdout,stderr: no successful recognized version output')
    if raw.get('checkpoint_mounted') is not False or raw.get('checkpoint_loaded') is not False or any(
            m.get('role') == 'pack' for m in launch.get('mounts', [])):
        errors.append('response/checkpoint: version probe requires an unmounted, unloaded checkpoint')
    cg = _object(raw.get('cgroup'))
    if cg.get('before_teardown') is not True or cg.get('invocation_id') != run.get('invocation_id'):
        errors.append('response/cgroup: no same-invocation pre-teardown observation')
    else:
        for key, metric in [('memory.peak', 'cgroup_memory_peak_bytes'), ('memory.max', 'cgroup_memory_max_bytes')]:
            if _integer(cg.get(key)):
                samples[metric] = cg[key]
            else:
                errors.append(f'response/cgroup/{key}: unavailable in bytes')
        cap = _object(launch.get('limits')).get('memory_bytes')
        if not _integer(cap) or not cap or not _same(cg.get('memory.max'), cap):
            errors.append(f'response/cgroup/memory.max: must match the sealed {cap!r}-byte cap')
        if _integer(cg.get('memory.peak')) and _integer(cg.get('memory.max')) and cg['memory.peak'] >= cg['memory.max']:
            errors.append('response/cgroup/memory.peak: must be strictly below memory.max')
    return samples, errors, 'version_memory_bound'


def build_observed_report(package, request_id, lab, admission, files):
    """Translate captured bytes for a scoped smoke; return the ordinary factory.lab-report/1 payload."""
    contract, task = package['contract'], package['lab_task']
    required = observed_checks(package)
    if not required:
        raise ValueError('no supported check in the sealed Lab task')
    run, raw = (_load(files[name], name) for name in (RUNTIME, RAW))
    specs = contract['document'].get('workload', {}).get('requests', [])
    spec = specs[0] if len(specs) == 1 else {}
    arms = list(task['arms'])
    arm = arms[0] if len(arms) == 1 else ''
    errors, launch = _runtime(package, request_id, run, raw, arm, spec)
    if len(arms) != 1 or len(specs) != 1:
        errors.append('lab_task: this evidence describes one arm and one request')
    mode = task.get('extensions', {}).get(MODE_EXTENSION)
    if mode is not None and run.get('evidence_mode') != mode:
        errors.append(f'runtime/evidence_mode: required {mode} evidence for this request')
    bound_invocation = not errors
    version_probe = 'version_memory_bound' in required and (
        'tokens_present' not in required or '--version' in launch.get('argv', []))
    projector = _version if version_probe else _story
    samples, issues, check_id = projector(package, launch, spec, run, raw)
    # Only a bound, completed invocation may supply measurements for this request.
    for key, expected in spec.get('expect', {}).items():
        if key not in samples or not _same(samples[key], expected):
            issues.append(f'contract/workload/requests/expect/{key}: unverified or differing observation')
    protocol = contract['document']['measurement'].get('protocol', {})
    if (protocol.get('discard_first_request') or protocol.get('order', 'sequential') != 'sequential'
            or protocol.get('quiet') or protocol.get('confidence') or protocol.get('cold_load') == 'separate'):
        issues.append('contract/measurement/protocol: this capture cannot establish the additional measurement protocol')
    if protocol.get('repeats', 1) != 1:
        issues.append('contract/measurement/protocol/repeats: this record covers only one invocation')
    if not bound_invocation:
        samples = {}
    errors.extend(issues)
    results, checks, skipped = [], [], []
    units = contract['document']['measurement']['metrics']
    response = _object(raw.get('response'))
    if check_id == 'tokens_present':
        observed_count = samples.get('generated_tokens')
        limit = spec.get('params', {}).get('n_predict')
        exact = required_token_count(package, spec)
        violated = _integer(observed_count) and _integer(limit) and (
            not 0 < observed_count <= limit or _integer(exact) and observed_count != exact)
    else:
        cgroup = _object(raw.get('cgroup'))
        bound_cgroup = (cgroup.get('before_teardown') is True and
                        cgroup.get('invocation_id') == run.get('invocation_id'))
        peak, cap = cgroup.get('memory.peak'), cgroup.get('memory.max')
        violated = (type(raw.get('exit_code')) is int and raw['exit_code'] != 0 or
                    raw.get('checkpoint_mounted') is True or raw.get('checkpoint_loaded') is True or
                    bound_cgroup and _integer(cap) and (cap != _object(launch.get('limits')).get('memory_bytes')
                                                       or _integer(peak) and peak >= cap))
    check_verdict = 'pass' if not errors else 'fail' if violated and bound_invocation else 'not_run'
    for test in task['tests']:
        reason = []
        if test['arms'] != [arm] or test.get('requests', [spec.get('id')]) != [spec.get('id')] or (
                test.get('repeats', 1) != 1 or test.get('compare')):
            reason.append('no evidence for this arm, workload, comparison or repeat schedule')
        else:
            for metric in test.get('measure', []):
                unit = units.get(metric, {}).get('unit')
                if metric in samples and unit == ('tokens' if metric == 'generated_tokens' else 'bytes'):
                    results.append(dict(test_id=test['id'], arm=arm, request=spec['id'], metric=metric,
                                        unit=unit, samples=[samples[metric]], statistic='single'))
                else:
                    reason.append(f'{metric}: unavailable measurement or incompatible unit')
            if 'check' in test:
                if test['check'] == check_id:
                    checks.append(dict(test_id=test['id'], arm=arm, check=check_id,
                                       verdict=check_verdict,
                                       detail='; '.join(errors) if errors else 'Supported by the attached runner evidence.'))
                else:
                    reason.append(f"{test['check']}: no supported evidence interpreter")
        if reason:
            skipped.append(dict(test_id=test['id'], reason='; '.join(reason)))
    if not any(test.get('check') == check_id for test in task['tests']):
        errors.append(f'lab_task/tests: no declared {check_id} check for this smoke')
    deviations = list(errors) + [s['reason'] for s in skipped]
    execution_failed = run.get('state') in ('failed', 'timeout', 'startup_failed', 'model_unavailable')
    outcome = 'failed' if check_verdict == 'fail' or execution_failed else 'partial' if deviations else 'completed'
    summary = f"{run.get('runner', 'Unidentified runner')}: {outcome}. {len(results)} measured rows, {len(checks)} checks."
    setup = {k: run[k] for k in ('profile', 'runner', 'started_at', 'ended_at') if isinstance(run.get(k), str)}
    setup['deviations'] = deviations
    release = package.get('release', {})
    engine = release.get('document', {}).get('engine', {})
    setup_text = (f"Task {package.get('origin', {}).get('task_id', 'unavailable')}, request {request_id}, "
                  f"arm {run.get('arm', 'unavailable')}, invocation {run.get('invocation_id', 'unavailable')}. "
                  f"Release {release.get('digest', 'unavailable')}. "
                  f"Sealed manifest {_object(engine.get('manifest')).get('digest', 'unavailable')}. "
                  f"Runner-reported manifest {run.get('manifest_digest', 'unavailable')}. "
                  f"Effective argv, mounts, resources and timestamps are recorded in {RUNTIME}.")
    if mode:
        setup_text += f" The sealed request requires {mode} execution evidence."
    if check_id == 'tokens_present':
        model = _object(run.get('model'))
        setup_text += f" Runner-reported model {model.get('name', 'unavailable')}, SHA-256 {model.get('sha256', 'unavailable')}."
        result_text = (f"Reported generated-token count {response.get('tokens_predicted', 'unavailable')}. "
                       f"Stop reason {response.get('stop_type', 'unavailable')}. "
                       f"Response content and native token evidence can be inspected in {RAW}. "
                       f"Returned native IDs: {len(response['tokens']) if isinstance(response.get('tokens'), list) else 'unavailable'}.")
    else:
        result_text = (f"Reported version command exit {raw.get('exit_code', 'unavailable')}. "
                       f"Version output and pre-teardown cgroup readings, when supplied, are in {RAW}.")
    sections = dict(setup=setup_text, results=summary + ' ' + result_text,
                    deviations='; '.join(deviations) if deviations else 'No observed deviations.')
    refs = [dict(name=name, sha256=hashlib.sha256(files[name]).hexdigest(), size=len(files[name]),
                 media_type='application/json') for name in (RUNTIME, RAW)]
    result = dict(schema='factory.lab-report/1', request_id=request_id, package_id=package['package_id'],
                  lab_task_id=task['lab_task_id'], contract={k: contract[k] for k in ('id', 'sha256')}, lab=lab,
                  outcome=outcome, summary=summary, setup=setup, results=results, checks=checks, not_run=skipped,
                  sections=sections, files=refs, limits=['Execution observations are statements of the reporting runner.'])
    if admission is not None:
        from .release import report_admission
        result['admission'] = report_admission(admission)
    return result


def validate_observed_report(report, package, read_file):
    """Re-check observed values and verdicts on both ends, using locally verified bytes."""
    from .lab_screening import decode_screen_enabled
    document = _object(package.get('contract', {}).get('document'))
    loop = _object(_object(document.get('extensions')).get('factory.lab-loop'))
    if 'diagnostic_source' in loop and (report.get('outcome') == 'completed'
                                        or any(f['name'] == 'diagnostics.json' for f in report['files'])):
        try:
            evidence = _load(read_file('diagnostics.json', MAX_OBSERVATION), 'diagnostics.json')
            requested = [test['id'] for test in loop['diagnostic_tests']]
            results = evidence.get('diagnostics')
            if (evidence.get('schema') != 'factory.lab-diagnostics/1'
                    or not _same(evidence.get('source'), loop['diagnostic_source'])
                    or evidence.get('requested') != requested or not isinstance(results, dict)
                    or set(results) != set(requested)
                    or any(_object(results[test]).get('id') != test for test in requested)):
                return ['files/diagnostics.json: source or probes differ from the sealed request']
        except (KeyError, ValueError, OSError, TypeError, RecursionError):
            return ['files/diagnostics.json: missing or invalid linked diagnostic evidence']
    if report.get('outcome') == 'completed' and decode_screen_enabled(package.get('contract', {}).get('document', {})):
        from .lab_control.decode_evidence import ARTIFACT, validate_attachment
        try:
            validate_attachment(report, package, read_file)
        except (ValueError, KeyError, TypeError, OSError, RecursionError, AttributeError, IndexError, OverflowError) as exc:
            return [f'files/{ARTIFACT}: {exc}']
    if 'factory.kernel-profile' in package['lab_task'].get('extensions', {}):
        from .kernel_delivery import validate_attachment
        try:
            validate_attachment(package, report, read_file)
        except (ValueError, KeyError, TypeError, OSError, RecursionError) as exc:
            return [f'files/kernel-profile.json: {exc}']
        return []
    required = observed_checks(package)
    if not required:
        return []
    present = {ref['name'] for ref in report['files']}
    observed = bool(present & {RAW, RUNTIME})
    if 'tokens_present' in required and 'spark.agent-v1' in package['lab_task'].get('extensions', {}):
        from ..lab_agent.factory_bridge import native_token_problems
        diagnostics = native_token_problems(report, package, read_file)
        if diagnostics:
            return diagnostics
        if not observed:
            required = required - {'tokens_present'}
    if not observed:
        # A failed or partial report can say which checks could not be run.
        # A bare count or a successful transport is never per-token evidence.
        tests = {t['id']: t['check'] for t in package['lab_task']['tests'] if t.get('check') in required}
        skipped = {r['test_id'] for r in report['not_run']}
        problems = []
        for tid, check in tests.items():
            rows = [r for r in report['checks'] if r['test_id'] == tid]
            if (report['outcome'] == 'completed' or any(r['verdict'] != 'not_run' for r in rows)
                    or not rows and tid not in skipped):
                problems.append(f'checks/{tid}/{check}: missing interpretable execution evidence; report not_run')
        for row in report['results']:
            if row['test_id'] in tests and row['metric'] in (
                    'generated_tokens', 'cgroup_memory_peak_bytes', 'cgroup_memory_max_bytes'):
                problems.append(f"results/{row['test_id']}/{row['metric']}: missing bound execution evidence")
        return problems
    try:
        files = {name: read_file(name, MAX_OBSERVATION) for name in (RUNTIME, RAW)}
        expected = build_observed_report(package, report['request_id'], report['lab'], report.get('admission'), files)
    except (KeyError, ValueError, OSError, TypeError, RecursionError) as exc:
        return [f'files/runtime evidence: {exc}']
    found = []
    # Generic Lab authors can describe their evidence in their own words. The
    # versioned deterministic rendering can additionally be verified verbatim.
    rendered = _load(files[RUNTIME], RUNTIME).get('report_rendering') == 'observed-smoke/1'
    # Incomplete observations must retain the evidence-derived explanation even
    # if the runner omits the optional renderer marker. A producer cannot turn
    # off this check to describe an unproven outcome as a success.
    verify_explanation = rendered or expected['outcome'] != 'completed'
    if verify_explanation:
        for key in ('summary', 'sections', 'limits'):
            if report.get(key) != expected[key]:
                found.append(f'{key}: differs from the rendered evidence summary')
    for k, value in expected['setup'].items():
        if (k != 'deviations' or verify_explanation) and not _same(report.get('setup', {}).get(k), value):
            found.append(f'setup/{k}: differs from linked execution evidence')

    def claims(rows, field):
        if verify_explanation:
            return rows
        # Descriptions may vary, while numeric values, units, arm and verdict must agree.
        ignored = {'checks': {'detail'}, 'not_run': {'reason'}}.get(field, set())
        return sorted(json.dumps({k: v for k, v in row.items() if k not in ignored},
                                 sort_keys=True) for row in rows)

    if report['outcome'] != expected['outcome']:
        found.append('outcome: differs from linked execution evidence')
    for key in ('results', 'checks', 'not_run'):
        if not _same(claims(report[key], key), claims(expected[key], key)):
            found.append(f'{key}: differs from linked execution evidence')
    if found:
        found.extend(expected['setup']['deviations'])
    return found


def render_report(report, package=None, files=None, receipt=None, native_response=None):
    """Deterministically render official report fields, retaining file identities and limitations."""
    from .lab_report_markdown import render
    return render(report, package or {}, files or {}, receipt, native_response)


# ---------------------------------------------------------------------------
# Pluggable General Benchmark Validator Registry (Slot 3: factory.lab-validator-plugin/1)
# ---------------------------------------------------------------------------

VALIDATOR_RECEIPT_SCHEMA = 'factory.lab-validator-plugin/1'
BENCHMARK_VALIDATOR_REGISTRY = {}


def register_benchmark_validator(name):
    """Register a general benchmark report check plugin without altering core smoke checks."""
    def _wrap(fn):
        BENCHMARK_VALIDATOR_REGISTRY[str(name)] = fn
        return fn
    return _wrap


def _validator_extract_numeric(report, metric_names):
    """Extract a measured numeric candidate metric from report['results'] or report['metrics']."""
    candidate_arms = {'candidate', 'changed', 'patched', 'new', 'experiment', 'target', ''}
    wanted = {m.lower() for m in metric_names}
    fallback = None
    for row in report.get('results') or []:
        if not isinstance(row, dict):
            continue
        m_status = row.get('measurement_status')
        if m_status is not None and str(m_status).strip().lower() != 'measured':
            continue
        val = row.get('value')
        if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        names = {
            str(row.get(k) or '').strip().lower()
            for k in ('metric', 'name', 'id', 'unified_metric')
            if row.get(k)
        }
        if not (names & wanted):
            continue
        arm = str(row.get('arm') or '').strip().lower()
        if arm in candidate_arms:
            return float(val)
        if fallback is None:
            fallback = float(val)
    raw_metrics = report.get('metrics')
    if isinstance(raw_metrics, dict):
        lowered = {str(k).lower(): v for k, v in raw_metrics.items()}
        for name in metric_names:
            val = lowered.get(name.lower())
            if val is not None and not isinstance(val, bool) and isinstance(val, (int, float)):
                return float(val)
    return fallback


@register_benchmark_validator('decode_min_tps')
def _check_decode_min_tps(report, threshold):
    val = _validator_extract_numeric(
        report,
        ('decode_tokens_per_second', 'decode_rate', 'decode', 'c-decode'),
    )
    if val is None:
        return dict(plugin='decode_min_tps', status='unmeasured', observed=None, threshold=threshold,
                    message='Decode throughput not measured in report')
    ok = val >= float(threshold)
    return dict(plugin='decode_min_tps', status='pass' if ok else 'fail', observed=round(val, 3),
                threshold=float(threshold),
                message=f'Observed {val:.2f} tok/s {"≥" if ok else "<"} {float(threshold):.2f} tok/s')


@register_benchmark_validator('ttft_max_ms')
def _check_ttft_max_ms(report, threshold):
    val = _validator_extract_numeric(report, ('client_ttft_ms', 'ttft_ms', 'ttft', 'c-ttft'))
    if val is None:
        return dict(plugin='ttft_max_ms', status='unmeasured', observed=None, threshold=threshold,
                    message='Client TTFT not measured in report')
    ok = val <= float(threshold)
    return dict(plugin='ttft_max_ms', status='pass' if ok else 'fail', observed=round(val, 3),
                threshold=float(threshold),
                message=f'Observed {val:.1f} ms {"≤" if ok else ">"} {float(threshold):.1f} ms')


@register_benchmark_validator('peak_memory_max_gib')
def _check_peak_memory_max_gib(report, threshold):
    val = _validator_extract_numeric(
        report,
        ('cgroup_peak_memory_bytes', 'sampled_peak_memory_bytes', 'peak_memory_bytes', 'peak_memory',
         'cgroup_peak_memory_gib', 'sampled_peak_memory_gib', 'peak_memory_gib'),
    )
    if val is None:
        for top_key in ('cgroup_peak_memory_bytes', 'peak_memory_bytes', 'sampled_peak_memory_bytes'):
            raw = report.get(top_key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                val = float(raw)
                break
    if val is None:
        return dict(plugin='peak_memory_max_gib', status='unmeasured', observed=None, threshold=threshold,
                    message='Peak memory (cgroup v2) not measured in report')
    gib = val / float(1024 ** 3) if val > 1024 * 1024 else val
    ok = gib <= float(threshold)
    return dict(plugin='peak_memory_max_gib', status='pass' if ok else 'fail', observed=round(gib, 3),
                threshold=float(threshold),
                message=f'Observed {gib:.2f} GiB {"≤" if ok else ">"} {float(threshold):.2f} GiB cgroup cap')


@register_benchmark_validator('bit_exact_parity')
def _check_bit_exact_parity(report, threshold):
    observed = None
    checks = report.get('checks')
    if isinstance(checks, list):
        for item in checks:
            if not isinstance(item, dict):
                continue
            cid = str(item.get('id') or item.get('check') or item.get('name') or '').strip().lower()
            if cid in {'bit_exact_parity', 'parity', 'bit_exact'}:
                if isinstance(item.get('passed'), bool):
                    observed = item['passed']
                elif isinstance(item.get('verdict'), str):
                    observed = item['verdict'].strip().lower() in {'pass', 'passed', 'ok', 'true', 'bit-exact'}
                break
    elif isinstance(checks, dict):
        for k in ('bit_exact_parity', 'parity', 'bit_exact'):
            if k in checks:
                raw = checks[k]
                observed = bool(raw) if isinstance(raw, bool) else str(raw).strip().lower() in {'pass', 'passed', 'ok', 'true', 'bit-exact'}
                break
    if observed is None:
        raw_metrics = report.get('metrics')
        if isinstance(raw_metrics, dict):
            for k in ('bit_exact_parity', 'parity'):
                if k in raw_metrics and raw_metrics[k] is not None:
                    raw = raw_metrics[k]
                    observed = bool(raw) if isinstance(raw, bool) else str(raw).strip().lower() in {'pass', 'passed', 'ok', 'true', 'bit-exact', '100', '100.0', '1.0'}
                    break
    if observed is None:
        return dict(plugin='bit_exact_parity', status='unmeasured', observed=None, threshold=bool(threshold),
                    message='Bit-exact parity check not present in report')
    ok = bool(observed) is bool(threshold)
    return dict(plugin='bit_exact_parity', status='pass' if ok else 'fail', observed=bool(observed),
                threshold=bool(threshold),
                message='Bit-exact greedy parity passed' if ok else 'Bit-exact parity check failed')


@register_benchmark_validator('p99_max_ms')
def _check_p99_max_ms(report, threshold):
    val = _validator_extract_numeric(
        report,
        ('p99_tail_latency_ms', 'p99_latency_ms', 'p99_ms', 'client_p99_ms', 'p99_tail_latency'),
    )
    if val is None:
        return dict(plugin='p99_max_ms', status='unmeasured', observed=None, threshold=threshold,
                    message='Cold-start P99 tail latency not measured in report')
    ok = val <= float(threshold)
    return dict(plugin='p99_max_ms', status='pass' if ok else 'fail', observed=round(val, 3),
                threshold=float(threshold),
                message=f'Observed P99 {val:.2f} ms {"≤" if ok else ">"} {float(threshold):.2f} ms')


def validate_benchmark_report(report, rules=None):
    """Run registered general benchmark validators over a Lab report and return a digest-bound receipt."""
    from .lab_mailbox import canonical

    if not isinstance(report, dict):
        raise ValueError('Expected a Lab report dictionary for benchmark validation')
    active_rules = dict(rules) if isinstance(rules, dict) and rules else {
        'peak_memory_max_gib': 108.0,
        'bit_exact_parity': True,
    }
    results = []
    for plugin_name, threshold in active_rules.items():
        validator = BENCHMARK_VALIDATOR_REGISTRY.get(str(plugin_name))
        if validator is None:
            results.append(dict(
                plugin=str(plugin_name),
                status='unknown_plugin',
                observed=None,
                threshold=threshold,
                message=f'Unregistered validator plugin {plugin_name!r}',
            ))
            continue
        results.append(validator(report, threshold))
    failed = [r for r in results if r['status'] in {'fail', 'unknown_plugin'}]
    measured = [r for r in results if r['status'] in {'pass', 'fail'}]
    report_sha = hashlib.sha256(canonical(report).encode('utf-8')).hexdigest()
    receipt = {
        'schema': VALIDATOR_RECEIPT_SCHEMA,
        'request_id': report.get('request_id'),
        'report_sha256': report_sha,
        'passed': len(failed) == 0,
        'measured_checks': len(measured),
        'total_checks': len(results),
        'available_plugins': sorted(BENCHMARK_VALIDATOR_REGISTRY),
        'checks': results,
    }
    receipt['receipt_sha256'] = hashlib.sha256(canonical(receipt).encode('utf-8')).hexdigest()
    return receipt


def finalize_report(package_path, admission_path, output):
    """Finalize already captured smoke evidence inside an existing command output directory."""
    import os
    import tempfile

    from .contract import atomic_json
    from .lab_mailbox import FILE_NAME
    from .lab_manager import admission_problems, report_problems
    from .release import open_payload

    package = json.loads(Path(package_path).read_bytes())
    admission = json.loads(Path(admission_path).read_bytes())
    output = Path(output)
    attachments = {}
    for name in (RUNTIME, RAW):
        with open_payload((output / 'files' / name).absolute()) as stream:
            attachments[name] = stream.read(MAX_OBSERVATION + 1)
    report = build_observed_report(package, admission['request_id'], admission['lab'], admission, attachments)
    directory = output / 'files'
    wanted_types = {row['name']: row.get('media_type') for row in package['lab_task'].get('deliverables', {}).get('files', [])}
    for path in sorted(directory.iterdir()):
        if path.name in (RAW, RUNTIME, 'report.md'):
            continue
        if not FILE_NAME.fullmatch(path.name):
            raise ValueError('Invalid report attachment name')
        with open_payload(path.absolute()) as stream:
            size = os.fstat(stream.fileno()).st_size
            sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        ref = dict(name=path.name, sha256=sha, size=size)
        if wanted_types.get(path.name):
            ref['media_type'] = wanted_types[path.name]
        report['files'].append(ref)
    markdown = render_report(report, package, attachments).encode('utf-8')
    report['files'].append(dict(name='report.md', sha256=hashlib.sha256(markdown).hexdigest(), size=len(markdown),
                                media_type=wanted_types.get('report.md') or 'text/markdown'))
    problems = report_problems(report, package) + admission_problems(report, package, admission['request_id'])
    if problems:
        raise ValueError('Cannot publish report: ' + '; '.join(problems))
    with tempfile.TemporaryDirectory(dir=output) as staging:
        tmp = Path(staging) / 'report.md'
        with tmp.open('xb') as stream:
            stream.write(markdown)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, directory / 'report.md')
    atomic_json(output / 'report.json', report)


def main(argv=None):
    """Finalize captured smoke evidence inside an existing command output directory."""
    import argparse

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument('--package', type=Path, required=True)
    parser.add_argument('--admission', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='existing command output containing files/')
    args = parser.parse_args(argv)
    try:
        finalize_report(args.package, args.admission, args.output)
    except ValueError as exc:
        parser.exit(1, str(exc) + '\n')


if __name__ == '__main__':
    main()
