"""Verify upstream reports and derive conservative, purpose-specific feedback.

Control evidence travels as an ordinary SHA-256 attachment. Existing report and
package schemas remain unchanged, including the ifbench command-adapter seam.
"""
from __future__ import annotations

from collections import defaultdict
import json
import math
import re
from statistics import median

from ..lab_manager import admission_problems, report_problems
from ..lab_screening import decode_screen_enabled
from .history import HistoryStore, canonical, compatibility_problems, digest, record_ingest
from .interfaces import ControlError, identifier

EVIDENCE_FILE = 'control-evidence.json'
FAILURES = {'none', 'build_failed', 'smoke_failed', 'test_failed', 'contaminated', 'infra_failed'}


def evidence_plan_digest(plan: dict) -> str:
    """Hash policy separately from context; evidence binds execution ids itself."""
    return digest({key: value for key, value in plan.items() if key not in {'context', 'plan_sha256'}})


def _number(value) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def telemetry_problems(telemetry: dict, expected: dict) -> list[str]:
    if not isinstance(telemetry, dict):
        return ['telemetry: expected object']
    found = []
    for name in expected:
        if name not in telemetry:
            found.append(f'telemetry/{name}: missing explicit status')
    for name, entry in telemetry.items():
        try:
            identifier(name, 'telemetry metric')
        except ControlError as exc:
            found.append(str(exc))
            continue
        if not isinstance(entry, dict) or entry.get('status') not in ('ok', 'unavailable', 'not_applicable'):
            found.append(f'telemetry/{name}: expected ok, unavailable or not_applicable')
            continue
        if 'value' not in entry:
            found.append(f'telemetry/{name}: value must be explicit')
        elif entry['status'] == 'ok':
            if entry['value'] is None:
                found.append(f'telemetry/{name}: ok requires a non-null value')
            try:
                canonical(entry['value'])
            except (ValueError, TypeError):
                found.append(f'telemetry/{name}: value is not finite JSON')
        elif entry['value'] is not None or not isinstance(entry.get('reason'), str) or not entry['reason'].strip():
            found.append(f'telemetry/{name}: unavailable/not_applicable requires null and a reason')
        if expected.get(name, {}).get('status') == 'unavailable' and entry['status'] != 'unavailable':
            found.append(f'telemetry/{name}: uninstrumented T3 must remain unavailable')
    return found


def _metric_key(row: dict) -> str:
    # Test and arm are part of a measurement cell: pooling either can hide a
    # failed required test behind a different, faster result.
    return '/'.join((row['metric'], row.get('request', 'all'), row['test_id'], row['arm']))


def _candidate_arms(package: dict) -> set[str]:
    return {arm['id'] for arm in package['contract']['document']['arms']
            if arm['role'] in {'candidate', 'combined'}} & set(package['lab_task']['arms'])


def _measurements(report: dict, package: dict, *, candidates_only=True) -> list[dict]:
    arms = _candidate_arms(package)
    profile_tests = {test for run in package['lab_task'].get('extensions', {}).get('factory.lab-control', {}).get('passes', [])
                     if run['profiled'] for test in run['test_ids']}
    return [row for row in report.get('results', []) if row['test_id'] not in profile_tests
            and (not candidates_only or row['arm'] in arms)]


def _aggregate(rows: list[dict]) -> dict[str, float]:
    values = defaultdict(list)
    for row in rows:
        samples = row.get('samples', [row.get('value')])
        if not samples or not all(_number(value) for value in samples):
            raise ValueError('measurement samples must be finite numbers')
        values[_metric_key(row)].extend(samples)
    aggregated = {key: median(samples) for key, samples in values.items()}
    if not all(_number(value) for value in aggregated.values()):
        raise ValueError('measurement aggregation must remain finite')
    return aggregated


def _complete_coverage(report: dict, package: dict) -> list[str]:
    """Check metric coverage and the sealed raw-repeat minimum for every arm and request."""
    found = []
    samples = defaultdict(lambda: defaultdict(int))
    for row in report['results']:
        samples[(row['test_id'], row['arm'], row['metric'])][row.get('request')] += len(row.get('samples', []))
    raw_complete = report['outcome'] == 'completed' and package['lab_task'].get('deliverables', {}).get('raw_samples')
    protocol_repeats = package['contract']['document']['measurement']['protocol']['repeats']
    skipped = {row['test_id'] for row in report['not_run']}
    for test in package['lab_task']['tests']:
        if test['id'] in skipped:
            continue
        repeats = max(protocol_repeats, test.get('repeats', 1), test.get('compare', {}).get('rounds', 1))
        for arm in test['arms']:
            if 'check' in test and not any(
                    row['test_id'] == test['id'] and row['check'] == test['check']
                    and (row.get('arm') == arm or ('arm' not in row and len(test['arms']) == 1))
                    for row in report['checks']):
                found.append(f'checks/{test["id"]}/{arm}: missing arm verdict')
            for metric in test.get('measure', []):
                counts = samples[(test['id'], arm, metric)]
                for request in test.get('requests') or counts.keys() or [None]:
                    cell = f'results/{test["id"]}/{arm}/{metric}/{request}'
                    if request not in counts:
                        found.append(f'{cell}: missing cell')
                    elif raw_complete and counts[request] < repeats:
                        found.append(f'{cell}: found {counts[request]} raw samples for {repeats} required repeats')
    return found


def _threshold_failures(values: dict[str, float], thresholds: dict, *, require_all: bool = False) -> list[str]:
    failed = []
    for metric, threshold in thresholds.items():
        selected = [value for key, value in values.items() if key.split('/')[0] == metric]
        if require_all and any(bound in threshold for bound in ('min', 'max')) and not selected:
            failed.append(f'{metric}: no result for frozen threshold')
        for value in selected:
            if ('min' in threshold and value < threshold['min']) or ('max' in threshold and value > threshold['max']):
                failed.append(f'{metric}: measured {value} violates frozen threshold')
    return failed


def baseline_subject_problems(lab_task: dict, baseline: dict, subjects: dict | None = None) -> list[str]:
    """The baseline arm must execute the engine recorded by the pinned baseline."""
    found = []
    subjects = subjects if subjects is not None else lab_task['subjects']
    arms = {test['compare']['base'] for test in lab_task['tests'] if test.get('compare')}
    engine = baseline['engine']
    for arm in arms:
        subject = subjects[lab_task['arms'][arm]['subject']]
        identity = subject.get('identity', {})
        if subject['kind'] == 'source':
            matches = (identity.get('head_tree') == engine.get('source_head_tree')
                       and identity.get('base_commit') == engine.get('source_base_commit')
                       and bool(identity.get('head_tree')))
            bundle = engine.get('source_bundle_sha256')
            if bundle:
                payload = subject.get('payload')
                matches = matches and (payload.get('sha256') == bundle if payload is not None
                                       else identity.get('artifact_id') == 'lab-source:' + bundle[:32])
        elif subject['kind'] == 'native_build':
            matches = (identity.get('executable_sha256') == engine.get('executable_sha256')
                       and bool(identity.get('executable_sha256')))
        elif subject['kind'] == 'container_image':
            supplied = identity.get('manifest_digest') or identity.get('digest') or identity.get('id')
            expected = engine.get('image_manifest_digest')
            matches = (isinstance(supplied, str) and isinstance(expected, str)
                       and supplied.removeprefix('sha256:') == expected.removeprefix('sha256:'))
        else:
            matches = False
        if not matches:
            found.append(f'baseline/subject/{arm}: immutable engine identity differs from pinned baseline')
    return found


def paired_deltas(report: dict, package: dict, evidence: dict, baseline: dict) -> tuple[dict, list[str]]:
    """No historical A/B claim: require distinct executions in this request.

The agent supplies ordered execution ids and sample cells. Those must bind the
baseline release and match the report's raw samples exactly. A legacy adapter
that repeats a single summary into all arms cannot satisfy this protocol.
"""
    rows = evidence.get('paired_samples')
    if not isinstance(rows, list) or not rows:
        return {}, ['paired_samples: acceptance requires paired raw evidence']
    grouped = defaultdict(list)
    found, execution_ids = [], set()
    tests = {test['id']: test for test in package['lab_task']['tests']}
    scored = {test for run in package['lab_task']['extensions']['factory.lab-control']['passes']
              if not run['profiled'] for test in run['test_ids']}
    for row in rows:
        if not isinstance(row, dict):
            found.append('paired_samples: expected object rows')
            continue
        if any(not isinstance(row.get(key), str) for key in ('test_id', 'metric', 'base_arm', 'candidate_arm')):
            found.append('paired_samples: test, metric and arm ids must be strings')
            continue
        if row.get('request') is not None and not isinstance(row['request'], str):
            found.append('paired_samples: request must be a string when present')
            continue
        test = tests.get(row.get('test_id'), {})
        compare = test.get('compare', {})
        if (row.get('test_id') not in scored or row.get('metric') not in test.get('measure', [])
                or row.get('base_arm') != compare.get('base') or row.get('candidate_arm') != compare.get('candidate')
                or not compare):
            found.append('paired_samples: does not identify a scored comparison test')
            continue
        if (row.get('baseline_version_id') != baseline['version_id']
                or row.get('base_release_digest') != baseline['release_digest']):
            found.append('paired_samples: baseline identity differs from pinned baseline')
        if row.get('profiled') is not False:
            found.append('paired_samples: profiled samples cannot be scored')
        if row.get('order') not in ('AB', 'BA') or type(row.get('repeat')) is not int or row['repeat'] < 0:
            found.append('paired_samples: repeat and AB/BA order are required')
            continue
        if test.get('requests') and row.get('request') not in test['requests']:
            found.append('paired_samples: request differs from scored test')
            continue
        if not _number(row.get('base')) or not _number(row.get('candidate')) or min(row.get('base', 0), row.get('candidate', 0)) <= 0:
            found.append('paired_samples: speed values must be positive finite numbers')
            continue
        for field in ('base_execution_id', 'candidate_execution_id'):
            identity = row.get(field)
            cell = (row['test_id'], row['metric'], row.get('request'), identity)
            if not isinstance(identity, str) or not identity or cell in execution_ids:
                found.append('paired_samples: each sample needs its own distinct execution id')
            if isinstance(identity, str):
                execution_ids.add(cell)
        key = (row['test_id'], row['metric'], row.get('request'))
        grouped[key].append(row)
    contract_repeats = package['contract']['document']['measurement'].get('protocol', {}).get('repeats', 2)
    order = package['contract']['document']['measurement'].get('protocol', {}).get('order', 'ABBA')
    if order not in {'AB', 'ABBA'}:
        found.append('paired_samples: the frozen protocol must specify paired AB or ABBA order')
    deltas = {}
    for test in tests.values():
        if not test.get('compare') or test['id'] not in scored:
            continue
        repeats = max(2, contract_repeats, test.get('repeats', 1), test['compare'].get('rounds', 1))
        for metric in test.get('measure', []):
            for request in test.get('requests') or [None]:
                group = sorted(grouped.get((test['id'], metric, request), []), key=lambda row: row['repeat'])
                if len(group) < repeats or len({row['repeat'] for row in group}) != len(group):
                    found.append(f'paired_samples/{test["id"]}/{metric}: insufficient distinct repeats ({repeats} required)')
                    continue
                if any(row['order'] != ('AB' if order == 'AB' or index % 2 == 0 else 'BA') for index, row in enumerate(group)):
                    found.append('paired_samples: scored execution order differs from frozen AB/ABBA protocol')
                for side, arm in (('base', test['compare']['base']), ('candidate', test['compare']['candidate'])):
                    samples = [value for row in report['results'] if row['test_id'] == test['id'] and row['arm'] == arm
                               and row['metric'] == metric and (request is None or row.get('request') == request)
                               for value in row.get('samples', [])]
                    if samples != [row[side] for row in group]:
                        found.append(f'paired_samples/{test["id"]}/{metric}/{side}: differs from raw report samples')
                better = package['contract']['document']['measurement']['metrics'][metric].get('better')
                if better not in {'lower', 'higher'}:
                    found.append(f'paired_samples/{metric}: contract must define higher/lower direction')
                    continue
                ratios = [(row['base'] / row['candidate'] if better == 'lower' else row['candidate'] / row['base']) for row in group]
                summary = dict(base=median([row['base'] for row in group]),
                               candidate=median([row['candidate'] for row in group]),
                               speedup=median(ratios))
                if not all(_number(value) for value in summary.values()):
                    found.append(f'paired_samples/{test["id"]}/{metric}: derived values must remain finite')
                    continue
                key = '/'.join((metric, request or 'all', test['id'], test['compare']['candidate']))
                deltas[key] = dict(summary, pairs=len(group))
    if not deltas:
        found.append('paired_samples: no usable scored comparison')
    return deltas, found


def reported_candidate_image(report):
    admission = report.get('admission')
    image = admission.get('image') if isinstance(admission, dict) else None
    if isinstance(image, dict):
        identity = image.get('manifest_digest') or image.get('local_id')
        if identity:
            return identity
    builds = report.get('builds')
    candidate = builds.get('candidate') if isinstance(builds, dict) else None
    return candidate.get('image_id') if isinstance(candidate, dict) else None


class ReportVerifier:
    def __init__(self, history: HistoryStore):
        self.history = history
        self.last_problems: list[str] = []

    def verify(self, manager, task_id: str, request_id: str, *, version_id: str,
               request, plan: dict | None = None, expected_image_digest=None) -> dict:
        """Ingest through LabManager, validate control evidence, persist feedback."""
        if (expected_image_digest is not None
                and (not isinstance(expected_image_digest, str)
                     or not re.fullmatch(r'sha256:[0-9a-f]{64}', expected_image_digest))):
            raise ValueError('expected_image_digest must be an immutable SHA-256 image digest')
        request = request.to_dict() if hasattr(request, 'to_dict') else request
        lineage = self.history.get_version(version_id)
        package = manager.mailbox.package(request_id)
        spark = package['lab_task'].get('extensions', {}).get('spark.agent-v1')
        if spark is not None:
            from jiuwenswarm.lab_agent.factory_bridge import native_request_from_package
            from jiuwenswarm.lab_agent.muk_receiver import collect_spark_report, verified_spark_receipt
            ingested, message = collect_spark_report(manager, task_id, request_id, spark['budgets']['evidence_bytes'])
            if ingested.get('valid'):
                native = native_request_from_package(package, request_id, request['idem_key'])
                try:
                    verified_spark_receipt(manager, task_id, native, ingested, message)
                except (ValueError, KeyError, TypeError) as exc:
                    ingested = dict(ingested, valid=False, problems=[f'Spark evidence: {exc}'])
        else:
            ingested = manager.report(task_id, request_id)
        if ingested.get('report') is None:
            raise ValueError('REPORT_PENDING: no report is available')
        # report() authenticated the sealed package while ingesting its attachments.
        raw_message = json.loads(manager.store.artifact_bytes(task_id, request_id + ':report.json'))
        report = raw_message['body']
        sealed_plan = package['lab_task'].get('extensions', {}).get('factory.lab-control', {})
        found = list(ingested.get('problems', []))
        found += report_problems(report, package)
        found += admission_problems(report, package, request_id)
        builds = report.get('builds', {})
        engine = package.get('release', {}).get('document', {}).get('engine') or {}
        sealed_images = {engine.get(section, {}).get('digest') for section in ('manifest', 'config')}
        sealed_images.discard(None)
        candidate_subjects = {package['lab_task']['arms'][arm]['subject'] for arm in _candidate_arms(package)}
        if isinstance(builds, dict):
            for name, build in builds.items():
                if (isinstance(build, dict) and 'image_id' in build
                        and (not isinstance(build['image_id'], str)
                             or not re.fullmatch(r'sha256:[0-9a-f]{64}', build['image_id']))):
                    found.append(f'builds/{name}/image_id: expected an immutable SHA-256 image digest')
                elif (isinstance(build, dict) and build.get('image_id') and name in candidate_subjects
                      and sealed_images and build['image_id'] not in sealed_images):
                    found.append(f'builds/{name}/image_id: differs from the sealed engine image identities')
        reported_image = reported_candidate_image(report)
        if expected_image_digest is not None and ingested.get('valid') and reported_image != expected_image_digest:
            found.append('image identity: differs from the image already recorded for this immutable version')
        if plan is not None and plan != sealed_plan:
            found.append('plan: supplied plan differs from sealed package')
        plan = sealed_plan
        screening = decode_screen_enabled(package['contract']['document'])
        if screening and (request['purpose'] != 'fast_screening' or request.get('baseline_ref')):
            found.append('decode screen requires its live stock arm and fast_screening purpose')
        if plan.get('plan_sha256') != evidence_plan_digest(plan):
            found.append('plan/plan_sha256: differs from canonical sealed policy')
        frozen = package['contract']['document'].get('extensions', {}).get('factory.lab-control', {})
        if plan.get('thresholds') != frozen.get('thresholds', {}):
            found.append('plan/thresholds: differs from frozen contract')
        if request['purpose'] == 'acceptance_validation' and frozen.get('thresholds_frozen') is not True:
            found.append('plan/thresholds: acceptance thresholds are not frozen')
        if plan.get('purpose') != request['purpose']:
            found.append('plan/purpose: differs from request')
        if (lineage['team_id'] != request['team_id']
                or lineage['contract_sha256'] != package['contract']['sha256']
                or lineage['release_digest'] != package.get('release', {}).get('digest')):
            found.append('lineage: team, contract or release differs from request/package')
        evidence, artifact_refs = {}, []
        if ingested.get('valid'):
            files = ingested['report']['files']
            record_ingest(self.history, manager, task_id, version_id, files)
            # History is version-wide; feedback and GC must only acknowledge
            # artifacts actually attached to this request, including its IDs.
            artifact_refs = [dict(row, ingest_ack=self.history.can_evict_evidence(version_id, row['sha256']))
                             for row in files]
            control = next((row for row in files if row['name'] == EVIDENCE_FILE), None)
            if control is None:
                found.append('control-evidence.json: missing verified attachment')
            else:
                try:
                    evidence = json.loads(manager.store.artifact_bytes(task_id, control['artifact_id']))
                    if not isinstance(evidence, dict):
                        raise ValueError('expected object')
                except (ValueError, UnicodeError):
                    evidence = {}
                    found.append('control-evidence.json: invalid JSON object')
        for key, expected in dict(schema='factory.lab-control-evidence/1', version_id=version_id,
                                  target_id=lineage['target_id'], proposal_id=request['proposal_id'],
                                  plan_sha256=evidence_plan_digest(plan)).items():
            if evidence.get(key) != expected:
                found.append(f'control-evidence/{key}: differs from sealed execution')
        context = plan.get('context')
        run_id = context.get('run_id') if isinstance(context, dict) else None
        if not isinstance(run_id, str) or not run_id or evidence.get('run_id') != run_id:
            found.append('control-evidence/run_id: differs from the sealed request execution')
        context = context if isinstance(context, dict) else {}
        for key, expected in dict(version_id=version_id, target_id=lineage['target_id'],
                                  proposal_id=request['proposal_id']).items():
            if context.get(key) != expected:
                found.append(f'context/{key}: differs from the selected history and request')
        telemetry = evidence.get('telemetry')
        found += telemetry_problems(telemetry, plan.get('expected_telemetry', {}))
        failure = evidence.get('failure_class')
        if not isinstance(failure, str) or failure not in FAILURES:
            found.append('failure_class: unknown class')
            failure = 'none'
        readiness = evidence.get('readiness')
        if readiness not in ('ready', 'degraded'):
            found.append('readiness: expected ready or degraded')
            readiness = 'degraded'
        if not found:
            found += _complete_coverage(report, package)
        measurements = _measurements(report, package) if not found else []
        values = {}
        if not found:
            try:
                values = _aggregate(measurements)
            except ValueError as exc:
                found.append(str(exc))
        # Source-only releases learn an image from verified evidence. Serialize competing
        # first receipts before publishing any valid feedback or reusable measurements.
        if not found and ingested.get('valid'):
            try:
                if reported_image is not None:
                    self.history.record_image(version_id, reported_image)
                elif self.history.get_image(version_id) is not None:
                    found.append('image identity: missing the image already recorded for this immutable version')
            except ValueError as exc:
                found.append(str(exc))
        deltas, comparison = {}, 'none'
        compare_problems = []
        baseline = None
        if not found and request.get('baseline_ref'):
            try:
                pinned_version = context.get('baseline_version_id')
                if not isinstance(pinned_version, str) or not pinned_version:
                    raise ValueError('baseline: sealed context must pin its immutable version')
                baseline = self.history.get_version(pinned_version)
                if baseline['release_digest'] != context.get('baseline_release_digest'):
                    raise ValueError('baseline: sealed release digest differs from pinned history')
                compare_problems += compatibility_problems(lineage, baseline,
                                                          paired=request['purpose'] == 'acceptance_validation')
            except (KeyError, ValueError) as exc:
                compare_problems.append(str(exc))
        if not found and not compare_problems and baseline:
            if request['purpose'] == 'acceptance_validation':
                deltas, compare_problems = paired_deltas(report, package, evidence, baseline)
                compare_problems += baseline_subject_problems(package['lab_task'], baseline, package['subjects'])
                comparison = 'paired_ab' if not compare_problems else 'none'
            elif request['purpose'] == 'fast_screening':
                historical = _aggregate(self.history.get_measurements(baseline['version_id']))
                if not historical:
                    compare_problems.append('baseline: no verified historical measurements')
                else:
                    for key in sorted(set(values) - set(historical)):
                        compare_problems.append(f'baseline/{key}: no historical measurement for requested cell')
                    for key, value in values.items():
                        if key in historical:
                            change = value - historical[key]
                            if not _number(change):
                                compare_problems.append(f'baseline/{key}: derived delta must remain finite')
                            else:
                                deltas[key] = dict(base=historical[key], candidate=value, delta=change)
                    if not deltas:
                        compare_problems.append('baseline: no matching historical metric cells')
                    elif not compare_problems:
                        comparison = 'historical'
        purpose = request['purpose']
        threshold_failures = (_threshold_failures(values, plan.get('thresholds', {}),
                                                 require_all=purpose == 'acceptance_validation')
                              if not found and purpose != 'diagnostic_profiling' else [])
        if comparison == 'paired_ab':
            for metric, limits in plan.get('thresholds', {}).items():
                if 'min_speedup' in limits and not any(key.split('/')[0] == metric for key in deltas):
                    threshold_failures.append(f'{metric}: no paired measurement for frozen speedup threshold')
            for key, row in deltas.items():
                lower = plan.get('thresholds', {}).get(key.split('/')[0], {}).get('min_speedup')
                if lower is not None and row['speedup'] < lower:
                    threshold_failures.append(f'{key}: speedup is below frozen minimum {lower}')
        smoke = set(plan.get('smoke_gate', {}).get('tests', []))
        checks = report.get('checks', [])
        failed_checks = [row for row in checks if isinstance(row, dict) and row.get('verdict') == 'fail'] if isinstance(checks, list) else []
        if failure == 'none' and failed_checks:
            failure = 'smoke_failed' if any(row['test_id'] in smoke for row in failed_checks) else 'test_failed'
        if failure == 'none' and (threshold_failures or report.get('outcome') == 'failed'):
            failure = 'test_failed'
        if found or compare_problems or failure == 'contaminated':
            verdict = 'inconclusive'
        elif failure != 'none':
            verdict = 'fail'
        elif report['outcome'] != 'completed' or report['not_run'] or any(row['verdict'] != 'pass' for row in report['checks']):
            verdict = 'inconclusive'
        elif purpose == 'diagnostic_profiling':
            verdict = 'diagnostic_only'
        elif purpose == 'fast_screening':
            # The Manager independently replayed the three-arm token traces at ingestion.
            passed = (ingested['report']['verdict'] == 'screening_pass' if screening else comparison == 'historical')
            verdict = 'screening_pass' if passed else 'inconclusive'
        else:
            verdict = 'pass' if comparison == 'paired_ab' else 'inconclusive'
        if not found and failure == 'infra_failed':
            readiness = 'quarantined'
        elif found:
            readiness = 'degraded'
            failure = 'none'  # untrusted evidence cannot quarantine a machine
        feedback = dict(schema='factory.lab-feedback/1', version_id=version_id,
                        team_id=lineage['team_id'], target_id=lineage['target_id'], proposal_id=request['proposal_id'],
                        purpose=purpose, report_validity='invalid' if found else 'valid',
                        machine_readiness=readiness, acceptance_verdict=verdict, failure_class=failure,
                        comparison_mode=comparison, baseline_deltas=deltas,
                        telemetry=telemetry if not telemetry_problems(telemetry, {}) else {}, artifact_refs=artifact_refs)
        self.last_problems = list(dict.fromkeys(found + compare_problems + threshold_failures))
        reusable = (not screening and not found and report.get('outcome') == 'completed' and failure == 'none'
                    and all(row['verdict'] == 'pass' for row in report.get('checks', [])))
        self.history.put_feedback(version_id, request['proposal_id'], feedback,
                                  measurements if reusable else [], request_id=request_id)
        return feedback
