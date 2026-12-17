"""Dispatch one Scheduler-admitted Bluezone comparison as a paired Lab job.

The wave owner resolves already delivered bundles and operator inputs. Neither
the queue nor the mailbox can supply a host path or a command to the worker.
"""
from copy import deepcopy
import json
import math
import os
from statistics import mean
import sys
import time

from . import bluezone_resident, bluezone_screen, bluezone_wave_worker, contract_v2, gui_kernel_profile, gui_wave_lab
from .contract import atomic_json
from .gui_wave_executor import BLUEZONE, _ranked, _speed, campaign_report, read_object, write_json
from .lab_agent import LabAgent
from .lab_build import sha256_file
from .lab_discord import DiscordReportNotifier, DiscordWebhookConfig
from .lab_discord_outbox import DiscordNotificationOutbox
from .lab_dispatcher import LabResult, default_dispatcher
from .lab_http import RemoteError, RemoteMailbox, read_token
from .lab_mailbox import Mailbox, MailboxError, request_id_for
from .lab_manager import LabManager, delivery_report_message, package_run_id
from .lab_report_custody import read_received_report
from .redact import sanitize
from .release import digest_of
from .release_gate.contract import GateError
from .store import NotFound, Store


REPORT = 'lab-report.json'
METRIC = 'decode_tokens_per_second'
CHECK = 'greedy_token_parity'


class WaveMeasurementError(RuntimeError):
    """A verified Lab report with diagnostics but no paired candidate measurement."""

    def __init__(self, message, board, receipt):
        super().__init__(message)
        self.board = board
        self.receipt = receipt


def wave_task_id(directory, attempt_id):
    return 'wave-' + digest_of([str(directory), attempt_id])[:32]


def _mailboxes(home):
    url = os.environ.get('FACTORY_BLUEZONE_LAB_MAILBOX_URL')
    if not url:
        mailbox = Mailbox(home / 'mailbox')
        return mailbox, mailbox
    factory = read_token(env='FACTORY_BLUEZONE_LAB_FACTORY_TOKEN')
    agent = read_token(env='FACTORY_BLUEZONE_LAB_AGENT_TOKEN')
    if not factory or not agent or factory == agent:
        raise ValueError('Bluezone HTTP requires separate Factory and Agent mailbox tokens')
    return RemoteMailbox(url, factory, cache=home / 'cache'), RemoteMailbox(url, agent, cache=home / 'agent-cache')


def _dispatcher(gpus, runner=None):
    dispatcher = default_dispatcher(bluezone_runner=runner)
    if set(dispatcher.status()['targets'][BLUEZONE]['gpu_ids']) != set(gpus):
        raise ValueError('Bluezone dispatcher inventory differs from the preflight GPU pair')
    return dispatcher


def preflight(directory, gpus):
    """Fail on invalid inventory or HTTP settings before Planner work or GPU execution."""
    _dispatcher(gpus)
    _mailboxes(directory / 'wave-lab')


def _compose(manager, task, inputs, deliveries, handoff, seed):
    """Pin a new comparison without resending the Scheduler's custody requests."""
    model = inputs['model']
    pins = dict(campaign_id=handoff['continuous_campaign_id'], wave_id=handoff['campaign_id'],
                handoff_sha256=digest_of(handoff), gpu_ids=handoff['gpu_ids'], vram_limit_mib=handoff['vram_limit_mib'])
    if handoff.get('attempt_id'):
        pins['attempt_id'] = handoff['attempt_id']
    if handoff.get('fast_screen'):
        pins.update(fast_screen=True, screen=dict(tokens=bluezone_screen.WINDOW, shortlist=bluezone_screen.SHORTLIST,
                                                  workloads=bluezone_screen.probes(gui_wave_lab.WORKLOADS)))
    if handoff.get('resident'):
        pins['resident'] = True
    stock = sha256_file(inputs['stock'])
    subjects = {'stock': dict(kind='stock', identity=dict(executable_sha256=stock))}
    if seed:
        if sha256_file(seed['binary']) != seed['executable_sha256']:
            raise ValueError('Seed executable changed since admission')
        subjects[seed['id']] = dict(kind='native_build', identity=dict(executable_sha256=seed['executable_sha256']))
    for row in deliveries:
        if row['id'] in subjects:
            raise ValueError('Duplicate Bluezone wave subject')
        identity = {key: row[key] for key in ('package_id', 'custody_id', 'bundle_sha256')}
        identity.update({key: row['source'][key] for key in ('base_commit', 'head_tree')})
        if handoff.get('fast_screen') or handoff.get('resident'):
            identity.update(arm=row['arm'], runtime=row['runtime'], gate_policy=row.get('gate_policy', 'bit_exact'))
        subjects[row['id']] = dict(kind='source', identity=identity, transfer='none')
    purpose = 'Qualify the pinned seed against stock.' if seed else 'Build admitted sources and measure paired decode.'
    contract = contract_v2.validate(dict(
        schema='factory.contract/2', contract_id=task, version=1, title='Bluezone paired wave', purpose=purpose,
        scope=dict(covers=['Native build and two-tier decode'], excludes=['Winner promotion']),
        target=dict(profile=BLUEZONE), execution=dict(by='lab_agent'),
        subject=dict(engine=dict(name='llama-server', revision=stock),
                     model=dict(name=model.name, files=[dict(name=model.name, size=model.stat().st_size,
                                                             sha256=sha256_file(model))])),
        arms=[dict(id=name, role='baseline' if name == 'stock' else 'candidate', summary=name) for name in subjects],
        workload=dict(tool='llama-server', argv=[], requests=[
            dict(id=f'tier{tier}', params=dict(temperature=0, seed=42, repeats=tier,
                                               workloads=[w for w in gui_wave_lab.WORKLOADS if w['tier'] <= tier]))
            for tier in (1, 2)]),
        correctness=dict(equivalence='bit_exact_tokens', reference=dict(arm='stock'),
                         checks=[dict(id=CHECK, does='Match the same device and tier stock output.',
                                      applies_to=list(subjects))]),
        measurement=dict(primary=METRIC, protocol=dict(repeats=1, order='sequential'),
                         metrics={METRIC: dict(unit='tok/s', better='higher', how='Mean paired device rate per tier')}),
        extensions={'factory.bluezone-wave': pins},
    ))
    path = manager.store.home / 'contract.json'
    if not path.exists():
        atomic_json(path, contract)
    if path.is_symlink() or read_object(path) != contract:
        raise ValueError('Retained Bluezone wave contract differs from the requested comparison')
    try:
        manager.store.get_task(task)
    except NotFound:
        manager.store.create_task(dict(task_id=task, objective=purpose, contract_id=str(path),
                                       constraints=dict(contract_sha256=contract_v2.file_sha256(path))))
    lab_task = dict(schema='factory.lab-task/1', lab_task_id=task, purpose=purpose, contract=dict(id=task),
                    constraints=dict(lab_profile=BLUEZONE), subjects=subjects,
                    arms={name: dict(subject=name) for name in subjects},
                    tests=[dict(id=f'{arm}-{tier}', arms=[arm], check=CHECK, measure=[METRIC], requests=[tier])
                           for arm in subjects for tier in ('tier1', 'tier2')],
                    deliverables=dict(files=[dict(name=REPORT, media_type='application/json')]))
    return manager.compose(task, lab_task)['package_id']


def _fields(package, board):
    """Only observed device pairs earn a measurement. Nonfinalists skip Tier 2."""
    rows = {'stock' if row.get('role') == 'baseline' else row['id']: row for row in board['results']}
    results, checks, skipped = [], [], []
    for test in package['lab_task']['tests']:
        arm, = test['arms']
        tier, = test['requests']
        row = rows.get(arm, {})
        pair = row.get('gpu_results', {}).get(tier)
        if not pair or any('decode_tok_s' not in item for item in pair):
            reason = 'Incomplete device pair' if pair else row.get('status', 'Not selected for this tier')
            skipped.append(dict(test_id=test['id'], reason=reason))
            continue
        results.append(dict(test_id=test['id'], arm=arm, request=tier, metric=METRIC,
                            value=mean(item['decode_tok_s'] for item in pair), unit='tok/s'))
        passed = all(item['parity'] is True for item in pair)
        checks.append(dict(test_id=test['id'], arm=arm, check=CHECK, verdict='pass' if passed else 'fail'))
    outcome = 'partial' if skipped else 'completed'
    summary = 'Bluezone paired decode measurements'
    # Fresh waves can measure stock even when every candidate failed to build.
    if not any(result['arm'] != 'stock' for result in results):
        outcome = 'failed'
        summary = ('No paired candidate measurements; see device receipts'
                   if any(arm != 'stock' and (row.get('gpu_results') or row.get('status') == 'quality_pending')
                          for arm, row in rows.items())
                   else 'No admitted candidate built successfully; see build receipts')
    return dict(outcome=outcome, summary=summary,
                results=results, checks=checks, not_run=skipped)


def _check_screening(summary, rows, stock):
    """A short probe can select a formal measurement but cannot replace one."""
    probes = {row['id']: row for row in summary['candidates']}
    screened = {name: row for name, row in rows.items() if 'screen' in row.get('gpu_results', {})}
    if (probes.keys() != screened.keys() or len(probes) != len(summary['candidates'])
            or summary['stock'] != stock['gpu_results'].get('screen')):
        raise ValueError('Bluezone screen summary differs from the paired measurements')
    eligible = []
    for name, probe in probes.items():
        row = screened[name]
        if (probe['gpu_results']['screen'] != row['gpu_results']['screen']
                or probe['screen_ok'] is not row['screen_ok']
                or ('tier1' in row['gpu_results']) != (name in summary['selected'])):
            raise ValueError('Bluezone screen selection differs from the leaderboard')
        if probe['screen_ok'] is True:
            eligible.append(probe)
    ranked = gui_wave_lab.rank_finalists(eligible, summary['stock'], tier=bluezone_screen.SCREEN)
    if summary['selected'] != [row['id'] for row in ranked]:
        raise ValueError('Bluezone shortlist differs from the paired screen ranking')


def _check_managed(directory, handoff, board, measured):
    """Match each managed launch to its build, retaining skipped and duplicate arms."""
    rows = {row['id']: row for row in board['results']}
    if len(rows) != len(board['results']):
        raise ValueError('Repeated Bluezone leaderboard identity')
    if measured is not None:
        if (measured.get('resident', False) is not handoff.get('resident', False)
                or measured['gpu_ids'] != handoff['gpu_ids'] or measured['kv'] != gui_wave_lab.KV):
            raise ValueError('Bluezone measurement inputs differ from the managed wave')
        stock = rows.pop('stock-' + measured['quant'].lower().replace('_', '-'), {})
        if stock.get('role') != 'baseline':
            raise ValueError('Missing Bluezone stock control')
        if handoff.get('fast_screen'):
            if (measured.get('screen_tokens') != bluezone_screen.WINDOW
                    or measured.get('shortlist') != bluezone_screen.SHORTLIST):
                raise ValueError('Invalid Bluezone screen settings')
            _check_screening(read_object(directory / 'lab' / 'screening.json'), rows, stock)
    if rows.keys() != {d['combo_id'] for d in handoff['deliveries']}:
        raise ValueError('Bluezone leaderboard differs from the admitted deliveries')
    owners = {}
    for delivery in handoff['deliveries']:
        name = delivery['combo_id']
        row = rows[name]
        build = read_object(directory / 'builds' / f'{name}.json')
        pairs = row.get('gpu_results', {})
        if delivery['executable_sha256'] is None:
            if row.get('status') != 'build_failed' or pairs or build != row:
                raise ValueError('Bluezone build failure differs from the leaderboard')
            continue
        if (row.get('role') == 'baseline' or build['executable_sha256'] != delivery['executable_sha256']
                or build['runtime'] != delivery['runtime'] or build.get('resident') != delivery.get('resident')):
            raise ValueError('Bluezone managed launch differs from its build receipt')
        owner = owners.setdefault(bluezone_screen.delivery_key(delivery), name)
        if owner != name:
            if row.get('status') != 'duplicate_runtime' or row.get('duplicate_of') != owner or pairs:
                raise ValueError('Duplicate Bluezone runtime cannot supply another measurement')
            continue
        if row.get('status') == 'duplicate_runtime' or ('screen' in pairs) != bool(handoff.get('fast_screen')):
            raise ValueError('Bluezone measurements lack the required paired control')
        if (handoff.get('resident') and 'tier2' in pairs
                and all('error' not in item for pair in pairs.values() for item in pair)
                and not bluezone_resident.verified_residency(delivery, row, screened=handoff.get('fast_screen'))):
            raise ValueError('Bluezone resident visits are incomplete or repeated')


def _check_managed_pair(handoff, measured, delivery, tier, receipt):
    candidate = delivery is not None
    expected = dict(wave_id=handoff['campaign_id'], input_sha256=measured['sha256'],
                    tier='screen' if tier == 'screen' else int(tier[-1]),
                    executable_sha256=delivery['executable_sha256'] if candidate else measured['sha256']['stock'],
                    runtime=delivery['runtime'] if candidate else {},
                    gate_policy=delivery.get('gate_policy', 'bit_exact') if candidate else 'bit_exact')
    if any(receipt.get(key) != value for key, value in expected.items()):
        raise ValueError('Bluezone device receipt differs from the admitted runtime')
    for item in receipt['results']:
        seconds = item.get('gpu_seconds')
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError('Missing or invalid metered Bluezone GPU time')
        if 'error' in item:
            if 'decode_tok_s' in item or item.get('parity') is True:
                raise ValueError('A failed device visit cannot supply a measurement')
            continue
        if not 0 < item['vram_peak_mib'] <= handoff['vram_limit_mib']:
            raise ValueError('Bluezone VRAM outside the admitted budget')
        if candidate and handoff.get('resident'):
            visit = item.get('resident') or {}
            if (visit.get('driver_sha256') != delivery['resident']['driver_sha256']
                    or type(visit.get('contexts')) is not int or visit['contexts'] < 1):
                raise ValueError('Bluezone resident measurement differs from the admitted launcher')
            bluezone_resident.validate_visit(visit, visit['contexts'])


def _check_paired_controls(rows, deliveries):
    """Only tiers actually visited by a candidate require a matching stock pair."""
    baselines = [row for row in rows if row.get('role') == 'baseline']
    if len(baselines) != 1:
        raise ValueError('Bluezone measurements require one stock row for paired control')
    stock, = baselines
    quant = stock.get('quant')
    stock_id = 'stock-' + quant.lower().replace('_', '-') if isinstance(quant, str) and quant else None
    if stock['id'] in deliveries or (quant is not None and stock['id'] != stock_id):
        raise ValueError('Bluezone paired control does not identify the stock executable')
    controls = stock.get('gpu_results', {})
    for row in rows:
        pairs = row.get('gpu_results', {})
        if row is stock or not pairs:
            continue
        if (stock_id is None or row['id'] == stock_id or not pairs.keys() <= controls.keys()
                or ('tier2' in pairs and 'tier1' not in pairs)
                or ('tier1' in pairs and row.get('quant') != quant)):
            raise ValueError('Bluezone measurements lack the required paired control')
    for tier, pair in controls.items():
        if any('error' in item or item.get('parity') is not True or not _speed(item.get('decode_tok_s'))
               for item in pair):
            raise ValueError(f'Invalid Bluezone paired control for {tier}')


def _native_report(directory, handoff, board):
    files = [directory / 'builds' / (row['combo_id'] + '.json') for row in handoff['deliveries']]
    lab = directory / 'lab'
    managed = handoff.get('fast_screen') or handoff.get('resident')
    deliveries = {delivery['combo_id']: delivery for delivery in handoff['deliveries']}
    measured = any(row.get('gpu_results') for row in board['results'])
    gpus = set(handoff['gpu_ids'])
    if measured:
        _check_paired_controls(board['results'], deliveries)
        files.append(lab / 'inputs.json')
        if handoff.get('fast_screen'):
            files.append(lab / 'screening.json')
    for path in files:
        if not path.is_relative_to(directory) or path.resolve(strict=True) != path or not path.is_file():
            raise ValueError('Native evidence must belong to the current wave')
    if managed:
        inputs = read_object(lab / 'inputs.json') if measured else None
        _check_managed(directory, handoff, board, inputs)
    stages = ('screen', 'tier1', 'tier2') if handoff.get('fast_screen') else ('tier1', 'tier2')
    for row in board['results']:
        for tier, pair in row.get('gpu_results', {}).items():
            path = lab / f"{row['id']}-{tier}.json"
            if (tier not in stages or len(pair) != 2 or len(gpus) != 2 or path.parent != lab
                    or path.resolve(strict=True) != path or not path.is_file()
                    or {item['gpu'] for item in pair} != gpus):
                raise ValueError('Bluezone tier receipt differs from the leaderboard or leased GPUs')
            receipt = read_object(path)
            if receipt['results'] != pair or (managed and receipt.get('id') != row['id']):
                raise ValueError('Bluezone tier receipt differs from the leaderboard or leased GPUs')
            if managed:
                _check_managed_pair(handoff, inputs, deliveries.get(row['id']), tier, receipt)
            files.append(path)
    return dict(schema='factory.bluezone-lab-report/1', campaign_id=handoff['continuous_campaign_id'],
                wave_id=directory.name, target_profile=BLUEZONE,
                model=handoff.get('fresh_inputs', {}).get('model', handoff['model']),
                handoff_sha256=sha256_file(directory / 'wave-handoff.json'),
                leaderboard_sha256=sha256_file(directory / f'{directory.name}-leaderboard.json'),
                evidence={str(path.relative_to(directory)): sha256_file(path) for path in files},
                results=board['results'])


def verify_wave_report(directory, handoff, board, campaign_id, digest):
    path = campaign_report(directory, campaign_id, digest)
    if read_object(path) != _native_report(directory, handoff, board):
        raise ValueError('Bluezone report differs from retained wave evidence')


class BluezoneWaveAgent(LabAgent):
    """Serve a paired job using host-owned inputs under the current dispatch lease."""

    publication = None

    def _pin_report(self, rid, body, files):
        attached, = files
        pins = dict(request_id=rid, manager_report_sha256=digest_of(body), report_sha256=attached['sha256'])
        if self.publication and self.publication != pins:
            raise ValueError('Bluezone report differs from the original Agent publication')
        self.publication = pins

    def check_publication(self, rid, sealed):
        message = delivery_report_message(rid, sealed, self.mailbox.thread(rid))
        self._pin_report(rid, message['body'], message['files'])

    def restore_publication(self, rid):
        # LabAgent stages the validated envelope before POST. It survives a lost
        # acknowledgement or a process exit before the dispatcher commits a receipt.
        folder = self.state / 'reports' / rid
        if not folder.exists():
            return
        path, = folder.glob('*.json')
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError('Expected a staged report from the current Bluezone wave')
        envelope = read_object(path)
        if path.stem != digest_of(envelope) or envelope['body']['request_id'] != rid:
            raise ValueError('Bluezone staged report differs from its digest or request')
        self._pin_report(rid, envelope['body'], envelope['files'])
        return path.stem

    def serve_wave(self, wave, status, sealed):
        rid = status['request_id']
        package = self.mailbox.package(rid)
        if package != sealed or not self.matches(package):
            raise ValueError('Bluezone Agent received a different package or target')
        if status['state'] == 'reported':
            # A previous process stopped after publication, before committing the queue receipt.
            self.check_publication(rid, sealed)
            return
        if status['state'] != 'requested':
            if status['state'] in ('accepted', 'running') and status['lab'] == self.identity:
                self.fail(rid, 'Bluezone worker stopped before publishing a report')
            raise RuntimeError(f"Cannot execute Bluezone request in state {status['state']}")
        self.accept(rid)
        try:
            self.progress(rid, 'Measuring the admitted wave', dict(gpu_ids=list(wave.gpus)))
            # Preserve the admission record for reconciliation, including on mailbox retries.
            handoff = deepcopy(wave.handoff)
            if wave.seed:
                board = bluezone_wave_worker.qualify_seed(wave.directory, wave.inputs, wave.gpus,
                                                          handoff, wave.seed)
            else:
                board = bluezone_wave_worker.run_native(wave.directory, wave.inputs, wave.gpus, wave.deliveries,
                                                        handoff, release=wave.release, fresh=wave.fresh)
            wave.check_handoff(handoff)
            if any(row.get('gpu_results') for row in board['results']):
                measured = read_object(wave.directory / 'lab' / 'inputs.json')
                subject = package['contract']['document']['subject']
                pins = dict(stock=subject['engine']['revision'], model=subject['model']['files'][0]['sha256'])
                if measured['gpu_ids'] != list(wave.gpus) or measured['sha256'] != pins:
                    raise ValueError('Bluezone benchmark used inputs outside its sealed Lab package')
            # Match the on-disk tier receipts even if a device error contained a secret.
            board = sanitize(board)
            path = wave.directory / REPORT
            write_json(path, _native_report(wave.directory, handoff, board))
            message = self.report(rid, _fields(package, board), {REPORT: path})
            self._pin_report(rid, message['body'], message['files'])
        except Exception as exc:
            if isinstance(exc, RemoteError) and exc.retryable:
                self.restore_publication(rid)
                if self.publication:
                    raise  # Reconcile without failing a possibly committed POST.
            if self.mailbox.thread(rid)['state'] in ('accepted', 'running'):
                self.fail(rid, f'Bluezone measurement failed: {type(exc).__name__}')
            raise


class _WaveRunner:
    """Serve only this owner's pinned request while the dispatcher holds both UUID locks."""

    gate_error = None

    def __init__(self, manager, agent, directory, inputs, gpus, deliveries, handoff, release, fresh, seed):
        self.manager, self.agent = manager, agent
        self.directory, self.inputs, self.gpus = directory, inputs, gpus
        self.deliveries, self.handoff = deliveries, handoff
        self.release, self.fresh, self.seed = release, fresh, seed
        self.wave_task_id = wave_task_id(directory, handoff.get('attempt_id'))
        self.package_id = _compose(manager, self.wave_task_id, inputs, deliveries, handoff, seed)
        home = manager.store.home
        notifier = DiscordReportNotifier(DiscordWebhookConfig.optional(),
                                         state_file=home / 'discord-notifications.json')
        self.outbox = DiscordNotificationOutbox(notifier, home)

    def __call__(self, job):
        # A lost send or report response can follow a durable mailbox write.
        # Reconcile the same request without starting a second benchmark.
        if job.bluezone_collection_pending:
            self.agent.publication = {key: job.receipt[key] for key in
                                      ('request_id', 'manager_report_sha256', 'report_sha256')}
        for attempt in range(3):
            try:
                return self._serve(job)
            except MailboxError as exc:
                # Manager wraps a failed read when reconciling a previous send.
                remote = exc if isinstance(exc, RemoteError) else exc.__cause__
                if not isinstance(remote, RemoteError) or not remote.retryable:
                    raise
                if attempt == 2:
                    if self.agent.publication:
                        return LabResult('failed', dict(collection_pending=True, **self.agent.publication),
                                         f'Bluezone report collection pending: {exc}')
                    raise
                time.sleep(2 ** attempt)
            except GateError as exc:
                self.gate_error = exc
                raise

    def _serve(self, job):
        if (set(job.assigned_gpus) != set(self.gpus) or job.payload['package_id'] != self.package_id
                or job.target_profile != BLUEZONE or job.wave_id != self.directory.name
                or job.campaign_id != self.handoff['continuous_campaign_id'] or job.model_id != self.handoff['model']):
            raise ValueError('Queued Lab job differs from the admitted Bluezone wave')
        sealed = json.loads(self.manager.store.artifact_bytes(self.wave_task_id, 'lab-package:' + self.package_id))
        if not self.agent.publication:
            rid = request_id_for(self.wave_task_id, self.package_id, job.job_id, run_id=package_run_id(sealed))
            self.agent.restore_publication(rid)
        published = self.agent.publication
        if published:
            # Require the original send receipt before asking Manager to reconcile it.
            self._check_request(job, published['request_id'])
        status = self.manager.send(self.wave_task_id, self.package_id, job.job_id)
        rid = status['request_id']
        if published:
            if rid != published['request_id']:
                raise ValueError('Bluezone publication belongs to another request')
            if status['state'] != 'reported':
                if status['state'] != 'running' or status['lab'] != self.agent.identity:
                    raise ValueError('Expected the original published Bluezone report')
                if self.agent.mailbox.package(rid) != sealed:
                    raise ValueError('Bluezone Agent received a different package or target')
                digest = self.agent.restore_publication(rid)
                if digest is None:
                    self.agent.fail(rid, 'Bluezone report publication did not complete')
                    raise ValueError('Expected the original published Bluezone report')
                # The staged report survived a failure before the mailbox committed it.
                self.agent.retry_report(rid, digest)
            self.agent.check_publication(rid, sealed)
        else:
            self.agent.serve_wave(self, status, sealed)
        return self._collect(job, rid, sealed)

    def check_handoff(self, handoff):
        """A native build can add its receipts and defaults, never change the requested arm."""
        admitted = deepcopy(handoff)
        for expected, delivery in zip(self.handoff['deliveries'], admitted['deliveries'], strict=True):
            if delivery['executable_sha256'] is None:
                continue
            delivery['executable_sha256'] = None
            if self.handoff.get('resident'):
                delivery.pop('resident')
            if self.handoff.get('fast_screen') or self.handoff.get('resident'):
                effective = delivery['runtime']
                if bluezone_screen.merged_runtime(effective, expected['runtime']) != effective:
                    raise ValueError('Bluezone build overrode an admitted arm setting')
                delivery['runtime'] = expected['runtime']
        if digest_of(admitted) != digest_of(self.handoff):
            raise ValueError('Bluezone worker changed the admitted wave handoff')

    def _collect(self, job, rid, package):
        observed = self.manager.report(self.wave_task_id, rid)
        handoff, board, receipt = self._reconcile(job, rid, package, observed)
        if any(receipt[key] != value for key, value in self.agent.publication.items()):
            raise ValueError('Bluezone report differs from the original Agent publication')
        # Only a Manager report reconciled against the native evidence can authorize
        # an intent. Registration persists the destination policy without network I/O.
        if self.outbox.enabled and not self._register_notification(rid):
            receipt['discord_registration_retry_key'] = self.outbox.notifier.delivery_key
        if receipt['outcome'] == 'failed':
            return LabResult('failed', receipt, observed['report']['summary'])
        if options := handoff.get('profiling'):
            ranked = _ranked(handoff, board, allow_empty=True)
            if ranked:
                contenders = bluezone_wave_worker.restore_contenders(self.directory, self.deliveries, handoff)
                receipt['kernel_profiles'] = gui_kernel_profile.finalists(
                    self.directory, self.inputs, self.gpus, contenders, ranked, options)
        return receipt

    def _reconcile(self, job, rid, package, observed):
        if not observed.get('valid'):
            raise ValueError(f"Lab Manager rejected Bluezone report: {observed.get('problems')}")
        report = observed['report']
        attached, = report['files']
        handoff = read_object(self.directory / 'wave-handoff.json')
        board = read_object(self.directory / f'{self.directory.name}-leaderboard.json')
        self.check_handoff(handoff)
        if board['campaign_id'] != self.directory.name or board['target'] != BLUEZONE:
            raise ValueError('Lab results do not identify the current wave and device pair')
        verify_wave_report(self.directory, handoff, board, self.handoff['continuous_campaign_id'], attached['sha256'])
        artifact = self.manager.store.read_artifact(self.wave_task_id, attached['artifact_id'])
        if (attached['name'] != REPORT or report['lab'] != self.agent.identity
                or report['package_id'] != self.package_id or report['request_id'] != rid
                or artifact['sha256'] != attached['sha256']
                or any(report[key] != value for key, value in _fields(package, board).items())):
            raise ValueError('Lab Manager report differs from native Bluezone results')
        receipt = dict(job_id=job.job_id, task_id=self.wave_task_id, package_id=self.package_id, request_id=rid,
                       evidence_id=observed['evidence_id'], manager_report_sha256=observed['report_sha256'],
                       report_sha256=attached['sha256'], outcome=report['outcome'])
        return handoff, board, receipt

    def _register_notification(self, rid):
        try:
            status = self.outbox.register(self.wave_task_id, rid, target_id=BLUEZONE,
                                          run_id=self.handoff['continuous_campaign_id'])
            return status['status'] != 'failed'
        except Exception as exc:
            print(f'Bluezone Discord registration unavailable ({type(exc).__name__})', file=sys.stderr)
            return False

    def deliver_notifications(self, receipt):
        """One delivery pass after releasing both GPUs. Replay and lab_collect can drain retries."""
        if not self.outbox.enabled:
            return
        try:
            # A locked report Store can prevent intent creation. Retry only the
            # original policy, never enroll an old wave when enabling notifications.
            if receipt.get('discord_registration_retry_key') == self.outbox.notifier.delivery_key:
                if not self._register_notification(receipt['request_id']):
                    print('Bluezone Discord registration pending', file=sys.stderr)
            self.outbox.process_pending()
        except Exception as exc:
            # An optional notification cannot invalidate a verified dispatch.
            print(f'Bluezone Discord outbox unavailable ({type(exc).__name__})', file=sys.stderr)

    def _check_request(self, job, rid):
        request = self.manager.store.read(self.wave_task_id, rid + ':request')['values']
        if request['idem_key'] != job.job_id or request['package_id'] != self.package_id:
            raise ValueError('Bluezone Manager request differs from the queued job')

    def read_results(self, job):
        """Reconcile a terminal job offline before reusing results or retrying notifications."""
        store, task = self.manager.store, self.wave_task_id
        rid = job.receipt['request_id']
        self._check_request(job, rid)
        observed, _ = read_received_report(store, task, rid, store.read(task, rid + ':report'))
        package = json.loads(store.artifact_bytes(task, 'lab-package:' + self.package_id))
        handoff, board, expected = self._reconcile(job, rid, package, observed)
        if (any(job.receipt.get(key) != value for key, value in expected.items())
                or (job.state == 'failed') != (expected['outcome'] == 'failed')):
            raise ValueError('Bluezone dispatch receipt differs from the verified Manager report')
        return handoff, board


def dispatch_seed(directory, fresh, gpus, vram_limit, *, attempt_id=None):
    """Qualify the prebuilt seed in a separate paired request before planning."""
    qualification = directory / 'qualification'
    qualification.mkdir(exist_ok=True)
    handoff = dict(campaign_id=qualification.name, continuous_campaign_id=directory.name, target_profile=BLUEZONE,
                   model=fresh.files['model'].name, gpu_ids=list(gpus), vram_limit_mib=vram_limit,
                   deliveries=[], fresh_inputs=fresh.identity, attempt_id=attempt_id)
    _, board, _, _ = dispatch_wave(qualification, fresh.files, gpus, [], handoff, fresh=fresh.identity,
                                   seed=fresh.seed, retry_collection=True)
    return board['results']


def dispatch_wave(directory, inputs, gpus, deliveries, handoff, *, release=None, fresh=None, seed=None,
                  retry_collection=False):
    """Queue a complete pair and collect only its verified result, including on replay."""
    if (handoff['campaign_id'] != directory.name or handoff['target_profile'] != BLUEZONE
            or handoff['gpu_ids'] != list(gpus) or len(gpus) != 2 or handoff['model'] != inputs['model'].name):
        raise ValueError('Invalid Bluezone dispatch identity')
    if any(type(handoff.get(key, False)) is not bool for key in ('fast_screen', 'resident')):
        raise ValueError('Bluezone managed runtime settings must be boolean')
    managed = handoff.get('fast_screen') or handoff.get('resident')
    if managed and (release is not None or fresh is not None or seed is not None):
        raise ValueError('Managed runtime options cannot be used for fresh or release qualification')
    # Compare the original identities before redacting repository URLs in the retained handoff.
    for row, delivery in zip(deliveries, handoff['deliveries'], strict=True):
        if (row['id'] != delivery['combo_id']
                or any(row[key] != delivery[key] for key in ('package_id', 'source', 'bundle_sha256'))):
            raise ValueError('Wave does not match source custody')
        if managed:
            if (not isinstance(row.get('arm'), str) or not row['arm'] or row['arm'] != delivery.get('arm')
                    or not isinstance(row.get('runtime'), dict) or digest_of(row['runtime']) != digest_of(delivery.get('runtime'))
                    or row.get('gate_policy', 'bit_exact') != delivery.get('gate_policy', 'bit_exact')
                    or delivery.get('executable_sha256') is not None or 'resident' in delivery):
                raise ValueError('Managed Bluezone arm differs from source custody')
            bluezone_screen.launch(row['runtime'])
    with Store(directory / 'wave-lab') as store:
        factory, lab = _mailboxes(store.home)
        runner = _WaveRunner(LabManager(store, factory, route='mailbox'),
                             BluezoneWaveAgent(lab, name='bluezone-wave', kind='command', profile=BLUEZONE,
                                               state=store.home / 'wave-agent'),
                             directory, inputs, gpus, deliveries, sanitize(handoff), release, fresh, seed)
        dispatcher = _dispatcher(gpus, runner)
        job = dispatcher.enqueue(handoff['continuous_campaign_id'], directory.name, BLUEZONE, handoff['model'],
                                 dict(bluezone_wave_task=runner.wave_task_id, package_id=runner.package_id),
                                 required_gpus=2, idempotency_key=runner.wave_task_id)
        if job.state == 'failed' and job.bluezone_collection_pending:
            job = dispatcher.retry_bluezone_collection(job)
        while job.state in ('queued', 'leased', 'running'):
            dispatcher.dispatch_next(target_profile=BLUEZONE)
            job = dispatcher.get_job(job.job_id)
            if retry_collection and job.state == 'failed' and job.bluezone_collection_pending:
                # Cockpit can collect again without restarting the worker or rerunning the Planner.
                # Back off outside the leases and allow just one more collection cycle here.
                retry_collection = False
                time.sleep(4)
                job = dispatcher.retry_bluezone_collection(job)
            elif job.state in ('queued', 'leased', 'running'):
                time.sleep(0.5)
        if runner.gate_error:
            raise runner.gate_error
        if job.state == 'failed' and job.receipt and job.receipt.get('outcome') == 'failed':
            retained, board = runner.read_results(job)
            # On replay the scorecard still needs to distinguish billed visits from failed builds.
            if managed:
                bluezone_wave_worker.restore_contenders(directory, deliveries, retained)
            runner.deliver_notifications(job.receipt)
            raise WaveMeasurementError(job.error, board, job.receipt)
        if job.state != 'completed':
            raise RuntimeError(job.error or f'Bluezone dispatch {job.state}')
        receipt = job.receipt
        handoff, board = runner.read_results(job)
        contenders = bluezone_wave_worker.restore_contenders(directory, deliveries, handoff)
        runner.deliver_notifications(receipt)
        return handoff, board, contenders, receipt
