"""Technical report views of the existing Factory report and its captured evidence."""
import hashlib
import json
import re
from datetime import datetime

from .lab_manager import verdict_of
from .lab_report_context import build_context, markdown_context

UNKNOWN = 'unavailable'
SENDER_MARKER = '<!-- factory-lab-readable/1 -->'


def code(value):
    """One literal Markdown span. Preserve whitespace in generated text using JSON quotes."""
    text = str(value).replace('\r', '\\r').replace('\n', '\\n')
    mark = '`' * (1 + max((len(s) for s in re.findall(r'`+', text)), default=0))
    pad = ' ' if '`' in text or text.startswith(' ') or text.endswith(' ') else ''
    return f'{mark}{pad}{text}{pad}{mark}'


def literal(value):
    return code(json.dumps(value, ensure_ascii=False, separators=(', ', ': '))) if value is not None else UNKNOWN


def _fields(value):
    return value if isinstance(value, dict) else {}


def _comparison(expected, observed):
    if observed is None:
        return f'{literal(expected)} requested. Observation unavailable.'
    if expected == observed and expected is not None and isinstance(expected, bool) == isinstance(observed, bool):
        return f'{literal(expected)} requested and observed.'
    return f'{literal(expected)} requested. Runner observed {literal(observed)}.'


def _file(name, received):
    # Only link validated mailbox names. Other values stay literal.
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', name):
        return code(name)
    return f'[{name}]({"files/" if received else ""}{name})'


def _observation(files, name):
    data = files.get(name)
    return json.loads(data) if data is not None else {}


def native_response_reader(manifest, report_files, open_attachment, *, received):
    """Resolve a native response to its authenticated Factory attachment and relative link."""
    artifacts = {row['name']: (f'artifact-{i:04d}', row) for i, row in enumerate(manifest.get('artifacts', []))}
    files = {row['name']: row for row in report_files}

    def read(location):
        if location not in artifacts:
            return None, None
        name, ref = artifacts[location]
        if any(files.get(name, {}).get(key) != ref[key] for key in ('sha256', 'size')):
            return None, None
        link = _file(name, received)
        if ref['size'] > 1 << 20:
            return link, None
        with open_attachment(name, ref) as stream:
            data = stream.read(ref['size'] + 1)
        if len(data) != ref['size'] or hashlib.sha256(data).hexdigest() != ref['sha256']:
            raise ValueError('Native response differs from its authenticated attachment')
        try:
            response = json.loads(data)
        except (UnicodeError, ValueError, RecursionError):
            response = None
        return link, response if isinstance(response, dict) else None

    return read


def _duration(start, end):
    try:
        first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if first.tzinfo is not None and last.tzinfo is not None and last >= first:
            return f'{(last - first).total_seconds():g} s'
    except (TypeError, ValueError):
        pass
    return UNKNOWN


def _details(report, package, run):
    task = package.get('lab_task', {})
    contract = package.get('contract', {}).get('document', {})
    release = package.get('release', {})
    doc = release.get('document', {})
    arm = run.get('arm')
    requested_arm = next(iter(task.get('arms', {})), None)
    subject_name = task.get('arms', {}).get(requested_arm, {}).get('subject')
    subject = package.get('subjects', {}).get(subject_name, {})
    engine = doc.get('engine', {})
    pins = contract.get('subject', {}).get('engine', {})
    setup = report.get('setup', {})
    start, end = setup.get('started_at'), setup.get('ended_at')
    receipt = report.get('admission', {})
    rows = [
        f"- Factory task {code(package.get('origin', {}).get('task_id', UNKNOWN))}, Lab task {code(report['lab_task_id'])}, "
        f"request {code(report['request_id'])}.",
        f"- Package {code(report['package_id'])}. Contract {code(report['contract']['id'])}, SHA-256 {code(report['contract']['sha256'])}.",
        f"- Sealed release {code(release.get('digest', UNKNOWN))}. Admission {code(receipt.get('decision', UNKNOWN))}, "
        f"receipt {code(receipt.get('admission_id', UNKNOWN))}.",
        f"- Engine {code(pins.get('name', UNKNOWN))}. Contract source revision {code(pins.get('revision', UNKNOWN))}. "
        f"Subject build attempt {code(subject.get('build_attempt_id', UNKNOWN))}.",
    ]
    if run:
        rows += [f"- Experiment arm {_comparison(requested_arm, arm)} Runner invocation {code(run.get('invocation_id', UNKNOWN))}. "
                 f"Factory run ID {code(package.get('origin', {}).get('run_id', UNKNOWN))}."]

        for key, identity, label in [('manifest', 'manifest_digest', 'OCI manifest'), ('config', 'config_digest', 'OCI configuration'),
                                     ('executable', 'executable_sha256', 'Engine executable SHA-256')]:
            value = engine.get(key, {}).get('sha256' if key == 'executable' else 'digest')
            rows.append(f'- {label} — {_comparison(value, run.get(identity))}')
        target = contract.get('target', {}).get('profile')
        platform = engine.get('platform', {})
        rows.append(f"- Target profile {_comparison(target, run.get('profile'))} Sealed image platform "
                    f"{code('/'.join(platform.get(k, UNKNOWN) for k in ('os', 'architecture')))}. "
                    f"Runner {code(setup.get('runner', UNKNOWN))}.")
        env = run.get('environment')
        if isinstance(env, dict):
            rows.append('- Observed host environment — ' + ', '.join(
                f'{key} {literal(env.get(key))}' for key in ('hostname', 'os', 'architecture', 'gpu', 'driver')) + '.')
        else:
            rows.append('- Physical host, GPU inventory and driver version unavailable in the runner observation.')
        model = _fields(run.get('model'))
        members = doc.get('pack', {}).get('members', [])
        for member in members:
            observed = model if len(members) == 1 or model.get('name') == member['name'] else {}
            rows.append(f"- Model {code(member['name'])} · bytes {_comparison(member['size'], observed.get('size'))} "
                        f"SHA-256 {_comparison(member['sha256'], observed.get('sha256'))}")
        want = doc.get('launch', {}).get('arms', {}).get(requested_arm, {})
        got = _fields(run.get('launch'))
        rows.append(f"- Launch arguments — {_comparison(want.get('argv'), got.get('argv'))}")
        rows.append(f"- Container limits — {_comparison(want.get('limits'), got.get('limits'))}")
        rows.append(f"- Mounts — {_comparison(want.get('mounts'), got.get('mounts'))}")
        # Arbitrary environment values can include secrets; compare them without echoing their contents.
        if want.get('env') == got.get('env') == {}:
            rows.append('- The sealed launch and observed launch both specify zero environment overrides.')
        else:
            rows.append(f"- Environment overrides match the sealed launch: {literal(want['env'] == got['env'])}."
                        if 'env' in want and 'env' in got else '- Effective environment overrides unavailable.')
        rows.append('- Runner lifecycle flags — ' + ', '.join(
            f'{label} {literal(run.get(key))}' for label, key in [('engine started', 'engine_started'),
            ('model loaded', 'model_loaded'), ('inference ran', 'inference_ran')]) + '.')
    rows.append(f"- Recorded interval {code(start or UNKNOWN)} to {code(end or UNKNOWN)}. "
                f"Elapsed {_duration(start, end)}. Engine exit status {literal(run.get('exit_code'))}.")
    return rows


def _completion(lines, params, raw, source):
    req, response = _fields(raw.get('request')), _fields(raw.get('response'))
    settings = _fields(response.get('generation_settings'))
    lines += [
        f"- Prompt — {_comparison(params.get('prompt'), req.get('prompt'))}",
        '- ' + ' '.join(f'{label} {_comparison(params[key], settings.get(key))}' if key in params
                        else f'{label} transmitted {literal(req.get(key))}, effective {literal(settings.get(key))}.'
                        for label, key in [('Seed', 'seed'), ('Temperature', 'temperature'), ('Generation limit', 'n_predict')]),
        f"- Generated text, JSON-quoted to preserve whitespace: {literal(response.get('content'))}.",
        f"- Reported generated-token count {literal(response.get('tokens_predicted'))}. "
        f"Native IDs in generation order {literal(response.get('tokens'))}. Stop reason {literal(response.get('stop_type'))}.",
    ]
    pieces = response.get('completion_probabilities')
    if isinstance(pieces, list):
        octets = [entry.get('bytes') if isinstance(entry, dict) else None for entry in pieces]
        lines.append(f"- Emitted bytes in the same order {literal(octets)}.")
    if 'http_status' in raw:
        lines.append(f"- Completion HTTP status {literal(raw['http_status'])}.")
    if 'response_body_base64' in raw:
        lines.append(f'- The exact HTTP response body is retained as Base64 in {source} under `response_body_base64`.')
    for label, error in [('Runner', raw.get('error')), ('Engine response', response.get('error'))]:
        if error:
            # Exceptions can embed a local pathname (including inside quoted messages).
            # Preserve the immutable response attachment; avoid replicating such text in Markdown.
            if re.search(r'(?:^|[\s=(\x22\x27:])(?:/[^/\s]|[A-Za-z]:[\\/])', str(error)):
                lines.append(f"- {label} error contains a local path. See {source} for the original diagnostic.")
            else:
                lines.append(f"- {label} error {literal(error)}.")


def _coverage(lines, report, package, native, observed, native_response):
    task = package.get('lab_task', {})
    spec = package.get('contract', {}).get('document', {})
    modes = {'llama-benchy': 'llama-benchy', 'gsm8k': 'GSM8K', 'ruler': 'RULER', 'infer-check': 'infer-check',
             'token-probability': 'token-probability comparison', 'nsys': 'Nsight Systems', 'ncu': 'Nsight Compute'}
    cases = task.get('extensions', {}).get('spark.agent-v1', {}).get('cases', [])
    known = {c['adapter'].lower() for c in cases}
    contract_id = package.get('contract', {}).get('id')
    from .lab_observed_report import observed_checks, required_token_count
    closed_catalog = bool(cases) or bool(observed_checks(package) and observed)
    if contract_id == 'muse-nvfp4-spark-v2':
        # The IFBench task uses workload request IDs, not tool names as test IDs.
        bindings = {'pp512_tg32': 'llama-benchy', 'gsm8k_sample': 'gsm8k',
                    'ruler_sample': 'ruler', 'infer_check_sample': 'infer-check'}
        selected = {rid for t in task.get('tests', []) for rid in t.get('requests', [])}
        for rid in sorted(selected & bindings.keys()):
            tool = bindings[rid]
            known.add(tool)
            lines.append(f"- Requested workload {code(rid)} uses {modes[tool]}.")
        if 'token_probs' in selected:
            lines.append('- The requested token-probability capture can supply one arm of a comparison.')
    known.update(str(t['id']).lower() for t in task.get('tests', []))
    known.add(str(spec.get('workload', {}).get('tool', '')).lower())
    measurements = spec.get('measurement', {}).get('metrics', {})
    native_obs = native.get('observations', [])
    tests = task.get('tests')
    if tests is None:
        # The one-argument renderer has official results, but no request to establish coverage.
        ids = dict.fromkeys(r['test_id'] for r in [*report['results'], *report['checks']])
        tests = [dict(id=i, measure=list(dict.fromkeys(r['metric'] for r in report['results'] if r['test_id'] == i)))
                 for i in ids]
    for test in tests:
        tid = test['id']
        case = next((c for c in cases if c['id'] == tid), {})
        for metric in test.get('measure', []):
            rows = [r for r in report['results'] if r['test_id'] == tid and r['metric'] == metric]
            if not rows:
                lines.append(f"- {code(tid)} / {code(metric)} — unavailable. "
                             f"Requested unit {code(measurements.get(metric, {}).get('unit', UNKNOWN))}.")
            for r in rows:
                values = r.get('samples', r.get('value'))
                source = next((n.get('raw_artifact') for n in native_obs if n.get('case') == tid and
                               n.get('metric') == metric and n.get('arm') == r.get('arm')), None)
                if observed:
                    source = 'execution-response.json'
                lines.append(f"- {code(tid)} / {code(r['arm'])} / {code(metric)} — {literal(values)} {r['unit']}. "
                             f"Evidence {code(source or 'official report result row')}.")
        for check in (r for r in report['checks'] if r['test_id'] == tid):
            name = check['check']
            if name == 'tokens_present' and (observed or case):
                reqs = spec.get('workload', {}).get('requests', [])
                req = next((r for r in reqs if r['id'] == tid), {}) if case else (reqs[0] if len(reqs) == 1 else {})
                n = case['config']['max_tokens'] if case else req.get('params', {}).get('n_predict')
                exact = required_token_count(package, req)
                count = f"Exactly {exact}" if exact is not None else f"At least one and at most {n if n is not None else UNKNOWN}"
                criterion = (f"{count} generated tokens with matching native IDs and nonempty emitted bytes "
                             "that reproduce the returned text, under the pinned configuration.")
            elif case and name == 'exact_text':
                criterion = f"The returned text must equal {literal(case['config'].get('expected'))}, including whitespace."
            elif case and name == 'accuracy_threshold':
                criterion = f"Fraction correct must be at least {literal(case['config'].get('min_accuracy'))}."
            elif case and name == 'identical_outputs':
                criterion = f"All {literal(case['config'].get('runs'))} responses to the same prompt must match."
            elif name == 'version_memory_bound' and observed:
                launches = package.get('release', {}).get('document', {}).get('launch', {}).get('arms', {})
                cap = launches.get(check.get('arm'), {}).get('limits', {}).get('memory_bytes')
                criterion = (f"Successful version command with checkpoint unmounted and unloaded, and same-run "
                             f"memory.peak below the sealed memory.max of {literal(cap)} bytes.")
            else:
                criterion = next((c.get('does') for c in spec.get('correctness', {}).get('checks', [])
                                  if c['id'] == name), None) or 'See the sealed test specification.'
            lines.append(f"- {code(tid)} / {code(name)} — **{check['verdict']}**. Criterion: {criterion}")
            if check['verdict'] == 'pass' and name == 'tokens_present' and (observed or case):
                lines.append('  The verifier matched each ID to its recorded bytes and reconstructed the exact response, including whitespace.')
            elif check.get('detail'):
                lines.append(f"  {check['detail']}")
        if test.get('check') == 'tokens_present' and case and native_response:
            location = f"{case['arm']}/{tid}/response.json"
            source, raw = native_response(location)
            if source:
                lines.append(f"- Original completion for {code(tid)}: {source}.")
            if raw is not None:
                params = dict(prompt=case['config']['prompt'], n_predict=case['config']['max_tokens'])
                _completion(lines, params, raw, source)
            else:
                lines.append('- No interpretable native completion is available for this case.')
        if case:
            reasons = native.get('case_errors', {}).get(case['arm'], {}).get(tid)
            windows = [o.get('sampling_window') for o in native_obs if o.get('case') == tid and o.get('sampling_window')]
            if windows:
                window = windows[0]
                lines.append(f"- First recorded sample window {literal(window)}.")
            claims = [o for o in native_obs if o.get('case') == tid and o.get('status') == 'available']
            lines.append(f"- Requested adapter {code(case['adapter'])} version {code(case.get('version', UNKNOWN))} for {code(tid)}. "
                         + (f"Case error {literal(reasons)}." if reasons else
                            "Produced measured observations." if claims else "Execution unconfirmed by a measurement."))
    for missing in report['not_run']:
        lines.append(f"- Unavailable or skipped {code(missing['test_id'])} — {missing['reason']}.")
    if task and closed_catalog:
        unrequested = [label for name, label in modes.items() if name not in known]
        if unrequested:
            lines.append('- Tools outside this request: ' + ', '.join(unrequested) + '.')


def render(report, package, files, receipt=None, native_response=None):
    """Render facts from parsed, correlated Store or producer evidence; no model call."""
    from .lab_observed_report import MODE_EXTENSION, RAW, RUNTIME, STORY, observed_checks
    run, raw = _observation(files, RUNTIME), _observation(files, RAW)
    native = _observation(files, 'spark-report.json')
    backend = native.get('runtime', {}).get('backend')
    mode = run.get('evidence_mode') or ('synthetic' if backend == 'offline-fixture' else None)
    if mode is None:
        from .lab_report_context import _execution_plan
        execution = _execution_plan(package, files)
        if execution.get('evidence_mode') == 'live':
            mode = 'real'

    title = ('Synthetic execution' if mode == 'synthetic' else 'Runner-reported hardware execution'
             if mode == 'real' else 'Execution provenance unavailable')
    kind = report['contract']['id']
    checks = observed_checks(package)
    version = 'version_memory_bound' in checks and ('tokens_present' not in checks or '--version' in raw.get('argv', []))
    completion = 'tokens_present' in checks and not version
    scope = ('Stories inference smoke' if completion and kind == STORY else 'Completion smoke' if completion and not native
             else 'Version and memory smoke' if version else 'Lab experiment')
    lines = [f'# {scope} — {title}', '', '## 1. Summary and scope', '',
             package.get('lab_task', {}).get('purpose') or 'The Lab request defines the workload.',
             f"Recorded outcome **{report['outcome']}**. Experiment verdict **{verdict_of(report, package)}**."]
    required_mode = package.get('lab_task', {}).get('extensions', {}).get(MODE_EXTENSION)
    if required_mode:
        lines.append(f'The Manager required {code(required_mode)} execution evidence in the sealed request.')
    if mode == 'synthetic':
        lines.append('The fixture supplied the runtime observations. The lifecycle flags describe a simulation. No hardware performance was measured.')
    elif mode != 'real':
        lines.append('The supplied evidence does not identify this as a hardware or synthetic execution.')
    if checks and package:
        count = len(package.get('contract', {}).get('document', {}).get('workload', {}).get('requests', []))
        lines.append(f"The contract specifies {count} workload request{'s' if count != 1 else ''}. "
                     f"Runner state {code(run.get('state', UNKNOWN))}.")
    lines += ['', markdown_context(build_context(report, package, files))]
    lines += ['', '## 2. Setup and execution', '', *_details(report, package, run)]
    if not package:
        lines.append('Sealed package and runner attachments were not supplied to this view.')
    if native:
        lines.append(f"- Native attempt {code(native.get('attempt_id', UNKNOWN))}. "
                     f"Backend {code(backend or UNKNOWN)}, outcome {code(native.get('execution_outcome', UNKNOWN))}, "
                     f"cleanup {code(native.get('cleanup_status', UNKNOWN))}, readiness {code(native.get('machine_readiness', UNKNOWN))}.")
        runtime = native.get('runtime', {})
        for arm in native.get('arms', []):
            lines.append(f"- Native arm {code(arm['id'])}, requested engine image {literal(arm.get('engine_image'))}, "
                         f"requested model {literal(arm.get('model'))}.")
        for label, key in [('Engine image', 'engine_image'), ('Client image', 'client_image'), ('Engine revision', 'engine_commit'),
                           ('GPU', 'gpu_name'), ('Driver', 'driver_version')]:
            lines.append(f"- Runner-reported {label.lower()} {literal(runtime.get(key))}.")
        lines.append(f"- Approved budgets {literal(native.get('budgets'))}.")
        controls = runtime.get('controls', {})
        lines.append(f"- Runner-reported controls {literal(controls or None)}.")
        lines.append(f"- Verified input identities {literal(sorted(native.get('verified_inputs', {})))}.")
        lines.append(f"- Native finalization timestamp {literal(native.get('finalizing_utc'))}.")
    lines += ['', '## 3. Results and tool coverage', '']
    if completion and (raw or not native):
        reqs = package.get('contract', {}).get('document', {}).get('workload', {}).get('requests', [])
        _completion(lines, reqs[0].get('params', {}) if len(reqs) == 1 else {}, raw, code(RAW))
    elif version:
        lines += [f"- Version command {literal(raw.get('argv'))}. Command exit {literal(raw.get('exit_code'))}.",
                  f"- stdout {literal(raw.get('stdout'))}. stderr {literal(raw.get('stderr'))}.",
                  f"- Checkpoint mounted {literal(raw.get('checkpoint_mounted'))}, loaded {literal(raw.get('checkpoint_loaded'))}. "
                  f"Cgroup observation {literal(raw.get('cgroup'))}."]
    _coverage(lines, report, package, native, raw if checks else {}, native_response)
    for key, label in (('smoke', 'Smoke'), ('warmed_benchmark', 'Warmed benchmark')):
        if section := report.get('sections', {}).get(key):
            lines += ['', f'### {label}', '', section]
    lines += ['', '## 4. Raw evidence, deviations and errors', '']
    for ref in sorted(report['files'], key=lambda r: r['name']):
        if ref['name'] == 'report.md' and receipt is None:
            continue  # A sender document cannot include its own digest.
        lines.append(f"- {_file(ref['name'], receipt is not None)} · {ref['size']:,} bytes · SHA-256 {code(ref['sha256'])}.")
    if native:
        manifest = _observation(files, 'spark-manifest.json')
        for i, ref in enumerate(manifest.get('artifacts', [])):
            if ref['name'] != 'report.json':
                lines.append(f"- {code(ref['name'])} is stored as {code(f'artifact-{i:04d}')}.")
    lines.append('')
    deviations = report.get('setup', {}).get('deviations', [])
    if deviations:
        lines.extend(f'- {problem}' for problem in deviations)
    elif report.get('sections', {}).get('deviations'):
        lines.append(report['sections']['deviations'])
    if checks and raw:
        if all(ref['name'] in (RAW, RUNTIME, 'report.md') for ref in report['files']):
            lines.append('No separate process log, resource sample file or profiler trace was attached.')
        lines.append('Configured limits are shown in Setup. The smoke result contains no CPU/GPU utilization or throughput metric.'
                     if not any(r['metric'] not in ('generated_tokens', 'cgroup_memory_peak_bytes', 'cgroup_memory_max_bytes')
                                for r in report['results']) else 'The measured quantities and their units are listed in Results.')
    lines += ['', '## 5. Verdict and report return', '']
    if receipt is None:
        lines.append('This is the Agent copy prepared for publication. Receiving-side validation and downstream acceptance are pending at this point.')
    else:
        lines += [f"The Manager recorded **valid={str(receipt['valid']).lower()}** for the returned JSON and attachments. "
                  f"Its experimental verdict was **{receipt['report']['verdict']}**. Validation problems: {literal(receipt['problems'])}.",
                  f"Mailbox message {code(receipt.get('report_message_id') or UNKNOWN)}. Evidence record {code(receipt['evidence_id'])}.",
                  f"Official JSON SHA-256 {code(receipt['report_sha256'])}. [Manager receipt](receipt.json).",
                  'This receipt establishes Manager validation. Further release or Studio acceptance is unconfirmed.']
    if receipt is None:
        lines += ['', SENDER_MARKER]
    return '\n'.join(lines) + '\n'
