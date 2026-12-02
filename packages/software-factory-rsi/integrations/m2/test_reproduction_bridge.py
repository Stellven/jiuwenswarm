"""Linux integration checks with real Factory evidence, HTTP mailbox and Lab Agent."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import subprocess
import sys
import threading
from unittest.mock import patch
import unittest

from test_trace import HERE, M2Fixture
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox, serve
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import NotFound, PersistenceFailed
from reproduction_bridge import execute


class ReproductionBridgeTest(M2Fixture):
    def setUp(self):
        super().setUp()
        self.create_factory(self.root / 'factory', origin='/producer/sched-reproduction')
        self.task['tests'].append(dict(id='parity', arms=['C3'], check='gate_unset_parity'))
        self.task['constraints'] = dict(wall_clock_s=300)
        self.package = self.manager.compose('factory-run', self.task, release=self.sha)
        artifact = self.store.read_artifact('factory-run', self.package['artifact_id'])
        server = serve(self.root / 'remote', port=0, factory_token='test-factory-token',
                       lab_token='test-lab-token', log=None)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}'
        self.env = {'FACTORY_LAB_MANAGER_URL': self.url, 'FACTORY_LAB_MAILBOX': '',
                    'FACTORY_LAB_TOKEN': 'test-factory-token', 'FACTORY_LAB_TOKEN_FILE': ''}
        env_patch = patch.dict(os.environ, self.env)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.lab_mailbox = RemoteMailbox(self.url, 'test-lab-token', cache=self.root / 'lab-cache')
        self.lab = LabAgent(self.lab_mailbox, 'test-lab', 'operator', 'spark-gb10')
        self.state_directory = self.root / 'lab-producer'
        self.input = dict(factory_home=str(self.home), origin_home=self.origin, run_id=self.run_id,
                          state_directory=str(self.state_directory),
                          task_id='factory-run', source_run_id='7'*24, package_id=self.package['package_id'],
                          package_sha256=artifact['sha256'], contract_sha256=self.package['contract_sha256'],
                          release_digest=self.sha, arm='C3', metric='client_ttft_ms', test_id='timing',
                          request='p512', mandatory_checks=[dict(test_id='parity', check='gate_unset_parity')],
                          idem_key='reproduction-1', spark_time_h=0.25,
                          endpoint_sha256=hashlib.sha256(self.url.encode()).hexdigest())

    def cli(self, operation, *, env=None, error=None, **overrides):
        result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(HERE / 'reproduction_bridge.py')],
                                input=json.dumps(dict(self.input, operation=operation, **overrides)), text=True,
                                capture_output=True, env=env or os.environ.copy(), timeout=30)
        if error:
            self.assertEqual(result.returncode, 1)
            self.assertIn(error, result.stderr)
            self.assertFalse(result.stdout)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def finish(self, request_id, *, invalid=False):
        self.lab.accept(request_id)
        admission = self.lab.admit(request_id)
        self.assertEqual(admission['decision'], 'admitted')
        report = dict(outcome='completed', summary='measured',
                      results=[dict(test_id='timing', arm='C3', request='p512', metric='client_ttft_ms',
                                    unit='ms', samples=[2.0, 3.0])],
                      checks=[dict(test_id='parity', arm='C3', check='gate_unset_parity', verdict='pass')])
        if invalid:
            report['results'][0]['unit'] = 'wrong-unit'
            body = self.lab.complete_report(request_id, report, [])
            self.lab_mailbox.post(request_id, 'lab', 'report', body)
        else:
            self.lab.report(request_id, report, {'samples': self.samples})

    def test_preflight_is_read_only_and_requires_producer_authority(self):
        names = ('factory.sqlite', 'factory.sqlite-wal')
        before = [(self.home / name).read_bytes() for name in names]
        verified = self.cli('verify')
        self.assertEqual(verified['state'], 'verified')
        self.assertEqual(verified['source_home'], self.origin)
        self.assertEqual(verified['package']['sha256'], self.input['package_sha256'])
        self.assertEqual(verified['subject']['identity']['executable_sha256'], 'a'*64)
        self.assertEqual(len(verified['pack_sha256']), 64)
        self.assertIsNone(verified['workload_sha256'])
        self.assertEqual([(self.home / name).read_bytes() for name in names], before)
        self.assertFalse(self.state_directory.exists())
        self.assertEqual(self.lab_mailbox.requests(), [])
        self.cli('verify', request=None, error='selected workload request')
        self.cli('verify', source_run_id=self.run_id, error='distinct Factory run')
        self.cli('verify', package_sha256='0'*64, error='artifact digest')
        self.cli('verify', pack_sha256='0'*64, error='release pack or workload')
        self.cli('verify', spark_time_h=0.05, error='wall clock exceeds')
        self.cli('verify', mandatory_checks=[dict(test_id='timing', check='missing')],
                 error='mandatory check')
        self.cli('verify', guards=[dict(test_id='timing', arm='C3', metric='missing', request='p512')],
                 error='does not measure')
        self.cli('verify', env=dict(os.environ, FACTORY_LAB_TOKEN='test-lab-token'), error='producer role')
        self.cli('verify', env=dict(os.environ, FACTORY_LAB_MANAGER_URL='', FACTORY_LAB_MAILBOX=self.url),
                 error='configured remote')

    def test_producer_state_stays_outside_the_factory_home(self):
        self.cli('submit', state_directory=str(self.home / 'bad'), error='outside the Factory home')
        alias = self.root / 'alias'
        alias.symlink_to(self.home, target_is_directory=True)
        self.cli('lookup', state_directory=str(alias / 'bad'), error='outside the Factory home')
        self.assertFalse((self.home / 'bad').exists())
        self.assertEqual(self.lab_mailbox.requests(), [])

    def test_same_key_concurrent_send_and_validated_idempotent_ingest(self):
        self.assertEqual(self.cli('lookup')['state'], 'not_found')
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = [future.result() for future in [pool.submit(self.cli, 'submit'), pool.submit(self.cli, 'submit')]]
        request_id = a['request_id']
        self.assertEqual(a, b)
        self.assertEqual(self.lab_mailbox.requests(), [request_id])
        self.assertEqual([m['type'] for m in self.lab_mailbox.thread(request_id)['messages']], ['request'])
        self.cli('lookup', source_run_id='8'*24, error='bound to another reproduction')
        self.finish(request_id)
        reproduced = self.cli('lookup')
        self.assertEqual(reproduced, self.cli('lookup'))
        self.assertEqual(reproduced['report']['results'][0]['samples'], [2, 3])
        self.assertEqual(reproduced['report']['checks'][0]['verdict'], 'pass')
        self.assertTrue(reproduced['report']['valid'])
        artifact = reproduced['report']['artifact']
        self.assertEqual(hashlib.sha256((self.home / artifact['location']).read_bytes()).hexdigest(),
                         artifact['sha256'])
        self.assertEqual(self.trace()['requests'][0]['report_status'], 'valid')

    def test_lost_post_reply_and_lost_local_receipt_recover_without_republication(self):
        post = RemoteMailbox.post

        def lost_reply(mailbox, request_id, sender, kind, body=None, files=()):
            post(mailbox, request_id, sender, kind, body, files)
            raise RemoteError('simulated loss after the actual HTTP POST')

        with patch.object(RemoteMailbox, 'post', lost_reply):
            first_id = execute(dict(self.input, operation='submit'))['request_id']
        self.assertEqual(self.cli('lookup')['request_id'], first_id)
        self.lab.reject(first_id, 'Fixture completed')

        second_key = 'receipt-lost'
        with patch.object(LabManager, '_observation', side_effect=PersistenceFailed('receipt not written')):
            with self.assertRaises(PersistenceFailed):
                execute(dict(self.input, operation='submit', idem_key=second_key))
        second_id = (set(self.lab_mailbox.requests()) - {first_id}).pop()
        with self.assertRaises(NotFound):
            self.store.read('factory-run', second_id + ':request')
        self.assertEqual([m['type'] for m in self.lab_mailbox.thread(second_id)['messages']], ['request'])
        recovered = self.cli('lookup', idem_key=second_key)
        self.assertEqual(recovered['request_id'], second_id)
        self.assertEqual(recovered['state'], 'requested')
        self.assertIn(second_id, {request['request_id'] for request in self.trace()['requests']})
        for request_id in (first_id, second_id):
            posted = self.lab_mailbox.thread(request_id)['messages']
            self.assertEqual([m['type'] for m in posted if m['sender'] == 'factory'], ['request'])

    def test_invalid_report_is_retained_without_measurement(self):
        request_id = self.cli('submit')['request_id']
        self.finish(request_id, invalid=True)
        result = self.cli('lookup')
        self.assertEqual(result['state'], 'reported')
        self.assertFalse(result['report']['valid'])
        self.assertEqual(result['report']['results'], [])
        self.assertEqual(self.trace()['requests'][0]['report_status'], 'invalid')

    def test_resume_unpublished_package_with_the_same_key(self):
        fault = RemoteError('simulated interrupted transfer after package PUT')
        with patch.object(LabManager, '_push_release', side_effect=fault):
            with self.assertRaises(RemoteError):
                execute(dict(self.input, operation='submit'))
        [request_id] = self.lab_mailbox.requests()
        self.assertFalse(self.lab_mailbox.thread(request_id)['messages'])
        self.assertEqual(self.cli('lookup')['state'], 'not_found')
        self.assertFalse(self.lab_mailbox.thread(request_id)['messages'])
        self.assertEqual(self.cli('submit')['request_id'], request_id)
        self.assertEqual([m['type'] for m in self.lab_mailbox.thread(request_id)['messages']], ['request'])

    def test_factory_work_defers_a_fresh_reproduction(self):
        ordinary = LabManager(self.store, RemoteMailbox(self.url), route='mailbox')
        ordinary_id = ordinary.send('factory-run', self.input['package_id'], 'ordinary-test')['request_id']
        deferred = self.cli('submit')
        self.assertEqual(deferred['state'], 'deferred_busy')
        self.assertEqual(self.lab_mailbox.requests(), [ordinary_id])
        self.assertEqual([m['type'] for m in self.lab_mailbox.thread(ordinary_id)['messages']], ['request'])
        self.assertEqual(self.cli('lookup')['state'], 'not_found')
        self.finish(ordinary_id)
        resumed = self.cli('submit')
        self.assertEqual(resumed['request_id'], deferred['request_id'])
        self.assertEqual(resumed['state'], 'requested')


if __name__ == '__main__':
    unittest.main()
