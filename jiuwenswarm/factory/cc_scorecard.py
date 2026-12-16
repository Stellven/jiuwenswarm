"""Deterministic, release-scoped lifecycle evidence for future waves."""

from collections import defaultdict
from contextlib import nullcontext
import hashlib
import json
import math
import re
import time
from statistics import median

from jiuwenswarm.ccv2.ccv2 import Host, ID
from .contract import atomic_json
from .store import Store, encoded

FORMAT = 'factory.cc-scorecard/1'
FILENAME = 'cc-scorecard.json'
PROVENANCE = {'by': 'scheduler', 'module': 'jiuwenswarm.factory.cc_scorecard'}
RECEIPT = 'cc_wave_dispatch'
NOMINATION = 'cc_roi_repair_nomination'
SHA256 = re.compile('[a-f0-9]{64}')
FIELDS = {'dispatch_id', 'wave_id', 'wave_number', 'target_profile', 'cc_id', 'release',
          'build_passed', 'parity_passed', 'control_tok_s', 'candidate_tok_s', 'gpu_minutes', 'finding_id'}
# Treat GPU differences within 1% as flat. Require agreement before crediting wins.
MEASUREMENT_TOLERANCE = 0.01
DEFAULT_CAP = 6
MAX_ACTIVE_LANES = 6


def _number(value, *, positive=False):
    return (type(value) in (int, float) and math.isfinite(value)
            and (value > 0 if positive else value >= 0))


def _validate_receipt(row):
    if not isinstance(row, dict) or set(row) - {'device_pairs'} != FIELDS:
        raise ValueError('Expected a complete CC wave dispatch receipt')
    for key in ('dispatch_id', 'wave_id', 'target_profile', 'cc_id', 'release', 'finding_id'):
        if not isinstance(row[key], str) or not 0 < len(row[key]) <= 256:
            raise ValueError(f'Invalid CC wave dispatch receipt {key}')
    if (not ID.fullmatch(row['cc_id']) or not SHA256.fullmatch(row['release'])
            or type(row['wave_number']) is not int or row['wave_number'] < 1
            or type(row['build_passed']) is not bool
            or row['parity_passed'] is not None and type(row['parity_passed']) is not bool
            or not row['build_passed'] and row['parity_passed'] is not None
            or not _number(row['gpu_minutes'])):
        raise ValueError('Invalid CC wave dispatch evidence')
    control, candidate = row['control_tok_s'], row['candidate_tok_s']
    if 'device_pairs' in row:
        effect = paired_effect(row['device_pairs'])
        aggregate = tuple(math.fsum(pair[key] for pair in row['device_pairs']) / 2
                          for key in ('control', 'candidate'))
        if effect is None or (control, candidate) != aggregate:
            raise ValueError('A paired dispatch must match its two device measurements')
    if control is None and candidate is None:
        return
    if (row['parity_passed'] is not True or not _number(control, positive=True)
            or not _number(candidate, positive=True) or not math.isfinite(candidate / control)):
        raise ValueError('A CC throughput comparison requires finite paired measurements and passing parity')


def paired_effect(pairs):
    if (not isinstance(pairs, (list, tuple)) or len(pairs) != 2
            or any(not isinstance(pair, dict) or not isinstance(pair.get('gpu'), str)
                   or not pair['gpu'] or not all(_number(pair.get(key), positive=True)
                                               for key in ('control', 'candidate')) for pair in pairs)
            or pairs[0]['gpu'] == pairs[1]['gpu']):
        return None
    deltas = [pair['candidate'] - pair['control'] if
              abs(pair['candidate'] / pair['control'] - 1) > MEASUREMENT_TOLERANCE else 0
              for pair in pairs]
    return min(deltas)


def device_pairs(control, candidate):
    if len(control) != 2 or len(candidate) != 2:
        return []
    stock = {sample.get('gpu'): sample.get('decode_tok_s') for sample in control if sample.get('parity') is True}
    return [dict(gpu=sample.get('gpu'), control=stock.get(sample.get('gpu')), candidate=sample.get('decode_tok_s'))
            for sample in candidate if sample.get('parity') is True]


def _score(cc, release, rows, min_trials, repair_failures):
    builds = [row for row in rows if row['build_passed']]
    parity = [row for row in builds if row['parity_passed'] is not None]
    passed = [row for row in parity if row['parity_passed']]
    measured = [row for row in passed if row['control_tok_s'] is not None]
    per_wave = defaultdict(list)
    for row in measured:
        effect = (paired_effect(row['device_pairs']) if 'device_pairs' in row else
                  row['candidate_tok_s'] - row['control_tok_s'])
        per_wave[row['wave_id']].append(effect)
    deltas = sorted(median(samples) for samples in per_wave.values())
    middle = median(deltas) if deltas else None
    lower = upper = None
    if len(deltas) >= min_trials:
        # One-sided 95% distribution-free confidence bounds for the population median.
        tail = 0.5 - math.sqrt(math.log(20) / (2 * len(deltas)))
        if tail >= 0:
            offset = int(len(deltas) * tail)
            lower, upper = deltas[offset], deltas[-1 - offset]
    best = max((row['candidate_tok_s'] / row['control_tok_s'] for row in measured), default=None)
    wins = [wave for wave, samples in per_wave.items() if median(samples) > 0]
    last = wins[-1] if wins else None
    failures = [row for row in rows if not row['build_passed'] or row['parity_passed'] is False]
    state = 'experimental'
    nomination = None
    if len({row['wave_id'] for row in failures}) >= repair_failures:
        state = 'rsi_repair'
        nomination = dict(cc=cc, parent_release=release, finding_id=failures[-1]['finding_id'],
                          finding_ids=list(dict.fromkeys(
            row['finding_id'] for row in failures)),
            why='Repeated build or parity failures on the same sealed capsule release')
    elif lower is not None and lower >= 0 and median(deltas[:-1]) > 0:
        state = 'promote'
    elif upper is not None and middle <= 0 and len(wins) <= 1:
        state = 'archive'
    return dict(cc_id=cc, release=release, dispatches=len(rows), measured_waves=len(deltas),
                build_pass_rate=len(builds) / len(rows) if rows else None,
                parity_pass_rate=len(passed) / len(parity) if parity else None,
                median_tok_s_delta=middle, median_ci_lower=lower, median_ci_upper=upper,
                best_speedup=best, gpu_minutes_spent=math.fsum(row['gpu_minutes'] for row in rows),
                last_win_wave=last, state=state), nomination


def compute_scorecard(receipts, *, releases=None, target_profile, min_trials=6, repair_failures=3):
    """Project comparable receipts onto the release pins available for future selection."""
    if (not isinstance(target_profile, str) or not target_profile
            or type(min_trials) is not int or min_trials < 1
            or type(repair_failures) is not int or repair_failures < 2):
        raise ValueError('Invalid CC lifecycle policy')
    if releases is not None and (any(not ID.fullmatch(cc) or not SHA256.fullmatch(release)
                                    for cc, release in releases.items())
                                 or len(set(releases.values())) != len(releases)):
        raise ValueError('Invalid CC release inventory')
    dispatches = {}
    wave_ids = {}
    wave_numbers = {}
    for row in receipts:
        _validate_receipt(row)
        if row['target_profile'] != target_profile:
            continue
        if dispatches.setdefault(row['dispatch_id'], row) != row:
            raise ValueError('Conflicting CC wave dispatch receipts')
        wave, number = row['wave_id'], row['wave_number']
        if wave_ids.setdefault(wave, number) != number or wave_numbers.setdefault(number, wave) != wave:
            raise ValueError('Conflicting CC wave identity')
    grouped = defaultdict(list)
    for row in sorted(dispatches.values(), key=lambda value: (value['wave_number'], value['wave_id'], value['dispatch_id'])):
        grouped[row['cc_id'], row['release']].append(row)
    capsules, nominations = {}, []
    exact_pins = grouped if releases is None else releases.items()
    for cc, release in sorted(exact_pins):
        if release in capsules:
            raise ValueError('CC lifecycle release has conflicting capsule identities')
        capsules[release], nomination = _score(cc, release, grouped[cc, release], min_trials, repair_failures)
        if nomination:
            nominations.append(nomination)
    return dict(schema=FORMAT, target_profile=target_profile, capsules=capsules, rsi_nominations=nominations)


def write_scorecard(directory, receipts, **policy):
    report = compute_scorecard(receipts, **policy)
    atomic_json(directory / FILENAME, report)
    return report


def record_wave_receipts(store, task_id, receipts):
    """Record normalized wave evidence from the host that owns the dispatch and findings."""
    if not isinstance(store, Store):
        raise TypeError('CC wave evidence requires the trusted Factory store')
    from .store import NotFound

    with store._transaction():
        for row in receipts:
            _validate_receipt(row)
            finding = store.read(task_id, row['finding_id'])
            if not finding.get('host_run') or not isinstance(finding.get('values'), dict):
                raise ValueError('CC wave evidence requires a trusted finding')
            declaration, _ = Host(store.home / 'ccstore').release(row['release'])
            if declaration['id'] != row['cc_id']:
                raise ValueError('CC wave receipt names a different capsule from its sealed release')
            obs_id = 'cc-wave:' + hashlib.sha256(row['dispatch_id'].encode()).hexdigest()
            try:
                previous = store.read(task_id, obs_id)
            except NotFound:
                store._insert('observations', dict(
                    obs_id=obs_id, task_id=task_id, kind=RECEIPT, values=row, host_run=PROVENANCE,
                    source_artifacts=[], error={}, confidence=None, created=time.time(),
                    limitations='Host-recorded dispatch and paired Lab evidence.'))
            else:
                if previous['kind'] != RECEIPT or previous['host_run'] != PROVENANCE or previous['values'] != row:
                    raise ValueError('Conflicting CC wave dispatch receipts')


def registered_coverage(store, target_profile, *, profile, task_id=None):
    """Only active scorecard winners with a verified sealed declaration cover a gap."""
    from .profile_bindings import matching_share, operator_shares
    from .final_binding import release_digest
    from .node_check import capsule_folder
    from .profile_gaps import task_releases
    from .scheduler import capsule_roots

    rows = certified_receipts(store, target_profile)
    if not rows:
        return []
    report = compute_scorecard(rows, target_profile=target_profile)
    host = Host(store.home / 'ccstore')
    coverage = []
    shares = operator_shares(profile)
    active = task_releases(store, task_id) if task_id else {}
    roots = capsule_roots({})
    promoted = {score['cc_id'] for score in report['capsules'].values() if score['state'] == 'promote'}
    for cc in sorted(promoted):
        try:
            release = active[cc]['release'] if cc in active else release_digest(capsule_folder(cc, roots))
        except ValueError:
            continue
        if report['capsules'].get(release, {}).get('state') != 'promote':
            continue
        declaration, _ = host.release(release)
        binding = declaration.get('profile_bindings')
        if binding and matching_share(binding, profile, shares):
            coverage.append(dict(active=True, high_roi=True, profile_bindings=binding))
    return coverage


def stored_receipts(store, target_profile):
    return [json.loads(row[0]) for row in store._db.execute(
        '''SELECT "values" FROM observations WHERE kind=? AND host_run=?
           AND json_extract("values", '$.target_profile')=?''', (RECEIPT, encoded(PROVENANCE), target_profile))]


def publish_repair_nomination(store, task_id, nomination):
    """Give the existing RSI diagnosis reader a task-local finding and exact parent pin."""
    if not isinstance(store, Store):
        raise TypeError('CC repair nomination requires the trusted Factory store')
    from .store import NotFound

    finding_id = nomination['finding_id']
    transaction = nullcontext() if store._db.in_transaction else store._transaction()
    with transaction:
        finding = store.read(task_id, finding_id)
        values = finding['values']
        if (finding['kind'] != 'cc_wave_finding' or finding['host_run'] != PROVENANCE
                or values['cc_id'] != nomination['cc'] or values['release'] != nomination['parent_release']
                or (values['build_passed'] is not False and values['parity_passed'] is not False)):
            raise ValueError('RSI nomination requires a pinned failing wave finding')
        keys = ('cc', 'parent_release', 'finding_id', 'why')
        packet = dict({key: nomination[key] for key in keys}, node_id=values['node_id'])
        obs_id = 'cc-roi-repair:' + hashlib.sha256(encoded(packet).encode()).hexdigest()
        try:
            record = store.read(task_id, obs_id)
        except NotFound:
            return store._insert('observations', dict(
                obs_id=obs_id, task_id=task_id, kind=NOMINATION, values=packet, host_run=PROVENANCE,
                source_artifacts=[], error={}, confidence=None, created=time.time(),
                limitations='Diagnosis nomination for the existing RSI capsule-change route.'))
        if record['host_run'] != PROVENANCE or record['kind'] != NOMINATION or record['values'] != packet:
            raise ValueError('Conflicting RSI nomination for CC wave evidence')
        return record


def verified_receipts(store, target_profile, wave):
    """Read sealed, SQL-owned receipts for a single managed wave."""
    from .store import NotFound

    host = Host(store.home / 'ccstore')
    rows = []
    for task_id, raw in store._db.execute(
        """SELECT task_id, "values" FROM observations WHERE kind=? AND host_run=?
           AND json_extract("values", '$.target_profile')=? AND json_extract("values", '$.wave_id')=?""",
        (RECEIPT, encoded(PROVENANCE), target_profile, wave),
    ):
        try:
            row = json.loads(raw)
            _validate_receipt(row)
            finding = store.read(task_id, row['finding_id'])
            declaration, _ = host.release(row['release'])
            if (finding['kind'] != 'cc_wave_finding' or finding['host_run'] != PROVENANCE
                    or any(finding['values'].get(key) != value for key, value in row.items())
                    or declaration['id'] != row['cc_id']):
                continue
        except (ValueError, NotFound, OSError):
            continue
        rows.append(row)
    return sorted(rows, key=lambda row: row['dispatch_id'])



def certified_receipts(store, target_profile, *, campaign_id=None, before=None):
    """Reconcile committed campaign waves with the host ledger and sealed CC releases."""
    rows = []
    query = 'SELECT task_id, "values" FROM observations WHERE kind=? AND host_run=?'
    params = ['cc_campaign_wave_commit', encoded(PROVENANCE)]
    if campaign_id is not None:
        query += ' AND task_id=?'
        params.append(campaign_id)
    for campaign, raw in store._db.execute(query, params):
        marker = json.loads(raw)
        wave, number = marker['wave_id'], marker['wave_number']
        if (marker['target_profile'] != target_profile or type(number) is not int or number < 1
                or before is not None and number >= before or wave != f'gui-wave-{campaign}-iter{number}'):
            continue
        evidence = verified_receipts(store, target_profile, wave)
        if (hashlib.sha256(encoded(evidence).encode()).hexdigest() == marker['dispatch_sha256']
                and all(row['wave_number'] == number for row in evidence)
                and (marker.get('performance_certified') is True
                     # A diagnostic wave can include unranked work. It can never
                     # supply passing parity or a throughput comparison.
                     or all(row['control_tok_s'] is None and row['candidate_tok_s'] is None
                            and row['parity_passed'] is not True for row in evidence))):
            rows.extend(evidence)
    return sorted(rows, key=lambda row: (row['wave_number'], row['dispatch_id']))
