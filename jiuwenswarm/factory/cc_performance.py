"""Ground advisory capsule selection in the frozen benchmark and retained LabManager evidence."""
from __future__ import annotations

import json
from math import isfinite
from statistics import median


def declarations(catalog):
    """Expose what the capsule declares without granting runtime applicability."""
    output = {}
    for cc, entry in catalog.items():
        component = entry.get('component') or {}
        detail = {'atlas_kind': entry.get('atlas_kind'), **{
            key: component.get(key) for key in ('acceptance_type', 'modifies_region', 'base_commit', 'supported_host',
                                                'activation_env', 'engagement_checks')
        }}
        detail = {key: value for key, value in detail.items() if value}
        if detail:
            output[cc] = detail
    return output


def _reports(host, task_id):
    rows = host._db.execute('SELECT obs_id, "values" FROM observations WHERE task_id=? AND kind=? '
                            'ORDER BY created DESC, rowid DESC LIMIT 10', (task_id, 'lab_report'))
    for obs_id, values in rows:
        try:
            yield obs_id, json.loads(values)
        except (TypeError, ValueError, RecursionError):
            yield obs_id, None


def _named_rows(rows, *keys):
    return isinstance(rows, list) and all(isinstance(row, dict)
        and all(isinstance(row.get(key), str) and row[key] for key in keys)
        and all(row.get(key) is None or isinstance(row[key], str) for key in ('request', 'arm'))
        for row in rows)


def _metric_row(rows, arm, test, request, repeats):
    selected = [row for row in rows if (row['arm'], row['test_id'], row.get('request')) == (arm, test, request)]
    if len(selected) != 1:
        return None
    row, = selected
    samples = row.get('samples')
    if samples is None and repeats <= 1 and row.get('statistic') in (None, 'single'):
        samples = [row.get('value')]
    if not isinstance(samples, list) or len(samples) < repeats:
        return None
    try:
        if all(type(sample) in (int, float) and isfinite(sample) for sample in samples):
            value = median(samples)
            if isfinite(value):
                return dict(median=value, samples=len(samples))
    except OverflowError:
        pass
    return None


def _checks(report, arm, role, checks):
    needed = [check['id'] for check in checks if arm in check['applies_to'] or role in check['applies_to']]
    pending = []
    for key in needed:
        verdicts = {row['verdict'] for row in report['checks'] if row.get('arm') == arm and row['check'] == key}
        if verdicts != {'pass'}:
            pending.append(key)
    return needed, pending


def _comparisons(report, arms, metric, requests, correctness, repeats):
    primary = [row for row in report['results'] if row['metric'] == metric['id'] and row['unit'] == metric['unit']]
    pairs = []
    for arm, spec in arms.items():
        control = spec.get('from')
        if spec['role'] not in ('candidate', 'combined'):
            continue
        for test, request in dict.fromkeys((row['test_id'], row.get('request')) for row in primary if row['arm'] == arm):
            pair = dict(arm=arm, baseline=control, test=test, request=request)
            if requests and request not in requests:
                pair.update(status='unresolved_workload')
            elif control == arm or arms.get(control, {}).get('role') not in ('baseline', 'candidate', 'combined'):
                pair.update(status='unresolved_control')
            else:
                left, right = (_metric_row(primary, key, test, request, repeats) for key in (control, arm))
                _, control_gaps = _checks(report, control, arms[control]['role'], correctness)
                needed, treatment_gaps = _checks(report, arm, spec['role'], correctness)
                missing = {key: gaps for key, gaps in ((control, control_gaps), (arm, treatment_gaps)) if gaps}
                if left is None or right is None or left['samples'] != right['samples']:
                    pair.update(status='unresolved_pair')
                elif not needed:
                    pair.update(status='unresolved_checks', reason='No check is declared for the treatment arm')
                elif missing:
                    pair.update(status='unresolved_checks', missing_checks=missing)
                else:
                    pair.update(status='checked_pair', baseline_measurement=left, candidate_measurement=right)
            pairs.append(pair)
            if len(pairs) == 8:
                return pairs
    return pairs


def _baseline_signals(report, arms, metrics, requests):
    signals = []
    for row in report['results']:
        arm, name, request = row['arm'], row['metric'], row.get('request')
        metric = metrics.get(name, {})
        if (arms.get(arm, {}).get('role') == 'baseline' and row['unit'] == metric.get('unit')
                and (not requests or request in requests)):
            sample = _metric_row([item for item in report['results'] if item['metric'] == name], arm,
                                 row['test_id'], request, 1)
            if sample is not None:
                signals.append(dict(arm=arm, test=row['test_id'], request=request, metric=name, unit=row['unit'],
                                    measurement=sample))
        if len(signals) == 8:
            break
    return signals


def context(host, task_id, contract):
    """Provide measurement facts and gaps, leaving the choice and hypothesis to the scheduler."""
    if contract.get('schema') != 'factory.contract/2' or not contract.get('measurement'):
        return None
    from .contract_v2 import file_sha256

    measurement = contract['measurement']
    metric = dict(id=measurement['primary'], **{key: value
                   for key, value in measurement['metrics'][measurement['primary']].items()
                   if key in ('unit', 'better', 'how')})
    target, workload = contract['target'], contract['workload']
    requests = {request['id']: dict(request.get('expect') or {}) for request in workload['requests']}
    arms = {arm['id']: {key: arm[key] for key in ('role', 'from') if key in arm} for arm in contract['arms']}
    correctness = contract['correctness']['checks']
    protocol = measurement.get('protocol', {})
    digest = file_sha256(contract.path)
    reports = []
    for obs_id, report in _reports(host, task_id):
        malformed = not isinstance(report, dict)
        report = report if not malformed else {}
        setup = report.get('setup')
        profile = setup.get('profile') if isinstance(setup, dict) else None
        profile = profile if isinstance(profile, str) else None
        header = dict(id=obs_id, profile=profile, **{key: report[key] for key in (
            'release_digest', 'admitted_executable_sha256', 'admitted_launch_digest')
            if isinstance(report.get(key), str)})
        if malformed:
            header['status'] = 'malformed_report'
        elif report.get('valid') is not True or report.get('contract_sha256') != digest:
            header['status'] = 'unmatched_contract_or_invalid'
        elif profile != target['profile'] or setup.get('deviations'):
            header['status'] = 'unmatched_setup'
        elif report.get('outcome') != 'completed' or report.get('verdict') != 'pass':
            header['status'] = 'incomplete_or_failed'
        elif (not _named_rows(report.get('results'), 'arm', 'test_id', 'metric', 'unit')
              or not _named_rows(report.get('checks'), 'check', 'verdict')):
            header['status'] = 'malformed_report'
        else:
            pairs = _comparisons(report, arms, metric, requests, correctness, protocol.get('repeats', 1))
            header.update(status='checked_pair' if any(pair['status'] == 'checked_pair' for pair in pairs)
                          else 'needs_target_evidence', comparisons=pairs,
                          baseline_signals=_baseline_signals(report, arms, measurement['metrics'], requests))
        reports.append(header)
        if len(reports) == 5:
            break
    return dict(primary_kpi=metric, target=target, engine=contract['subject']['engine'],
                model=contract['subject'].get('model', {}).get('name'),
                workload=dict(tool=workload.get('tool'), argv=workload['argv'], requests=requests),
                arms=arms, protocol={key: protocol[key] for key in ('repeats', 'order', 'confidence') if key in protocol},
                required_checks=[{key: check[key] for key in ('id', 'applies_to')} for check in correctness],
                reports=reports, status='checked_pair_available' if any(
                    report['status'] == 'checked_pair' for report in reports) else 'needs_target_evidence')
