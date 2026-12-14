"""Best-effort append-only factory telemetry. All writers share a locked sequence."""
from __future__ import annotations
try:
    import fcntl
except ImportError:  # Windows: read-only viewers (story, monitor, demo board) only; writers need POSIX
    fcntl = None
import hashlib
import json
import math
import os
from pathlib import Path
import time
from functools import lru_cache
from .redact import sanitize

SCHEMA = 'factory.telemetry/1'


def home_path(home=None):
    return Path(home or os.environ.get('FACTORY_HOME', '~/.jiuwenswarm-factory')).expanduser().resolve()


def error(home, event, exc):
    try:
        directory = home_path(home) / 'telemetry'
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / 'errors.jsonl').open('a') as out:
            fcntl.flock(out, fcntl.LOCK_EX)
            out.write(json.dumps(dict(ts=time.time(), event=event, error=type(exc).__name__)) + '\n')
            out.flush()
            os.fsync(out.fileno())
    except Exception:
        pass


def _last_seq(out):
    """Sequence of the final record. Every append holds the exclusive lock and
    writes seq + 1, so the last line carries the maximum; reading only the tail
    keeps emit O(1) instead of re-parsing the whole log on every event."""
    end = out.seek(0, os.SEEK_END)
    position, tail = end, b''
    while position > 0:
        step = min(65536, position)
        position -= step
        out.seek(position)
        tail = out.read(step) + tail
        body = tail.rstrip(b'\n')
        cut = body.rfind(b'\n')
        if cut >= 0 or position == 0:
            try:
                return json.loads(body[cut + 1:])['seq']
            except (ValueError, KeyError, TypeError):
                break
    # Damaged tail: fall back to the full scan (which fails loudly on bad lines).
    out.seek(0)
    seq = 0
    for line in out:
        seq = max(seq, json.loads(line)['seq'])
    return seq


def emit(home, event, task_id, *, turn=None, **fields):
    try:
        directory = home_path(home) / 'telemetry'
        directory.mkdir(parents=True, exist_ok=True)
        # events itself is the lock and sequence authority: no separate counter can drift.
        with (directory / 'events.jsonl').open('a+b') as out:
            fcntl.flock(out, fcntl.LOCK_EX)
            seq = _last_seq(out)
            if turn is None:
                value = os.environ.get('FACTORY_TURN', '')
                turn = int(value) if value.isdigit() else None
            record = sanitize(dict(fields, schema=SCHEMA, event=event, ts=time.time(),
                                   task_id=task_id, turn=turn, seq=seq + 1))
            out.write((json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8'))
            out.flush()
            os.fsync(out.fileno())
            return record
    except Exception as exc:
        error(home, event, exc)
    return None


def read_events(home=None, task_id=None, since=None):
    path = home_path(home) / 'telemetry/events.jsonl'
    if not path.is_file():
        return []
    threshold = None
    if since not in (None, ''):
        try:
            threshold = float(since)
        except ValueError:
            from datetime import datetime
            threshold = datetime.fromisoformat(str(since).replace('Z', '+00:00')).timestamp()
    result = []
    # Cheap prefilter: a record for task_id must contain its JSON-encoded form.
    # Only used when encoding cannot alter the text (no quotes/escapes).
    needle = task_id if isinstance(task_id, str) and json.dumps(task_id, ensure_ascii=False)[1:-1] == task_id else None
    with path.open(encoding='utf-8') as source:
        if fcntl is not None:
            fcntl.flock(source, fcntl.LOCK_SH)
        for line in source:
            if needle is not None and needle not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if (task_id is None or record['task_id'] == task_id) and (threshold is None or record['ts'] > threshold):
                result.append(record)
    return result


@lru_cache(maxsize=None)
def release(capability):
    name = {'lab': 'lab_client', 'inspector': 'engine_inspector'}.get(capability.split('.')[0], capability.split('.')[0])
    folder = Path(__file__).with_name('ccs') / name
    if not (folder / 'cc.yaml').is_file():
        return dict(capsule=capability.split('.')[0], capsule_version=None, release_sha256=None)
    manifest = (folder / 'cc.yaml').read_text()
    values = dict(line.split(':', 1) for line in manifest.splitlines() if line.startswith(('id:', 'version:')))
    files = {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(folder.rglob('*')) if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc'}
    digest = hashlib.sha256(''.join(f'{p}\0{h}\n' for p, h in files.items()).encode()).hexdigest()
    return dict(capsule=values['id'].strip(), capsule_version=values['version'].strip(), release_sha256=digest)


def attempt_context(capability, outputs):
    """Retain explicit receipt ownership; nested loop results belong to children."""
    if not isinstance(outputs, dict):
        return dict(attempt_id=None, attempt_task_id=None, attempt_attribution=None)
    cycle = outputs.get('result')
    if (capability == 'factory_loop.execute' and isinstance(cycle, dict)
            and cycle.get('state') in {'submitted', 'collected'}
            and all(isinstance(cycle.get(k), str) and cycle[k]
                    for k in ('cycle_id', 'child_task_id', 'attempt_id'))):
        return dict(attempt_id=cycle['attempt_id'], attempt_task_id=cycle['child_task_id'],
                    attempt_attribution='loop_child_receipt')
    return dict(attempt_id=outputs.get('attempt_id'), attempt_task_id=None, attempt_attribution=None)


def call(home, task_id, capability, packet, result, started, *, replay=False, store=None, turn=None):
    try:
        identity = release(capability)
        packet = packet if isinstance(packet, dict) else {}
        evidence, artifacts = None, None
        if store is not None:
            evidence = store._db.execute('SELECT count(*) FROM evidence WHERE task_id=?', (task_id,)).fetchone()[0]
            artifacts = store._db.execute('SELECT coalesce(sum(size),0) FROM artifacts WHERE task_id=?', (task_id,)).fetchone()[0]
        clean_inputs = sanitize(packet.get('inputs', {}))
        # Informational routing context only; it is never read by dispatch/admission.
        try:
            context = json.loads(os.environ.get('FACTORY_JOB_TELEMETRY', '{}'))
        except ValueError:
            context = {}
        context = {k: context.get(k) for k in ('invoked_capsule', 'invoked_capability',
                   'invoked_capsule_version', 'invoked_release_sha256')} if isinstance(context, dict) else {}
        outputs = result.get('outputs', {})
        return emit(home, 'cc.call', task_id, turn=turn, **identity, capability=capability,
                    **context, backend_capsule=identity['capsule'], backend_capability=capability,
                    call_id=packet.get('call'),
                    **attempt_context(capability, outputs),
                    duration_ms=(time.perf_counter() - started) * 1000,
                    in_bytes=len(json.dumps(packet, ensure_ascii=False).encode()),
                    out_bytes=len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode()),
                    outcome=result['outcome'], error_code=result.get('error', {}).get('code'),
                    task_evidence_records=evidence, task_artifact_bytes=artifacts,
                    inputs=clean_inputs, resources=sanitize(packet.get('resources', {})),
                    inputs_redacted=clean_inputs != packet.get('inputs', {}), replay=replay)
    except Exception as exc:
        error(home, 'cc.call', exc)


def emit_reviewer_call(home, task_id, *, role, selector=None, node_id=None, outcome='ok',
                       passed=None, error_kind=None, decided_by=None, duration_ms=None,
                       tokens=None, model=None, turn=None, record_id=None, session_id=None, **extra):
    return emit(
        home, 'reviewer.call', task_id, turn=turn, role=role, selector=selector,
        node_id=node_id, outcome=outcome, passed=passed, error_kind=error_kind,
        decided_by=decided_by, duration_ms=duration_ms, tokens=tokens, model=model,
        record_id=record_id, session_id=session_id, **extra,
    )


def emit_reuse(home, task_id, *, action, kind, compat_key, node_id=None,
               source_task_id=None, source_record_id=None, turn=None, **extra):
    return emit(
        home, 'reuse.decision', task_id, turn=turn, action=action, kind=kind,
        compat_key=compat_key, node_id=node_id, source_task_id=source_task_id,
        source_record_id=source_record_id, **extra,
    )


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _token_count(tokens):
    if _is_number(tokens):
        return int(tokens)
    if isinstance(tokens, dict):
        if _is_number(tokens.get('total_tokens')):
            return int(tokens['total_tokens'])
        total = 0
        for key in ('input_tokens', 'output_tokens'):
            if _is_number(tokens.get(key)):
                total += int(tokens[key])
        return total
    return 0


def _lab_kind(kind):
    if not isinstance(kind, str):
        return False
    low = kind.strip().lower()
    return low in {'lab', 'lab_run', 'lab_ab', 'ab', 'spark', 'spark_eval', 'capped_run', 'native_result', 'measure'} or low.startswith(('lab', 'spark'))


def ab_improved(result, evaluation):
    return (result.get('gate') == 'improved' and evaluation.get('correctness') == 'pass'
            and evaluation.get('execution_outcome') == 'ok')


def custody_publication(store, task, nodes, receipt):
    """Project a verified Lab Manager publication into a custody KPI event."""
    from .final_binding import binding_record
    from .lab_manager import custody_delivery, matches_custody_receipt

    values = receipt['values']
    delivery = values.get('delivery') if isinstance(values, dict) else None
    if not isinstance(delivery, dict) or delivery.get('custody') is not True:
        return None
    node_id = delivery.get('node_id')
    node = nodes.get(node_id) if isinstance(node_id, str) else None
    if not node or not custody_delivery(task, node):
        return None
    # Match the recorded dispatch without rechecking live capsule releases.
    binding = binding_record(store, task['task_id'], node_id, delivery.get('dispatch'))
    if binding and matches_custody_receipt(receipt, binding):
        return dict(record_id=receipt['obs_id'], request_id=values['request_id'],
                    node_id=node_id, accepted=True)
    return None


def record(home, table, value, *, store=None):
    """Called only after the containing evidence transaction commits."""
    try:
        task_id = value['task_id']
        if table == 'plan_patches':
            emit(home, 'plan.patch', task_id, graph_rev=value['rev'],
                 decision_rev=value['decision_rev'], origin=value['origin'],
                 patch=value['patch'],
                 operations={k: len(v) for k, v in value['patch'].items()})
        elif table == 'attempts':
            history = value['history']
            latest = history[-1]
            if latest.get('state') != value['state']:
                return
            started, ended = value.get('started'), value.get('ended')
            queued = history[0]['created']
            emit(home, 'job.transition', task_id, attempt_id=value['attempt_id'], kind=value['kind'],
                 **{'from': latest.get('previous'), 'to': value['state']},
                 queue_wait_s=started - queued if started is not None else None,
                 run_s=(ended - started) if ended is not None and started is not None else None)
        elif table == 'decisions':
            emit(home, 'decision', task_id, rev=value['rev'], action_type=value['action'].get('type'),
                 evidence_id_count=len(value['evidence_ids']), reason_length=len(value.get('reason_for_change', '')),
                 component=value['action'].get('component'), image=value['action'].get('image'),
                 ratio=value['action'].get('ratio'), reason=value['action'].get('reason'))
        elif table == 'evaluations' or (table == 'observations' and value.get('kind') in {'build_result', 'lab_result', 'ab_result'}):
            event = 'evaluation' if table == 'evaluations' else value['kind'].replace('_', '.')
            inputs = value.get('inputs', {})
            values = value.get('values', inputs.get('run', {}))
            details = values.get('details', {})
            checks = details.get('engagement_checks', {})
            emit(home, event, task_id, record_id=value.get('eval_id', value.get('obs_id')),
                 **({'observation_id': inputs.get('observation_id')} if table == 'evaluations' else {}),
                 attempt_id=value.get('host_run', {}).get('attempt_id'),
                 wall_s=values.get('wall_s', values.get('wall_seconds', values.get('build_wall_seconds'))),
                 gate=values.get('gate'), ratio=values.get('ratio'), aa_gap=values.get('aa_gap'),
                 output_class=values.get('output_class'), per_arm_ms=values.get('per_arm_ms'),
                 cache_hit=values.get('cache_hit'), ms_per_token=details.get('eval_ms_per_token'),
                 correctness=value.get('correctness', values.get('correctness')),
                 execution_outcome=value.get('execution_outcome', values.get('execution_outcome')),
                 improved=values.get('improved'),
                 spark_s=values.get('spark_s', values.get('lease_s', values.get('eval_s'))),
                 engagement={'x': sum(v is True for v in checks.values()), 'y': len(checks)} if checks else None)
        elif table == 'observations':
            obs_kind = value.get('kind')
            values = value.get('values') if isinstance(value.get('values'), dict) else {}
            if obs_kind in {'lab_request', 'lab_compiled_custody'} and store is not None:
                if not isinstance(values.get('delivery'), dict) or values['delivery'].get('custody') is not True:
                    return
                from .taskgraph import plan_get
                task = store.get_task(task_id)
                nodes = {node['node_id']: node for node in plan_get(store, task_id)['nodes']}
                if event := custody_publication(store, task, nodes, value):
                    emit(home, 'lab.custody', task_id, **event)
            elif obs_kind == 'node_check':
                state = values.get('state')
                if state in (None, 'finished'):
                    selector = values.get('selector') or values.get('output')
                    role = values.get('role')
                    if not role:
                        if selector == 'node':
                            role = 'node_verifier'
                        elif isinstance(selector, str) and selector.startswith('cc:'):
                            role = 'checker'
                        elif 'subjects' in values:
                            role = 'reviewer'
                        else:
                            role = values.get('decided_by') or 'host'
                    err = value.get('error') if isinstance(value.get('error'), dict) else {}
                    error_kind = values.get('error_kind') or err.get('code') or err.get('kind')
                    decided_by = values.get('decided_by') or (value.get('host_run') or {}).get('by')
                    is_reviewer = decided_by != 'host' and bool(
                        role in {'node_verifier', 'checker', 'reviewer'}
                        or 'subjects' in values
                        or selector == 'node'
                        or (isinstance(selector, str) and selector.startswith('cc:'))
                    )
                    emit(home, 'node.check', task_id, record_id=value.get('obs_id'),
                         node_id=values.get('node_id'), role=role, selector=selector,
                         outcome=values.get('outcome'), passed=values.get('passed'),
                         error_kind=error_kind, decided_by=decided_by,
                         duration_ms=values.get('duration_ms'),
                         session_id=values.get('session_id'),
                         is_reviewer=is_reviewer)
            elif obs_kind == 'capped_run':
                emit(home, 'capped.run', task_id, record_id=value.get('obs_id'),
                     attempt_id=(value.get('host_run') or {}).get('attempt_id'),
                     node_id=values.get('node_id'), outcome=values.get('outcome'),
                     kind=values.get('kind') or values.get('recipe'),
                     wall_s=values.get('wall_s', values.get('wall_seconds')),
                     passed=values.get('passed'))
            elif obs_kind == 'lab_report':
                verdict = values.get('verdict')
                valid = values.get('valid')
                outcome = values.get('outcome')
                if 'passed' in values:
                    passed = bool(values['passed'])
                else:
                    passed = bool(
                        valid is not False
                        and (verdict in {'pass', 'passed', 'accept', 'accepted', 'improved'}
                             or outcome in {'pass', 'passed', 'ok', 'accepted'})
                    )
                emit(home, 'lab.report', task_id, record_id=value.get('obs_id'),
                     node_id=values.get('node_id'), request_id=values.get('request_id'),
                     verdict=verdict, valid=valid, outcome=outcome, passed=passed,
                     improved=values.get('improved'), ratio=values.get('ratio'),
                     spark_s=values.get('spark_s', values.get('lease_s', values.get('eval_s'))),
                     wall_s=values.get('wall_s', values.get('wall_seconds')),
                     custody=bool(values.get('admission_id') or values.get('release_digest')
                                  or values.get('admitted_image') or values.get('custody')))
            elif obs_kind == 'operator_pause':
                emit(home, 'operator.pause', task_id, record_id=value.get('obs_id'),
                     action=values.get('action'), pause=values.get('pause'),
                     at=values.get('at', value.get('created')), by=values.get('by'),
                     reason=values.get('reason'))
            elif obs_kind == 'operator_halt':
                emit(home, 'operator.halt', task_id, record_id=value.get('obs_id'),
                     at=values.get('at', value.get('created')),
                     by=values.get('by') or (value.get('host_run') or {}).get('by'),
                     node_id=values.get('node_id'), key=values.get('key'),
                     reason=values.get('reason'))
            elif obs_kind == 'attempt_excused':
                emit(home, 'attempt.excused', task_id, record_id=value.get('obs_id'),
                     attempt_id=values.get('attempt_id'), node_id=values.get('node_id'),
                     kind=values.get('kind'), reason=values.get('reason'))
            elif obs_kind == 'reuse_decision':
                emit(home, 'reuse.decision', task_id, record_id=value.get('obs_id'),
                     action=values.get('action'), kind=values.get('kind'),
                     compat_key=values.get('compat_key'), node_id=values.get('node_id'),
                     source_task_id=values.get('source_task_id'),
                     source_record_id=values.get('source_record_id'))
    except Exception as exc:
        error(home, table, exc)


def _compute_metrics(events):
    ts_values = [float(e['ts']) for e in events if _is_number(e.get('ts'))]
    t0 = min(ts_values) if ts_values else None
    wall_span_s = (max(ts_values) - t0) if len(ts_values) >= 2 and t0 is not None else 0.0

    accepted_deliveries = set()
    accepted_improvements = set()
    spark_s = 0.0
    first_custody_ts = None
    first_inference_ts = None

    def _note_custody(ts):
        nonlocal first_custody_ts
        if _is_number(ts) and (first_custody_ts is None or float(ts) < first_custody_ts):
            first_custody_ts = float(ts)

    def _note_inference(ts):
        nonlocal first_inference_ts
        if _is_number(ts) and (first_inference_ts is None or float(ts) < first_inference_ts):
            first_inference_ts = float(ts)

    # Index evaluations and reviewer calls before reducing their related events.
    seen_reviewer_ids = set()
    evaluations = {}
    reviewer_by_role = {}
    reviewer_total = 0
    reviewer_passed = 0
    reviewer_failed = 0
    reviewer_errors = 0
    reviewer_duration_ms = 0.0

    def _tally_reviewer(e):
        nonlocal reviewer_total, reviewer_passed, reviewer_failed, reviewer_errors, reviewer_duration_ms
        reviewer_total += 1
        role = e.get('role') or 'reviewer'
        reviewer_by_role[role] = reviewer_by_role.get(role, 0) + 1
        outcome = e.get('outcome')
        passed = e.get('passed')
        error_kind = e.get('error_kind')
        if outcome == 'error' or bool(error_kind):
            reviewer_errors += 1
        elif passed is True or outcome in {'pass', 'ok'}:
            reviewer_passed += 1
        elif passed is False or outcome == 'fail':
            reviewer_failed += 1
        if _is_number(e.get('duration_ms')):
            reviewer_duration_ms += float(e['duration_ms'])

    for e in events:
        if e.get('event') == 'evaluation':
            observation_id = e.get('observation_id')
            if 'observation_id' not in e and isinstance(e.get('record_id'), str):
                # Older telemetry omitted the link. The A/B producer used paired record IDs.
                prefix, _, suffix = e['record_id'].rpartition(':')
                if prefix and suffix == 'evaluation':
                    observation_id = prefix + ':observation'
            if isinstance(observation_id, str) and observation_id:
                evaluations[e.get('task_id'), observation_id] = e
        elif e.get('event') == 'reviewer.call':
            if e.get('record_id'):
                seen_reviewer_ids.add(('record_id', e['record_id']))
            if e.get('session_id'):
                seen_reviewer_ids.add(('session_id', e['session_id']))
            if e.get('decided_by') != 'host':
                _tally_reviewer(e)

    actor_turns = 0
    scheduler_turns = 0
    total_tokens = 0
    excused_attempts = set()
    failed_lab_ids = set()
    pause_events = []
    reuse_counts = dict(receipts_reused=0, inflight_linked=0, stable_failures_skipped=0)

    for idx, e in enumerate(events):
        ev = e.get('event')
        task_id = e.get('task_id')
        ts = e.get('ts')

        if ev == 'agent.turn':
            actor_turns += 1
            total_tokens += _token_count(e.get('tokens'))
        elif ev == 'scheduler.turn':
            scheduler_turns += 1
            total_tokens += _token_count(e.get('tokens'))
        elif ev == 'reviewer.call':
            total_tokens += _token_count(e.get('tokens'))
        elif ev == 'node.check':
            selector = e.get('selector')
            role = e.get('role')
            is_rev = bool(
                e.get('is_reviewer')
                or role in {'node_verifier', 'checker', 'reviewer'}
                or selector == 'node'
                or (isinstance(selector, str) and selector.startswith('cc:'))
            )
            already = (
                (e.get('record_id') and ('record_id', e['record_id']) in seen_reviewer_ids)
                or (e.get('session_id') and ('session_id', e['session_id']) in seen_reviewer_ids)
            )
            if is_rev and not already and e.get('decided_by') != 'host':
                _tally_reviewer(e)
        elif ev == 'lab.report':
            _note_inference(ts)
            passed = e.get('passed')
            verdict = e.get('verdict')
            is_accepted = bool(passed is True or verdict in {'pass', 'passed', 'accept', 'accepted', 'improved'})
            req_or_rec = e.get('request_id') or e.get('record_id') or idx
            if is_accepted:
                key = (task_id, 'req', e['request_id']) if e.get('request_id') else (task_id, 'lab_report', req_or_rec)
                accepted_deliveries.add(key)
                _note_custody(ts)
                ratio = e.get('ratio')
                if e.get('improved') is True or verdict == 'improved' or (_is_number(ratio) and float(ratio) > 1.0):
                    accepted_improvements.add((task_id, req_or_rec))
            elif passed is False or e.get('valid') is False or verdict in {'fail', 'failed', 'invalid', 'error'}:
                failed_lab_ids.add(str(e.get('attempt_id') or req_or_rec))
            if _is_number(e.get('spark_s')) and float(e['spark_s']) > 0:
                spark_s += float(e['spark_s'])
            elif _is_number(e.get('wall_s')) and float(e['wall_s']) > 0:
                spark_s += float(e['wall_s'])
        elif ev in {'lab.custody', 'lab_custody'}:
            if e.get('accepted') is True or e.get('passed') is True or e.get('outcome') in {'ok', 'pass', 'accepted'}:
                key = (task_id, 'req', e['request_id']) if e.get('request_id') else (task_id, 'lab_custody', e.get('delivery_id') or e.get('record_id') or idx)
                accepted_deliveries.add(key)
                _note_custody(ts)
        elif ev in {'lab.result', 'ab.result'}:
            _note_inference(ts)
            if ev == 'ab.result':
                verified = ab_improved(e, evaluations.get((task_id, e.get('record_id')), {}))
            else:
                ratio = e.get('ratio')
                ok = (
                    e.get('gate') in {'pass', 'passed'}
                    or e.get('correctness') in {'pass', 'passed', 'ok'}
                    or e.get('execution_outcome') in {'ok', 'pass', 'passed'}
                )
                verified = ok and (e.get('improved') is True or (_is_number(ratio) and float(ratio) > 1.0))
            if verified:
                accepted_improvements.add((task_id, e.get('attempt_id') or e.get('record_id') or idx))
            if (e.get('execution_outcome') in {'error', 'failed', 'timeout', 'crash'}
                    or e.get('gate') == 'fail' or e.get('correctness') == 'fail'):
                failed_lab_ids.add(str(e.get('attempt_id') or e.get('record_id') or idx))
            if _is_number(e.get('spark_s')) and float(e['spark_s']) > 0:
                spark_s += float(e['spark_s'])
            elif _is_number(e.get('wall_s')) and float(e['wall_s']) > 0:
                spark_s += float(e['wall_s'])
        elif ev == 'capped.run':
            if e.get('outcome') in {'ok', 'pass', 'passed'} or e.get('passed') is True:
                _note_inference(ts)
            if _is_number(e.get('spark_s')) and float(e['spark_s']) > 0:
                spark_s += float(e['spark_s'])
        elif ev == 'decision':
            if e.get('action_type') == 'accept':
                ratio = e.get('ratio')
                if _is_number(ratio) and float(ratio) > 1.0:
                    accepted_improvements.add((task_id, e.get('rev') or idx))
        elif ev == 'job.transition':
            kind = e.get('kind')
            if _lab_kind(kind):
                if e.get('to') == 'succeeded':
                    _note_inference(ts)
                if e.get('to') == 'failed' and e.get('attempt_id'):
                    failed_lab_ids.add(str(e['attempt_id']))
                if e.get('to') in {'succeeded', 'failed', 'cancelled'} and _is_number(e.get('run_s')) and float(e['run_s']) > 0:
                    spark_s += float(e['run_s'])
        elif ev == 'attempt.excused':
            if e.get('attempt_id'):
                excused_attempts.add(str(e['attempt_id']))
        elif ev == 'operator.pause':
            pause_events.append((idx, e))
        elif ev == 'reuse.decision':
            action = e.get('action')
            if action == 'reuse_receipt':
                reuse_counts['receipts_reused'] += 1
            elif action == 'link_inflight':
                reuse_counts['inflight_linked'] += 1
            elif action == 'skip_stable_failure':
                reuse_counts['stable_failures_skipped'] += 1
        else:
            for field in ('spark_s', 'spark_lease_s', 'lease_s', 'eval_s'):
                if _is_number(e.get(field)) and float(e[field]) > 0:
                    spark_s += float(e[field])
                    break

    # Pair operator.pause pause -> resume timestamps cleanly.
    pause_events.sort(key=lambda pair: (
        float(pair[1]['at']) if _is_number(pair[1].get('at')) else (float(pair[1]['ts']) if _is_number(pair[1].get('ts')) else 0.0),
        pair[0],
    ))
    open_pauses = {}
    rescue_incidents = 0
    rescue_total_s = 0.0
    for idx, e in pause_events:
        action = e.get('action')
        at = float(e['at']) if _is_number(e.get('at')) else (float(e['ts']) if _is_number(e.get('ts')) else None)
        if action == 'pause':
            rescue_incidents += 1
            pid = e.get('record_id') or f'_pause_{idx}'
            if at is not None:
                open_pauses[pid] = at
        elif action == 'resume':
            ref = e.get('pause')
            start_ts = open_pauses.pop(ref, None) if ref and ref in open_pauses else (
                open_pauses.pop(next(iter(open_pauses))) if open_pauses else None
            )
            if start_ts is not None and at is not None:
                rescue_total_s += max(0.0, at - start_ts)
    open_pause_since = next(iter(open_pauses.values())) if open_pauses else None

    candidates_accepted = len(accepted_deliveries)
    verified_improvements = len(accepted_improvements)
    excused_count = sum(1 for aid in failed_lab_ids if aid in excused_attempts)
    failed_total = len(failed_lab_ids)

    return dict(
        candidates_accepted=candidates_accepted,
        candidates_per_factory_hour=(candidates_accepted / (wall_span_s / 3600.0)) if wall_span_s > 0 else None,
        verified_improvements=verified_improvements,
        verified_improvements_per_spark_hour=(verified_improvements / (spark_s / 3600.0)) if spark_s > 0 else None,
        time_to_first_custody_s=(max(0.0, first_custody_ts - t0) if (t0 is not None and first_custody_ts is not None) else None),
        time_to_first_inference_s=(max(0.0, first_inference_ts - t0) if (t0 is not None and first_inference_ts is not None) else None),
        reviewer_calls=dict(
            total=reviewer_total,
            by_role=reviewer_by_role,
            passed=reviewer_passed,
            failed=reviewer_failed,
            errors=reviewer_errors,
            duration_ms=reviewer_duration_ms,
        ),
        model_turns=dict(
            actor_turns=actor_turns,
            scheduler_turns=scheduler_turns,
            reviewer_calls=reviewer_total,
            total_turns=actor_turns + scheduler_turns + reviewer_total,
            total_tokens=total_tokens,
        ),
        failed_lab_attempts=dict(
            total=failed_total,
            excused=excused_count,
            unexcused=failed_total - excused_count,
        ),
        operator_rescue=dict(
            incidents=rescue_incidents,
            total_s=rescue_total_s,
            open_pause_since=open_pause_since,
        ),
        reuse=reuse_counts,
    )


def summary(events):
    groups = {}
    for e in events:
        if e['event'] == 'cc.call':
            groups.setdefault(e['capability'], []).append(e)
    capabilities = []
    for name, rows in sorted(groups.items()):
        durations = sorted(r['duration_ms'] for r in rows)
        percentile = lambda p: durations[max(0, math.ceil(len(rows) * p) - 1)]
        capabilities.append(dict(capability=name, calls=len(rows), p50_ms=percentile(.5), p95_ms=percentile(.95),
                                 max_ms=max(durations), mean_out_bytes=sum(r['out_bytes'] for r in rows)/len(rows),
                                 errors=sum(r['outcome'] != 'ok' for r in rows)))
    turns = [e for e in events if e['event'] == 'agent.turn']
    jobs = [e for e in events if e['event'] == 'job.transition']
    times = [(f"CC {name}", sum(e['duration_ms'] for e in rows)/1000) for name, rows in groups.items()]
    times += [(f"turn {e['task_id']}/{e['turn']}", e['duration_ms']/1000) for e in turns]
    times += [(f"job {e['attempt_id']}", e['run_s']) for e in jobs if e.get('run_s') is not None]
    return dict(capabilities=capabilities, turns=turns, jobs=jobs,
                where_time_went=[dict(label=n, seconds=s) for n, s in sorted(times, key=lambda x: -x[1])[:3]],
                metrics=_compute_metrics(events))


def show(home=None, task_id=None, since=None, as_json=False):
    result = summary(read_events(home, task_id, since))
    if as_json:
        print(json.dumps(result, indent=2))
        return
    print('Capability | calls | p50/p95/max ms | mean out bytes | errors')
    for r in result['capabilities']:
        print(f"{r['capability']} | {r['calls']} | {r['p50_ms']:.1f}/{r['p95_ms']:.1f}/{r['max_ms']:.1f} | {r['mean_out_bytes']:.1f} | {r['errors']}")
    print('Task / turn | duration ms | tool calls | tokens')
    for r in result['turns']:
        print(f"{r['task_id']}/{r['turn']} | {r['duration_ms']:.1f} | {r['tool_calls']} | {r['tokens']}")
    print('Job | transition | queue wait s | run s')
    for r in result['jobs']:
        print(f"{r['attempt_id']} | {r['from']} → {r['to']} | {r['queue_wait_s']} | {r['run_s']}")
    for r in result['where_time_went']:
        print(f"Where time went: {r['label']} {r['seconds']:.2f} s (overlapping spans)")
    m = result['metrics']
    rate = f"{m['candidates_per_factory_hour']:.2f}/hr" if m['candidates_per_factory_hour'] is not None else 'n/a'
    turns_m = m['model_turns']
    lab_m = m['failed_lab_attempts']
    rescue_m = m['operator_rescue']
    reuse_m = m['reuse']
    print(
        f"KPI: accepted={m['candidates_accepted']} ({rate})"
        f" | improvements={m['verified_improvements']}"
        f" | turns={turns_m['total_turns']} (actor={turns_m['actor_turns']}, sched={turns_m['scheduler_turns']}, rev={turns_m['reviewer_calls']})"
        f" | failed_lab={lab_m['unexcused']}/{lab_m['total']}"
        f" | rescue={rescue_m['incidents']} ({rescue_m['total_s']:.1f}s)"
        f" | reuse=r{reuse_m['receipts_reused']}/i{reuse_m['inflight_linked']}/s{reuse_m['stable_failures_skipped']}"
    )


def set_turn_env(home=None, task_id=None):
    """Refresh inherited MCP environments from the controller's durable turn reservation."""
    try:
        task_id = task_id or os.environ.get('FACTORY_TASK_ID', '')
        if not task_id or Path(task_id).name != task_id:
            return
        path = home_path(home) / 'sessions' / (task_id + '.state.json')
        if path.is_file():
            os.environ['FACTORY_TURN'] = str(json.loads(path.read_text())['turns'])
    except Exception as exc:
        error(home, 'turn.context', exc)
