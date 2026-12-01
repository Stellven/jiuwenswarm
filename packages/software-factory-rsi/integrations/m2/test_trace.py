"""Offline compatibility tests using the real M2 Factory and Lab Manager writers (Linux)."""
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3]))
from jiuwenswarm.factory.lab_agent import LabAgent, QueueAdapter
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store

trace_run = runpy.run_path(str(HERE / 'trace.py'))['trace_run']


class M2TraceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'factory'
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.create_task(dict(task_id='factory-run', objective='exercise the observation interface',
                                    contract_id='star-deepseek-v2'))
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
        self.origin = '/original/factory'
        self.run_id = hashlib.sha256((self.origin + '\0factory-run').encode()).hexdigest()[:24]

    def send(self, *, release=True, key='first'):
        package = self.manager.compose('factory-run', self.task, release=self.sha if release else None)
        return self.manager.send('factory-run', package['package_id'], key)['request_id']

    def trace(self, verify=True):
        return trace_run(self.home, self.run_id, self.origin, verify)

    def measure(self, rid):
        self.agent.accept(rid)
        self.assertEqual(self.agent.admit(rid)['decision'], 'admitted')
        self.agent.report(rid, dict(outcome='completed', summary='two samples',
                                    results=[dict(test_id='timing', arm='C3', request='p512', metric='client_ttft_ms',
                                                  unit='ms', samples=[2.0, 3.0])]), {'samples': self.samples})
        self.assertTrue(self.manager.report('factory-run', rid)['valid'])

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
        self.agent.accept(rid)
        receipt = self.agent.admit(rid)
        body = self.agent.complete_report(rid, dict(outcome='failed', summary='stopped',
                    not_run=[dict(test_id='timing', reason='stopped')]), [])
        body['admission'] = dict(body['admission'], release_digest='0'*64)
        self.manager.mailbox.post(rid, 'lab', 'report', body, [])
        self.assertFalse(self.manager.report('factory-run', rid)['valid'])
        request = self.trace()['requests'][0]
        self.assertEqual(receipt['release_digest'], self.sha)
        self.assertEqual(request['report_status'], 'invalid')
        self.assertIsNone(request['admitted_release_digest'])
        self.assertNotIn('results', request['report'])
        self.assertTrue(request['report']['problems'])

    def test_queue_attempt_and_native_scope(self):
        self.task['tests'] = [dict(id='parity', arms=['C3'], check='gate_unset_parity')]
        legacy = self.send(release=False)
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


if __name__ == '__main__':
    unittest.main()
