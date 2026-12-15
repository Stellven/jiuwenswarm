"""Offline compatibility tests using the real M2 Factory and Lab Manager writers (Linux)."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3]))
from jiuwenswarm.factory.lab_agent import LabAgent, QueueAdapter
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory import cc_factory, cc_selection, scheduler_actions
from jiuwenswarm.factory.scheduler import host_record

reader = runpy.run_path(str(HERE / 'trace.py'))
trace_run, factory_run_id = reader['trace_run'], reader['factory_run_id']


class CapsuleTraceTest(unittest.TestCase):
    PROGRAMS = {'add_two': {'add': [{'get': []}, {'value': 2}]},
                'double': {'mul': [{'get': []}, {'value': 2}]}}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'factory'
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.task, self.other = 'capsule-run', 'another-run'
        for task in (self.task, self.other):
            self.store.create_task(dict(task_id=task, objective='exercise capsule observation',
                allowed_effects=['process.exec'], constraints={'cc_factory': {'component_map': ['value_math']}}))
        self.origin = '/original/factory'

    def trace(self):
        return trace_run(self.home, factory_run_id(self.origin, self.task), self.origin, True)

    def request(self, task, current_release=None):
        return host_record(self.store, task, 'cc_request', dict(node_id='build',
            kind='fix' if current_release else 'new', target_release=current_release,
            target={'cc': 'example.value_math'}, capability='compute both operations',
            at=time.time(), deadline=time.time() + 300, evidence_ids=[task]), by='scheduler-agent',
            module='jiuwenswarm.factory.scheduler_actions', limitations='Test scheduler request')['obs_id']

    @classmethod
    async def fixture_agent(cls, role, _session, payload, _timeout):
        if role == 'checker_author':
            return dict(rules='Compare deterministic output with the expected value.',
                        faults=[dict(case=case['id'], wrong_output=None, reason='Output was absent')
                                for case in payload['training']])
        if role == 'actor_author':
            return dict(skill='Read the value, then add or multiply by two as requested.',
                        operations=payload['trace']['operations'], tools=cls.PROGRAMS)
        return dict(programs=cls.PROGRAMS)

    def test_factory_result_links_sealed_release_qualification_findings_and_source(self):
        request = self.request(self.task)
        self.request(self.other)
        source = self.root / 'fixture.txt'
        source.write_bytes(b'value_math operates on an input value')
        sha = hashlib.sha256(source.read_bytes()).hexdigest()

        def cases(prefix, number):
            return [dict(id=prefix + '_add', operation='add_two', argument=number, expected=number + 2),
                    dict(id=prefix + '_double', operation='double', argument=number, expected=number * 2)]
        spec = dict(source=dict(kind='paper', locator='Offline fixture', local_path=str(source),
            revision='10.9999/fixture', license='CC0-1.0', reuse_approved=True, file='fixture.txt', sha256=sha),
            targets=[dict(target='value_math', cc='example.value_math', version='0.1.0', scope='mapped',
                symbol='value_math', changes='Adds two deterministic operations.', preserves='Pure JSON.',
                operations={'add_two': 'Add two.', 'double': 'Double.'}, reference_programs=self.PROGRAMS,
                training=cases('training', 3), held_out=cases('held_out', 5), stock_fixture='An integer.')])
        written = cc_factory.run(self.store, self.task, spec, request_id=request, runner=self.fixture_agent)
        self.assertEqual(written['outcome'], 'experimental_admitted', written)
        trace = self.trace()
        self.assertEqual([row['request_id'] for row in trace['cc_requests']], [request])
        job, = trace['cc_factory_jobs']
        self.assertEqual(job['values']['source']['sha256'], sha)
        self.assertNotIn('local_path', job['values']['source'])
        self.assertGreaterEqual(job['result']['values']['elapsed_seconds'], 0)
        result, = job['result']['values']['candidates']
        proposal, = {row['release_digest'] for row in trace['cc_requests'][0]['proposed_releases']}
        self.assertEqual(result['proposed_release']['release_digest'], proposal)
        self.assertEqual(result['proposed_release']['status'], 'manifest_verified')
        self.assertIsNone(trace['cc_requests'][0]['current_release'])
        self.assertEqual(trace['cc_requests'][0]['registration']['observation_id'], result['registration_id'])
        qualification, = trace['qualification_receipts']
        self.assertEqual(qualification['observation_id'], result['qualification_id'])
        finding, = trace['checker_findings']
        self.assertEqual({check['suite'] for check in finding['values']['checks']},
                         {'training', 'held_out', 'tool_training', 'tool_held_out', 'planted_fault'})

        selected = cc_selection.resolve(self.store, self.task, request)
        pin = {key: selected[key] for key in ('cc', 'version', 'release', 'folder', 'capabilities', 'registration')}
        module = scheduler_actions.MODULE
        host_record(self.store, self.task, 'cc_request_resolved',
                    dict(request_id=request, node_id='build', selected=pin),
                    by='controller', module=module, limitations='Fixture resolution')
        advice, = scheduler_actions.planner_capsule_advice(self.store, self.task, 'build')
        replan = host_record(self.store, self.task, 'replan_request', dict(node_id='build'),
                             by='scheduler-agent', module=module, limitations='Fixture replan')['obs_id']
        host_record(self.store, self.task, 'replan_result',
                    dict(request_id=replan, outcome='surfaced', capsule_advice=[advice]),
                    by='controller', module=module, limitations='Fixture advisory receipt')
        host_record(self.store, self.task, 'node_dispatch_binding',
                    dict(task_id=self.task, node_id='build', digest='b' * 64, final_digest='c' * 64, generation=1,
                         releases={pin['cc']: {k:pin[k] for k in ('release', 'version', 'folder')}}),
                    by='controller', module='test', limitations='Fixture dispatch')
        traced = self.trace()
        planned, = traced['planner_capsule_advice']
        dispatched, = traced['cc_dispatch_bindings']
        self.assertEqual(planned['offered_capsules'][0]['release'], proposal)
        self.assertEqual(planned['offered_capsules'][0]['qualification']['verification_ids'],
                         [result['qualification_id']])
        self.assertNotIn('operations', planned['offered_capsules'][0])
        self.assertEqual(dispatched['registration_ids'], [pin['registration']])
        self.assertNotIn('folder', dispatched['releases'][pin['cc']])
        manifest = self.home / result['proposed_release']['manifest']['location']
        manifest.write_bytes(manifest.read_bytes() + b' ')
        with self.assertRaisesRegex(ValueError, 'manifest digest mismatch'):
            self.trace()

    def test_factory_job_cannot_join_request_from_another_task(self):
        cross_task_request = self.request(self.other)
        cc_factory._save(self.store, self.task, cc_factory.JOB, dict(task_id=self.task,
            job_id='wrong-scope', request_id=cross_task_request, source=None))
        with self.assertRaisesRegex(ValueError, 'Missing task-scoped CC request'):
            self.trace()

    def test_pending_wait_preserves_current_release_pin_without_manifest(self):
        release = 'a' * 64
        request_id = self.request(self.task, current_release=release)
        wait = cc_factory.claim_rsi_wait(self.store, self.task, request_id, 'rsi', 'rsi-session', 30)
        record, = self.trace()['cc_requests']
        self.assertEqual(record['current_release'], dict(release_digest=release, manifest=None,
                                                         status='no_local_manifest'))
        self.assertEqual(record['proposed_releases'], [])
        action, = record['actions']
        self.assertEqual(action['observation_id'], wait['obs_id'])
        self.assertEqual(action['values']['status'], 'pending')


class M2Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def create_factory(self, home, *, origin=None, scope_check=False):
        self.home = home
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.create_task(dict(task_id='factory-run', objective='exercise the observation interface',
                                    contract_id='star-deepseek-v2'))
        if scope_check:
            self.store.create_task(dict(task_id='another-run', objective='scope boundary'))
        self.manager = LabManager(self.store, Mailbox(self.root / 'mailbox'), route='mailbox')
        self.agent = LabAgent(self.manager.mailbox, 'test-lab', 'operator', 'spark-gb10')
        self.samples = self.root / 'samples.json'
        self.samples.write_bytes(b'[2,3]')
        self.pack = self.root / 'example.gguf'
        self.pack.write_bytes(b'GGUF' + bytes(512))
        self.sha = self.manager.release('factory-run', pack_files=[str(self.pack)])['release_digest']
        self.task = dict(schema='factory.lab-task/1', lab_task_id='latency', purpose='Measure first token',
                         contract=dict(id='star-deepseek-v2'), arms=dict(C3=dict(subject='candidate')),
                         subjects=dict(candidate=dict(kind='native_build', identity=dict(executable_sha256='a'*64))),
                         tests=[dict(id='timing', arms=['C3'], measure=['client_ttft_ms'], requests=['p512'])])
        self.origin = origin or str(self.home.resolve())
        self.run_id = hashlib.sha256((self.origin + '\0factory-run').encode()).hexdigest()[:24]

    def send(self, *, release=True, key='first'):
        package = self.manager.compose('factory-run', self.task, release=self.sha if release else None)
        return self.manager.send('factory-run', package['package_id'], key)['request_id']

    def trace(self, verify=True):
        return trace_run(self.home, self.run_id, self.origin, verify)

    def measure(self, rid, *, ingest=True):
        self.agent.accept(rid)
        self.assertEqual(self.agent.admit(rid)['decision'], 'admitted')
        self.agent.report(rid, dict(outcome='completed', summary='two samples',
                                    results=[dict(test_id='timing', arm='C3', request='p512', metric='client_ttft_ms',
                                                  unit='ms', samples=[2.0, 3.0])]), {'samples': self.samples})
        if ingest:
            self.assertTrue(self.manager.report('factory-run', rid)['valid'])

    def post_wrong_admission(self, rid):
        self.agent.accept(rid)
        receipt = self.agent.admit(rid)
        body = self.agent.complete_report(rid, dict(outcome='failed', summary='stopped',
                    not_run=[dict(test_id='timing', reason='stopped')]), [])
        body['admission'] = dict(body['admission'], release_digest='0'*64)
        self.manager.mailbox.post(rid, 'lab', 'report', body, [])
        self.assertFalse(self.manager.report('factory-run', rid)['valid'])
        return receipt


class M2TraceTest(M2Fixture):
    def setUp(self):
        super().setUp()
        self.create_factory(self.root / 'factory', origin='/original/factory', scope_check=True)

    def test_release_measurements_retry_and_read_only_wal(self):
        first = self.send()
        self.assertEqual(self.send(), first)
        second = self.send(key='retry')
        self.measure(first)

        def index_bytes():
            return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.home.glob('factory.sqlite*')}

        before = index_bytes()
        self.assertIn('factory.sqlite-wal', before)
        result = self.trace()
        self.assertEqual(index_bytes(), before)
        self.assertFalse(result['finished'])
        self.assertEqual([r['release_digest'] for r in result['releases']], [self.sha])
        requests = {r['request_id']: r for r in result['requests']}
        self.assertEqual(set(requests), {first, second})
        self.assertEqual(requests[second]['report_status'], 'no_ingested_report')
        self.assertIsNone(requests[second]['admitted_release_digest'])
        record = requests[first]
        self.assertEqual(record['release_digest'], self.sha)
        self.assertEqual(record['admitted_release_digest'], self.sha)
        self.assertNotEqual(record['release']['sha256'], self.sha)
        report = record['report']
        self.assertEqual(report['results'][0]['samples'], [2, 3])
        self.assertEqual(report['results'][0]['report_pointer'], '/body/results/0')
        self.assertEqual(report['trials'], [])
        self.assertEqual(report['files'][0]['verification'], 'sha256')
        self.assertEqual(report['files'][0]['sha256'], hashlib.sha256(self.samples.read_bytes()).hexdigest())

    def test_tampered_bytes_and_wrong_origin(self):
        self.measure(self.send())
        ref = self.trace(False)['requests'][0]['report']['files'][0]
        self.assertEqual(ref['verification'], 'size_only')
        (self.home / ref['location']).write_bytes(b'[3,2]')
        with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
            self.trace()
        with self.assertRaisesRegex(ValueError, 'resolve uniquely'):
            trace_run(self.home, self.run_id)

    def test_diagnosis_cli_from_factory_report_to_cited_finding(self):
        rid = self.send()
        self.measure(rid)
        packet = json.loads(subprocess.check_output([
            'node', str(HERE / 'diagnose.mjs'), '--home', str(self.home), '--origin-home', self.origin,
            '--run-id', self.run_id, '--request-id', rid, '--result', '/body/results/0', '--python', sys.executable,
        ]))
        measurement = packet['measurement']
        self.assertEqual(measurement['admitted_release_digest'], self.sha)
        ref = measurement['report_artifact']
        raw = (self.home / ref['location']).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), ref['sha256'])
        cell = json.loads(raw)['body']['results'][0]
        self.assertEqual(measurement['result'], dict(cell, report_pointer='/body/results/0'))

        manifest = json.loads((HERE.parent / 'diagnosis/data/runs.json').read_text())
        finding = next(r for r in packet['corpus'] if r['id'] == 'run-muse-dual-iq2xxs-155')
        source = next(s for s in manifest['sources'] if s['id'] == finding['source_id'])
        self.assertEqual(finding['source'], source)
        self.assertTrue(finding['locator'] and finding['limitations'])
        self.assertTrue(any(m['unit'] == 's' for m in finding['measurements']))

    def test_wrong_admission_remains_invalid(self):
        rid = self.send()
        receipt = self.post_wrong_admission(rid)
        request = self.trace()['requests'][0]
        self.assertEqual(receipt['release_digest'], self.sha)
        self.assertEqual(request['report_status'], 'invalid')
        self.assertIsNone(request['admitted_release_digest'])
        self.assertNotIn('results', request['report'])
        self.assertTrue(request['report']['problems'])

    def test_request_identity_is_bound_to_sealed_run(self):
        rid = self.send()
        with closing(sqlite3.connect(self.home / 'factory.sqlite')) as db:
            db.row_factory = sqlite3.Row
            row = dict(db.execute('SELECT * FROM observations WHERE obs_id=?', (rid + ':request',)).fetchone())
            values = json.loads(row['values'])
            row['values'] = json.dumps({**values, 'run_id': '0' * 24})
            trace = reader['Trace'](db, self.home, 'factory-run', True)
            with self.assertRaisesRegex(ValueError, 'sealed run or package'):
                trace.request(row, None, {})

    def test_queue_attempt_and_native_scope(self):
        self.task['tests'] = [dict(id='parity', arms=['C3'], check='gate_unset_parity')]
        legacy = self.send(release=False, key='without-release')
        rid = self.send()
        self.agent.accept(rid)
        self.agent.admit(rid)
        attempt = self.store.create_attempt('factory-run', dict(kind='lab', idem_key=rid + ':parity:C3',
                                                                fingerprint='f', request={}))
        aid = attempt['attempt_id']
        self.store.transition_attempt('factory-run', aid, 'running')
        self.store.transition_attempt('factory-run', aid, 'failed')
        self.store.put_artifact('factory-run', aid + ':log', b'raw', 'text/plain', aid)
        self.store.append_observation('factory-run', dict(obs_id=aid + ':observation', kind='lab_result',
                                      host_run=dict(attempt_id=aid), source_artifacts=[aid + ':log'],
                                      values=dict(execution_outcome='measurement_failed')))
        self.store.create_attempt('another-run', dict(kind='lab', idem_key='local', fingerprint='f', request={}))
        result = dict(attempt_id=aid, state='failed', execution_outcome='measurement_failed')
        body, files = QueueAdapter.build_report({'lab_task': self.task},
                            [dict(test='parity', arm='C3', mode='single', result=result)], self.root)
        self.agent.report(rid, body, files)
        self.assertTrue(self.manager.report('factory-run', rid)['valid'])
        trace = self.trace()
        requests = {r['request_id']: r for r in trace['requests']}
        self.assertIsNone(requests[legacy]['release_digest'])
        record = requests[rid]
        self.assertEqual(record['admitted_release_digest'], self.sha)
        self.assertEqual(record['report']['outcome'], 'partial')
        self.assertEqual(record['report']['trials'][0]['attempt_id'], aid)
        self.assertEqual(record['report']['trials'][0]['native_attempt_id'], aid)
        self.assertEqual(record['report']['trials'][0]['outcome'], 'measurement_failed')
        self.assertEqual([t['attempt_id'] for t in trace['native_trials']], [aid])
        self.assertEqual(trace['native_trials'][0]['evidence'][0]['artifact_id'], aid + ':log')
        self.assertIsNone(trace['native_trials'][0]['release_digest'])


@unittest.skipUnless(os.name == 'posix', 'Uses the Linux Factory writers and service signal handling')
class M2ObserverTest(M2Fixture):
    def setUp(self):
        super().setUp()
        self.scheduler = self.root / 'factory-scheduler'
        self.scheduler.mkdir()
        self.workspace = self.root / 'rsi-state'
        self.command = ['node', str(HERE.parents[1] / 'rsi/cli/index.js')]
        self.options = ['--workspace', str(self.workspace)]
        self.observe = [*self.command, 'observe', *self.options, '--home', str(self.scheduler),
                        '--python', sys.executable, '--poll-ms', '250']

    def start_observer(self):
        process = subprocess.Popen(self.observe, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

        self.addCleanup(cleanup)
        return process

    def stop_observer(self, process):
        process.terminate()
        _, error = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, error)

    def wait_status(self, process, predicate):
        deadline = time.monotonic() + 15
        state = error = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                _, stderr = process.communicate()
                self.fail(f'Observer stopped with code {process.returncode}: {stderr}')
            status = subprocess.run([*self.command, 'status', *self.options],
                                    capture_output=True, text=True, timeout=5)
            if status.returncode == 0:
                state = json.loads(status.stdout)['observer']
                if predicate(state):
                    return state
            else:
                error = status.stderr
            time.sleep(0.05)
        self.fail(f'Observer did not reach the expected status: {state!r}; status error: {error!r}')

    def packets(self):
        uri = (self.workspace / 'observer.sqlite').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute('SELECT request_id, id, record_sha256, packet FROM reports').fetchall()
        packets = {}
        for request_id, id_, record_sha, packet in rows:
            self.assertNotIn(request_id, packets, 'A report was stored more than once')
            self.assertEqual(hashlib.sha256(packet.encode()).hexdigest(), record_sha)
            packets[request_id] = (dict(id=id_, sha256=record_sha), json.loads(packet))
        return packets

    def test_service_discovers_new_scheduler_runs_and_resumes_at_report_granularity(self):
        process = self.start_observer()
        idle = self.wait_status(process, lambda s: s['last_poll_at'] is not None)
        self.assertEqual(idle['processed_reports'], 0)
        self.assertIsNone(idle['last_discovered_run'])
        self.assertEqual(idle['discovered_runs'], 0)
        self.assertIsNone(idle['last_processed_run'])
        self.assertIsNone(idle['last_processed_report'])
        self.assertIsNone(idle['last_error'])

        self.create_factory(self.scheduler / 'sched-20261202T120000Z-abcdef')
        discovered = self.wait_status(process, lambda s: s['last_discovered_run'] == self.run_id)
        self.assertEqual(discovered['discovered_runs'], 1)
        self.assertEqual(discovered['processed_reports'], 0)
        self.assertIsNone(discovered['last_processed_run'])

        first = self.send()
        self.measure(first, ingest=False)
        baseline = self.wait_status(process, lambda s: s['last_poll_at'] is not None)
        mailbox_only = self.wait_status(process, lambda s: s['last_poll_at'] > baseline['last_poll_at'])
        self.assertEqual(mailbox_only['processed_reports'], 0)
        self.assertTrue(self.manager.report('factory-run', first)['valid'])
        index_before = {p.name: p.read_bytes() for p in self.home.glob('factory.sqlite*')}

        state = self.wait_status(process, lambda s: s['processed_reports'] == 1)
        self.assertEqual({p.name: p.read_bytes() for p in self.home.glob('factory.sqlite*')}, index_before)
        ref, packet = self.packets()[first]
        report = state['last_processed_report']
        self.assertEqual(state['last_processed_run'], self.run_id)
        self.assertEqual(report['request_id'], first)
        self.assertEqual(report['observation_id'], first + ':report')
        self.assertEqual(report['record_ref'], ref)
        self.assertEqual(packet['source_home'], str(self.home))
        self.assertEqual(packet['report_status'], 'valid')
        self.assertEqual(packet['outcome'], 'completed')
        self.assertEqual(packet['result_count'], 1)
        self.assertEqual(packet['result_pointers'], ['/body/results/0'])
        self.assertNotIn('results', packet)
        self.assertEqual(packet['artifact']['sha256'], report['sha256'])
        self.assertEqual(packet['artifact']['verification'], 'sha256')
        self.assertEqual(hashlib.sha256((self.home / packet['artifact']['location']).read_bytes()).hexdigest(),
                         report['sha256'])
        self.assertIn(hashlib.sha256(self.samples.read_bytes()).hexdigest(),
                      [source['sha256'] for source in packet['evidence']])
        self.stop_observer(process)

        damaged = self.send(key='damaged')
        self.measure(damaged)
        damaged_artifact = self.store.read_artifact('factory-run', damaged + ':report.json')
        damaged_path = self.home / damaged_artifact['location']
        original = damaged_path.read_bytes()
        damaged_path.write_bytes(original.replace(b'two samples', b'bad samples'))
        self.assertNotEqual(damaged_path.read_bytes(), original)

        process = self.start_observer()
        fault = self.wait_status(process, lambda s: s['last_error'] is not None)
        self.assertEqual(fault['last_error']['run_id'], self.run_id)
        self.assertEqual(fault['last_error']['observation_id'], damaged + ':report')
        self.assertIn('SHA-256 mismatch', fault['last_error']['message'])
        self.assertEqual(fault['processed_reports'], 1)
        self.assertEqual(fault['last_processed_report'], report)
        self.assertEqual(fault['pending_reports'], 1)
        self.assertEqual(self.packets(), {first: (ref, packet)})

        later = self.send(key='later')
        self.measure(later)
        state = self.wait_status(process, lambda s: s['processed_reports'] == 2)
        self.assertEqual(state['last_processed_run'], self.run_id)
        self.assertEqual(state['discovered_runs'], 1)
        self.assertEqual(state['last_processed_report']['request_id'], later)
        self.assertEqual(state['pending_reports'], 1)
        self.assertEqual(set(self.packets()), {first, later})

        damaged_path.write_bytes(original)
        once = subprocess.run([*self.observe, '--once'], capture_output=True, text=True, timeout=15)
        self.assertEqual(once.returncode, 0, once.stderr)
        state = json.loads(once.stdout)['observer']
        self.assertEqual(state['processed_reports'], 3)
        self.assertEqual(state['last_processed_report']['request_id'], damaged)
        self.assertEqual(state['pending_reports'], 0)
        self.assertEqual(set(self.packets()), {first, later, damaged})
        self.assertEqual(self.packets()[first], (ref, packet))

        invalid = self.send(key='invalid-admission')
        self.post_wrong_admission(invalid)
        state = self.wait_status(process, lambda s: s['processed_reports'] == 4)
        self.assertEqual(state['last_processed_report']['request_id'], invalid)
        self.assertEqual(state['pending_reports'], 0)
        _, invalid_packet = self.packets()[invalid]
        self.assertEqual(invalid_packet['report_status'], 'invalid')
        self.assertIsNone(invalid_packet['admitted_release_digest'])
        self.assertIsNone(invalid_packet['outcome'])
        self.assertEqual(invalid_packet['result_pointers'], [])

        self.store.create_task(dict(task_id='second-factory-run', objective='Discover a task with no report'))
        second_run = hashlib.sha256((self.origin + '\0second-factory-run').encode()).hexdigest()[:24]
        state = self.wait_status(process, lambda s: s['last_discovered_run'] == second_run)
        self.assertEqual(state['discovered_runs'], 2)
        self.assertEqual(state['last_processed_run'], self.run_id)
        self.assertEqual(state['processed_reports'], 4)
        self.stop_observer(process)


if __name__ == '__main__':
    unittest.main()
