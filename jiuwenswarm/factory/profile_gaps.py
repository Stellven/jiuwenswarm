"""Profile nominations for the existing Scheduler capsule-request queue."""

import hashlib
import json
import math
import re
from time import time as clock

from jiuwenswarm.ccv2.ccv2 import ID
from .profile_measurements import TIMING_SOURCES, load_profile, profile_artifact
from .profile_bindings import matching_share, operator_shares, quantization
from .store import encoded

KIND = 'cc_gap_request'
LAB_ORIGIN = {'by': 'lab_manager', 'module': 'jiuwenswarm.factory.lab_manager'}
ROUTE_KIND = 'cc_profile_evidence_route'
MANAGED_KIND = 'cc_managed_decode_profile'
MANAGED_ORIGIN = {'by': 'lab_manager', 'module': 'jiuwenswarm.factory.gui_wave_executor'}
OFFER_ORIGIN = {'by': 'scheduler', 'module': __name__}
OP = re.compile('[A-Z][A-Z0-9_]{0,127}')
MEASUREMENT_IDENTITY_VERSION = 3


def detect_gaps(profile, coverage, *, threshold=10, groups=()):
    return _detect_gaps(load_profile(profile), coverage, threshold=threshold, groups=groups)


def _detect_gaps(profile, coverage, *, threshold, groups):
    if type(threshold) not in (int, float) or not 0 < threshold <= 100:
        raise ValueError('Profile gap threshold must be in (0, 100]')
    if not profile:
        return []
    provenance = profile.get('provenance', {})
    target = provenance.get('target_profile')
    if (not isinstance(target, str) or not re.fullmatch('[a-z0-9][a-z0-9_-]{0,127}', target)
            or provenance.get('timing_source') != TIMING_SOURCES[profile['profiler_tier']]):
        return []
    shares = operator_shares(profile)
    if math.fsum(shares.values()) > 100.01:
        return []  # Overlapping timings cannot be attributed as exclusive decode shares.
    coverage = tuple(coverage)
    covered = {
        op for op, share in shares.items()
        if any(row.get('active') is True and row.get('high_roi') is True
               and row.get('profile_bindings') is not None
               and matching_share(row['profile_bindings'], profile, {op: share}) > 0 for row in coverage)
    }
    candidates = [(op, [op], share) for op, share in shares.items() if _valid_op(op)]
    for group in sorted(set(groups)):
        ops = _group_ops(group)
        if len(ops) > 1 and all(shares.get(op, 0) > 0 for op in ops):
            candidates.append((group, ops, sum(shares[op] for op in ops)))
    return [
        dict(op_type=op, pct_of_decode=share, target_profile=target, bottleneck_class=profile['bottleneck_class'])
        for op, ops, share in sorted(candidates, key=lambda item: (-item[2], item[0]))
        if share > threshold and any(item not in covered for item in ops)
    ]


def _valid_op(op):
    return op not in {'UNKNOWN', 'OTHER'} and OP.fullmatch(op)


def _group_ops(group):
    ops = group.split('+')
    if len(ops) > 4 or ops != sorted(set(ops)) or not all(_valid_op(op) for op in ops):
        raise ValueError('Profile gap target requires sorted, unique measured operators')
    return ops


def controls(task):
    constraints = task.get('constraints') or {}
    config = constraints.get('profile_gaps') if isinstance(constraints, dict) else None
    if config is None:
        return None
    target = constraints.get('target_profile')
    if not isinstance(config, dict):
        raise ValueError('Invalid profile gap task controls')
    targets = config.get('targets')
    digest = config.get('parent_source_digest')
    cap, cooldown = config.get('max_attempts', 2), config.get('cooldown_seconds', 3600)
    threshold = config.get('threshold_pct', 10)
    if (type(threshold) not in (int, float) or not 0 < threshold <= 100
            or not isinstance(target, str) or not isinstance(targets, dict) or not 1 <= len(targets) <= 64 or
            any(not isinstance(op, str) or not _group_ops(op)
                or not isinstance(cc, str) or not ID.fullmatch(cc) for op, cc in targets.items())
            or len(set(targets.values())) != len(targets)
            or not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest)
            or type(cap) is not int or not 1 <= cap <= 4
            or type(cooldown) not in (float, int) or not math.isfinite(cooldown) or cooldown < 30):
        raise ValueError('Invalid profile gap task controls')
    return dict(config, max_attempts=cap, cooldown_seconds=cooldown, target_profile=target)


def request_packet(cc, evidence_id, op):
    return dict(kind='new', target={'cc': cc}, capability=f'Address the measured {op} decode bottleneck',
                evidence_ids=[evidence_id], why=f'Measured {op} decode time has no active high-ROI binding')


def _measurements(store, task_id, evidence_id, source_digest, target):
    """Open only intact, in-scope profiles linked by the host collection receipt."""
    from .store import NotFound

    try:
        receipt = store.read(task_id, evidence_id)
        source_task = task_id
        if receipt['kind'] == ROUTE_KIND and receipt['host_run'] == OFFER_ORIGIN:
            source_task = receipt['values']['source_task']
            receipt = store.read(source_task, receipt['values']['report_id'])
    except NotFound:
        return
    if not _collected_report(receipt):
        return
    for artifact, measured in (receipt['values'].get('profile_measurements') or {}).items():
        if measured.get('source_sha256') != source_digest:
            continue
        evidence = profile_artifact(store, source_task, artifact, target=target,
                                    native=measured if receipt['kind'] == MANAGED_KIND else None)
        if evidence:
            yield evidence, measured


def _measurement_digest(profile, measured, target, *, version=MEASUREMENT_IDENTITY_VERSION):
    provenance = profile['provenance']
    if (any(measured.get(key) != provenance.get(key) for key in ('arm', 'quant', 'workload_request_id'))
            or not provenance.get('decode_window_us') or not provenance.get('capture_decode_tokens')):
        return None

    def number(value):
        # JSON distinguishes 100000 from 100000.0. Preserve exact large integers and nonintegral timings.
        return int(value) if version >= 2 and isinstance(value, float) and value.is_integer() else value

    # Operator labels guide nominations. Kernel names, timings and multiplicity identify the measurement.
    timing = [(row['name'], number(row['calls_per_tok']), number(row['total_us']))
              for row in profile['top_kernels']]
    if version < MEASUREMENT_IDENTITY_VERSION:
        timing = [(row['op_type'], *kernel) for row, kernel in zip(profile['top_kernels'], timing)]
    identity = dict(source=measured['source_sha256'], tree=measured.get('source_tree'), quant=measured['quant'],
                    target=target, window=number(provenance['decode_window_us']),
                    tokens=provenance['capture_decode_tokens'], timing=sorted(timing))
    return hashlib.sha256(encoded(identity).encode()).hexdigest()


def nominations(store, task_id, config, evidence_id):
    """Derive nominations from a collected report whose artifact still verifies."""
    return [gap for evidence, measured in _measurements(
        store, task_id, evidence_id, config['parent_source_digest'], config['target_profile'])
        for gap in _measurement_gaps(store, task_id, config, evidence_id, evidence, measured)]


def _measurement_gaps(store, task_id, config, evidence_id, evidence, measured):
    profile = evidence['profile']
    measurement_sha256 = _measurement_digest(profile, measured, config['target_profile'])
    if measurement_sha256 is None:
        return []
    quant = quantization(profile)
    if quant is None and config.get('quant_scope') != 'any':
        return []
    from .cc_scorecard import registered_coverage

    coverage = registered_coverage(store, config['target_profile'], profile=profile, task_id=task_id)
    out = []
    for gap in _detect_gaps(profile, coverage, threshold=config.get('threshold_pct', 10), groups=config['targets']):
        op = gap['op_type']
        if op not in config['targets']:
            continue
        binding = dict(op_types=_group_ops(op), bottleneck_classes=[gap['bottleneck_class']],
                       hardware_targets=[gap['target_profile']], quant_scope=[quant or 'any'])
        out.append(dict(gap, profile_bindings=binding, evidence_id=evidence_id, profile_sha256=evidence['sha256'],
                        parent_source_digest=config['parent_source_digest'], measurement_sha256=measurement_sha256,
                        request=request_packet(config['targets'][op], evidence_id, op)))
    return out


def prior_attempts(store, gap):
    identity = ('target_profile', 'parent_source_digest')
    match = ' AND '.join(f'json_extract("values", \'$.{key}\')=?' for key in identity)
    rows = store._db.execute(
        f'SELECT task_id, "values" FROM observations WHERE kind=? AND host_run=? AND {match} ORDER BY rowid',
        (KIND, encoded({'by': 'scheduler', 'module': 'jiuwenswarm.factory.scheduler_actions'}), *(gap[k] for k in identity)),
    )
    # Use a source-wide budget. Classifier changes and overlapping op/group nominations
    # share the same budget and pending request guard.
    return [(task_id, json.loads(values)) for task_id, values in rows]


def _same_measurement(store, task_id, old, gap):
    previous = old.get('measurement_sha256', old.get('profile_sha256'))
    if previous == gap.get('measurement_sha256', gap['profile_sha256']):
        return True
    version = old.get('measurement_identity_version', 1)
    if version not in (1, 2):
        return False
    # Reopen the original sealed measurement to upgrade its identity. Native projections may
    # classify the original bytes differently now, so their retained artifact digest anchors the upgrade.
    target = gap['target_profile']
    for evidence, measured in _measurements(store, task_id, old['evidence_id'], old['parent_source_digest'], target):
        if (evidence['sha256'] == old['profile_sha256']
                and ('context' in measured or previous == evidence['sha256'] or previous == _measurement_digest(
                    evidence['profile'], measured, target, version=version))
                and _measurement_digest(evidence['profile'], measured, target) == gap['measurement_sha256']):
            return True
    return False


def _used_measurement(store, task_id, gap, owner, attempt):
    return ((owner == task_id and attempt['evidence_id'] == gap['evidence_id'])
            or _same_measurement(store, owner, attempt, gap))


def lock_attempt(store, task_id, node_id, config, gap):
    """Check the cross-task lineage budget inside the Scheduler write transaction."""
    from . import cc_factory

    previous = prior_attempts(store, gap)
    if previous:
        prior_task, last = previous[-1]
        for old_task, old in previous:
            if _used_measurement(store, task_id, gap, old_task, old):
                if (old_task != task_id or old['node_id'] != node_id or old['op_type'] != gap['op_type']
                        or cc_factory._request(store, old_task, old['request_id'])['target'] != gap['request']['target']):
                    return dict(admitted=False, problems=['Profile measurement was already used by another request'])
                return dict(admitted=True, outcome='cc_requested', node_id=node_id,
                            request_id=old['request_id'], reused=True)
        terminal = cc_factory.result(store, prior_task, request_id=last['request_id'])
        if terminal and terminal['outcome'] == 'experimental_admitted':
            return dict(admitted=False, problems=['Profile gap already has a qualified release'])
        from .scheduler_actions import open_cc_requests
        if any(request['obs_id'] == last['request_id'] for request in open_cc_requests(store, prior_task)):
            return dict(admitted=False, problems=['Profile gap already has a pending capsule request'])
        if len(previous) >= config['max_attempts']:
            return dict(admitted=False, problems=['Profile gap attempt cap reached'])
        if clock() < last['admitted_at'] + config['cooldown_seconds']:
            return dict(admitted=False, problems=['Profile gap cooldown has not elapsed'])
    if 'process.exec' not in store.get_task(task_id)['allowed_effects']:
        return dict(admitted=False, problems=['Profile gap requires task authority for native fixture qualification'])
    entry = cc_factory.request_intake(store, task_id, gap['request']['target']['cc'])
    if entry is None:
        return dict(admitted=False, problems=['Profile gap requires a pinned CC Factory intake'])
    spec = cc_factory._read_intake(entry['path'], entry['sha256'])
    cc_factory._intake(spec)
    target = spec['targets'][0]
    if (len(spec['targets']) != 1 or target['cc'] != gap['request']['target']['cc']
            or target['target'] not in cc_factory._task_controls(store, task_id)[0]
            or target['scope'] != 'mapped' or target.get('defect_case') is not None
            or cc_factory._source_receipt(spec['source'])['sha256'] != gap['parent_source_digest']
            or {mutant['operation'] for mutant in cc_factory._mutants(target)} != set(target['operations'])):
        raise ValueError('Profile gap intake must pin the source, one mapped target and mutants for every operation')
    source = cc_factory._source_receipt(spec['source'])
    gap.update(intake_sha256=cc_factory._digest(spec), admitted_at=clock(), attempt=len(previous) + 1,
               measurement_identity_version=MEASUREMENT_IDENTITY_VERSION,
               source_anchors=dict(file=source['file'], revision=source['revision'], symbol=target['symbol']))
    return None


def qualified_releases(store, target, source_digest=None, *, revision=None):
    """Discover intact native fixture qualifications for compatible future tasks."""
    from . import cc_selection
    from .store import NotFound

    rows = store._db.execute(
        '''SELECT task_id, "values" FROM observations WHERE kind=? AND host_run=?
           AND json_extract("values", '$.target_profile')=? ORDER BY created, rowid''',
        (KIND, encoded({'by': 'scheduler', 'module': 'jiuwenswarm.factory.scheduler_actions'}), target),
    )
    result = {}
    for task_id, raw in rows:
        gap = json.loads(raw)
        if source_digest is not None and gap['parent_source_digest'] != source_digest:
            continue
        if revision is not None and gap['source_anchors']['revision'] != revision:
            continue
        try:
            pin = cc_selection.resolve(store, task_id, gap['request_id'])
        except (ValueError, NotFound, OSError):
            continue
        if pin:
            result[pin['cc']] = dict(pin, origin_task=task_id, request_id=gap['request_id'])
    return result


OFFER = 'cc_profile_release_offer'


def offer_releases(store, task_id, entries):
    """Scope the campaign catalogue to one new task. Admission still happens at dispatch."""
    from .cc_selection import resolve
    from .store import NotFound
    from jiuwenswarm.ccv2.ccv2 import Host

    task = store.get_task(task_id)
    target = task.get('target')
    if isinstance(target, dict):
        target = target.get('profile')
    host = Host(store.home / 'ccstore')
    with store._transaction():
        for cc, pin in entries.items():
            original = resolve(store, pin['origin_task'], pin['request_id'])
            if not original or original['cc'] != cc or original['release'] != pin['release']:
                raise ValueError('Experimental offer requires the original Factory registration')
            declaration, _ = host.release(pin['release'])
            if target and target not in declaration.get('profile_bindings', {}).get('hardware_targets', ()):
                raise ValueError('Experimental offer targets a different hardware profile')
            values = dict(cc=cc, release=pin['release'], task=pin['origin_task'], request=pin['request_id'])
            ref = f'{task_id}:cc-offer:{cc}'
            try:
                row = store.read(task_id, ref)
            except NotFound:
                store._insert('observations', dict(task_id=task_id, obs_id=ref, kind=OFFER, values=values,
                    host_run=OFFER_ORIGIN, source_artifacts=[], error={}, confidence=None, created=clock(),
                    limitations='Verified experimental release offered for future task selection.'))
            else:
                if (row['kind'], row['host_run'], row['values']) != (OFFER, OFFER_ORIGIN, values):
                    raise ValueError('An existing experimental offer pins a different release')


def task_releases(store, task_id):
    from .cc_selection import resolve
    from .store import ScopedStore

    if isinstance(store, ScopedStore):
        store._check(task_id)
        store = store._store
    rows = store._db.execute('SELECT "values" FROM observations WHERE task_id=? AND kind=? AND host_run=?',
                             (task_id, OFFER, encoded(OFFER_ORIGIN)))
    entries = {}
    for (raw,) in rows:
        offer = json.loads(raw)
        pin = resolve(store, offer['task'], offer['request'])
        if pin and (pin['cc'], pin['release']) == (offer['cc'], offer['release']):
            scoped = {key: pin[key] for key in ('cc', 'version', 'release', 'capabilities', 'folder', 'registration')}
            entries[pin['cc']] = dict(scoped, origin_task=offer['task'], request_id=offer['request'])
    return entries


def _collected_report(row):
    return (row['values'].get('valid') is True and
            (row['kind'], row['host_run']) in (('lab_report', LAB_ORIGIN), (MANAGED_KIND, MANAGED_ORIGIN)))


def route_report(store, source_task, report_id, task_id):
    """Enroll an already-collected report in a compatible active task in this Factory store."""
    from .store import NotFound

    if not controls(store.get_task(task_id)):
        raise ValueError('Destination has no profile gap enrollment')
    row = store.read(source_task, report_id)
    if not _collected_report(row) or not row['values'].get('profile_measurements'):
        return None
    values = dict(source_task=source_task, report_id=report_id)
    ref = 'cc-profile-route:' + hashlib.sha256(encoded(values).encode()).hexdigest()
    with store._transaction():
        try:
            old = store.read(task_id, ref)
        except NotFound:
            store._insert('observations', dict(task_id=task_id, obs_id=ref, kind=ROUTE_KIND, values=values,
                host_run=OFFER_ORIGIN, source_artifacts=[], error={}, confidence=None, created=clock(),
                limitations='Collected measurement scoped to an enrolled Factory task.'))
        else:
            if (old['kind'], old['host_run'], old['values']) != (ROUTE_KIND, OFFER_ORIGIN, values):
                raise ValueError('Measurement route changed')
    return ref


def available_nominations(store, task_id, config):
    from . import cc_factory
    from .scheduler_actions import open_cc_requests

    rows = store._db.execute(
        """SELECT obs_id FROM observations WHERE task_id=? AND
           ((kind='lab_report' AND host_run=? AND json_type("values", '$.profile_measurements')='object')
           OR (kind=? AND host_run=?)) ORDER BY created DESC LIMIT 32""",
        (task_id, encoded(LAB_ORIGIN), ROUTE_KIND, encoded(OFFER_ORIGIN)))
    for (ref,) in rows:
        for gap in nominations(store, task_id, config, ref):
            previous = prior_attempts(store, gap)
            if previous:
                owner, last = previous[-1]
                terminal = cc_factory.result(store, owner, request_id=last['request_id'])
                if (len(previous) >= config['max_attempts']
                        or clock() < last['admitted_at'] + config['cooldown_seconds']
                        or terminal and terminal['outcome'] == 'experimental_admitted'
                        or any(row['obs_id'] == last['request_id'] for row in open_cc_requests(store, owner))
                        or any(_used_measurement(store, task_id, gap, owner, old) for owner, old in previous)):
                    continue
            yield gap


def collect_measurements(store, task_id, package, body, artifacts):
    """Join Lab profiles to the shipped arm and the enrolled file in that arm's tree."""
    from . import requirements

    task = store.get_task(task_id)
    config = controls(task)
    if (not config or body.get('outcome') != 'completed'
            or any(row.get('verdict') == 'fail' for row in body.get('checks', ()))):
        return {}
    contract = package['contract']['document']
    lab_task = package['lab_task']
    expected_quant = requirements.model_info(contract)['quant'].lower()
    candidates = {arm['id'] for arm in contract['arms'] if arm['role'] in ('candidate', 'combined')}
    measured = {}
    for artifact in artifacts:
        evidence = profile_artifact(store, task_id, artifact, target=config['target_profile'])
        if evidence is None:
            continue
        provenance = evidence['profile']['provenance']
        arm, request, quant = (provenance.get(key) for key in ('arm', 'workload_request_id', 'quant'))
        if not all(isinstance(part, str) and part for part in (arm, request)) or arm not in candidates:
            continue
        if expected_quant and expected_quant != quant:
            continue
        rates = [sample for row in body['results']
                 if (row.get('arm'), row.get('request'), row.get('unit')) == (arm, request, 'tokens/s')
                 and row.get('metric') in {'decode_tokens_per_second', 'decode_rate'}
                 for sample in row.get('samples', [row.get('value')])]
        measured_rate = provenance.get('measured_tok_s')
        if (type(measured_rate) not in (int, float) or not math.isfinite(measured_rate) or measured_rate <= 0
                or not any(type(rate) in (int, float) and math.isclose(rate, measured_rate, rel_tol=0.02)
                           for rate in rates)):
            continue
        selected = lab_task['arms'].get(arm) or {}
        subject = lab_task['subjects'].get(selected.get('subject')) or {}
        identity = subject.get('identity') or {}
        tree = identity.get('head_tree', '')
        sealed = (package.get('subjects', {}).get(selected.get('subject')) or {}).get('payload') or {}
        build = (body.get('builds') or {}).get(selected.get('subject')) or {}
        if (subject.get('kind') != 'source' or not isinstance(tree, str) or not re.fullmatch('[a-f0-9]{40,64}', tree)
                or sealed.get('format') != 'source-bundle' or sealed.get('head_tree') != tree
                or build.get('head_tree') != tree):
            continue
        if digest := source_in_tree(store, task_id, config, identity.get('repository'), tree):
            measured[artifact] = dict(arm=arm, quant=quant, workload_request_id=request, source_sha256=digest,
                                      source_tree=tree)
    return measured


def source_in_tree(store, task_id, config, repository, tree, *, mirror=None):
    """Verify the actual candidate tree contains the enrolled source bytes."""
    import os
    from pathlib import Path
    import subprocess

    from . import cc_factory

    if not isinstance(tree, str) or not re.fullmatch('[a-f0-9]{40}|[a-f0-9]{64}', tree):
        return None
    for cc in config['targets'].values():
        try:
            entry = cc_factory.request_intake(store, task_id, cc)
            if not entry:
                continue
            source = cc_factory._read_intake(entry['path'], entry['sha256'])['source']
            if source['kind'] != 'repository' or source['locator'] != repository:
                continue
            oid = f"{tree}:{source['file']}"
            env = dict(os.environ, GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='')
            workspace = (store.home / 'agent-workspace').resolve()
            checkout = (workspace / ((store.get_task(task_id).get('source') or {}).get('subpath') or '')).resolve()
            repos = [Path(source['local_path'])]
            if mirror:
                repos.append(Path(mirror))
            if checkout != workspace and checkout.is_relative_to(workspace):
                repos.append(checkout)
            for repo in repos:
                cmd = ['git', '--no-replace-objects', '-C', str(repo), 'cat-file']
                try:
                    size = int(subprocess.check_output([*cmd, '-s', oid], env=env,
                                                       stderr=subprocess.DEVNULL, timeout=5))
                    if not 0 < size <= cc_factory.MAX_EXCERPT_BLOB:
                        continue
                    blob = subprocess.check_output([*cmd, 'blob', oid], env=env, stderr=subprocess.DEVNULL, timeout=5)
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue
                digest = hashlib.sha256(blob).hexdigest()
                if digest == config['parent_source_digest'] == source['sha256']:
                    return digest
        except (KeyError, OSError, ValueError):
            continue
    return None



def route_campaign_profiles(store, task_id):
    """Carry trusted profiles between batches in the same managed Factory store."""
    if not (config := controls(store.get_task(task_id))):
        return
    rows = list(store._db.execute(
        """SELECT task_id, obs_id, "values" FROM observations WHERE task_id != ?
           AND ((kind='lab_report' AND host_run=?) OR (kind=? AND host_run=?))
           AND json_type("values", '$.profile_measurements')='object'
           ORDER BY created DESC LIMIT 32""",
        (task_id, encoded(LAB_ORIGIN), MANAGED_KIND, encoded(MANAGED_ORIGIN))))
    for owner, report, raw in rows:
        if any(item['source_sha256'] == config['parent_source_digest']
               for item in json.loads(raw)['profile_measurements'].values()):
            route_report(store, owner, report, task_id)
