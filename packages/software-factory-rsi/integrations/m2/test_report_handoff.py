"""Exercise report handoff across process restarts with the real Factory and observer writers."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from test_trace import HERE, M2Fixture


PACKAGE = HERE.parents[1]
POLL = """
import {ReportHandoff} from './operations/report-handoff.mjs';
import {openWorkspace} from './operations/workspace.mjs';
const [directory, epoch, now] = process.argv.slice(1);
const {controller, config} = openWorkspace(directory);
const handoff = new ReportHandoff(directory);
controller.now = () => Number(now);
try {
  await handoff.poll(controller, config, epoch);
  const events = type => controller.store.events({type}).map(event => event.payload);
  console.log(JSON.stringify({status:handoff.status(), received:events('factory_report_received'),
    decisions:events('factory_report_decision')}));
} finally {
  handoff.close();
  controller.store.close();
}
"""


def snapshot(*directories):
    return {path: hashlib.sha256(path.read_bytes()).hexdigest() for directory in directories
            for path in directory.rglob('*') if path.is_file()}


class ReportHandoffTest(M2Fixture):
    standalone = False
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.scheduler = self.root / 'scheduler'
        self.origin_root = '/studio/factory-scheduler'
        if self.standalone:
            self.scheduler = self.root / 'cc-targets' / 'crossbuild' / 'factory'
            self.origin_root = str(self.scheduler)
            self.create_factory(self.scheduler, origin=self.origin_root)
        else:
            self.create_factory(self.scheduler / 'sched-example', origin=self.origin_root + '/sched-example')
        self.observer = self.root / 'observer'
        self.ops = self.root / 'operations'
        self.view = self.ops / 'view'
        self.view.mkdir(parents=True)
        self.epoch = 'test-start'
        self.now = int(datetime.now(timezone.utc).timestamp() * 1000)
        self.environment = dict(os.environ, RSI_REPORT_PYTHON=sys.executable,
                                FACTORY_LAB_MANAGER_URL='http://127.0.0.1:1', FACTORY_LAB_MAILBOX='',
                                FACTORY_LAB_TOKEN='', FACTORY_LAB_TOKEN_FILE='')
        checkout = self.root / 'readable-factory'
        checkout.mkdir()
        (checkout / 'README.md').write_text('# Factory fixture\n', encoding='utf-8')
        self.node('rsi/cli/index.js', 'init', '--factory', checkout, '--workspace', self.ops / 'controller')

    def node(self, *args):
        result = subprocess.run(['node', *map(str, args)], cwd=PACKAGE, env=self.environment,
                                text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def observe(self):
        factory_and_mailbox = snapshot(self.scheduler, self.root / 'mailbox')
        status = self.node('rsi/cli/index.js', 'observe', '--workspace', self.observer, '--home', self.scheduler,
                           '--origin-home', self.origin_root, '--once', '--python', sys.executable)['observer']
        self.assertEqual(snapshot(self.scheduler, self.root / 'mailbox'), factory_and_mailbox)
        self.assertIsNone(status['last_error'])
        self.assertEqual(status['last_discovered_run'], self.run_id)
        return status

    def poll_in_new_process(self):
        timestamp = self.now
        self.now += 70_000  # Make the next process recheck the same receipt after its retry delay.
        now = datetime.fromtimestamp(timestamp / 1000, timezone.utc).isoformat()
        binding = dict(root=str(self.scheduler), origin_root=self.origin_root)
        source = dict(binding, mount=str(self.scheduler), journal=str(self.observer / 'observer.sqlite'),
                      observerWorkspace=str(self.observer), python=sys.executable)
        topology = dict(at=now, topology_epoch=self.epoch, studios=[dict(binding, active=True, runs=[self.run_id])],
                        observers=[dict(binding, read_only=True, running=True, runs=[dict(id=self.run_id)])])
        if self.standalone:
            source['standalone_observer'] = 'crossbuild'
            topology['studios'] = []
            topology['observers'][0].update(service='crossbuild', standalone_run=self.run_id)
        for name, record in [('status.json', topology), ('report-sources.json', dict(epoch=self.epoch, discovered=now,
                                                                                   sources=[source]))]:
            (self.view / name).write_text(json.dumps(record), encoding='utf-8')
        upstream = (self.scheduler, self.observer, self.root / 'mailbox')
        before = snapshot(*upstream)
        result = self.node('--input-type=module', '--eval', POLL, self.ops, self.epoch, timestamp)
        self.assertEqual(snapshot(*upstream), before)
        self.assertIsNone(result['status']['error'])
        return result

    def test_pending_report_arrives_offline_and_restarts_do_not_replay(self):
        first = self.send()
        self.assertEqual(self.observe()['processed_reports'], 0)
        pending = self.poll_in_new_process()
        self.assertEqual(pending['status']['counts'], {'waiting_report': 1})
        self.assertEqual(pending['status']['items'][0]['request_id'], first)
        self.assertEqual(pending['received'], [])
        self.assertEqual(pending['decisions'], [])

        # The first handoff process has exited and the Lab may deliver while RSI is offline.
        second = self.send(key='later')
        self.measure(first)
        self.store.advance_decision('factory-run', 0, dict(action=dict(type='accept')))
        observed_first = self.observe()['last_processed_report']
        report = self.store.read_artifact('factory-run', first + ':report.json')
        artifact = self.home / report['location']
        authentic_bytes = artifact.read_bytes()
        # Valid JSON with a different digest must not produce a decision.
        corrupt_bytes = authentic_bytes.replace(b'"p512"', b'"p513"', 1)
        self.assertNotEqual(corrupt_bytes, authentic_bytes)
        artifact.write_bytes(corrupt_bytes)
        try:
            mismatch = self.poll_in_new_process()
            self.assertEqual(mismatch['status']['counts'], {'rejected': 1, 'waiting_report': 1})
            rejected, = [item for item in mismatch['status']['items'] if item['status'] == 'rejected']
            self.assertEqual(rejected['request_id'], first)
            self.assertIn('does not corroborate', rejected['reason'])
            self.assertEqual(mismatch['received'], [])
            self.assertEqual(mismatch['decisions'], [])
        finally:
            artifact.write_bytes(authentic_bytes)
        accepted = self.poll_in_new_process()
        self.assertEqual(accepted['status']['counts'], {'observed': 1, 'waiting_report': 1})
        self.assertEqual([row['request_id'] for row in accepted['received']], [first])
        self.assertEqual(accepted['received'][0]['receipt_ref'], observed_first['record_ref'])
        self.assertEqual(accepted['received'][0]['report_sha256'], observed_first['sha256'])
        self.assertEqual(accepted['received'][0]['release_digest'], self.sha)
        decision = accepted['decisions'][0]['decision']
        self.assertIsNone(decision['reason'])
        self.assertIsNone(decision['engine_evidence']['missing_input'])
        self.assertNotIn('opportunity_refs', decision)  # A standalone report opens an investigation.
        self.assertEqual(self.poll_in_new_process(), accepted)

        self.post_wrong_admission(second)
        observed_second = self.observe()['last_processed_report']
        rejected = self.poll_in_new_process()
        self.assertEqual(rejected['status']['counts'], {'observed': 1, 'rejected': 1})
        self.assertEqual([row['request_id'] for row in rejected['received']], [first, second])
        self.assertEqual(rejected['received'][1]['receipt_ref'], observed_second['record_ref'])
        self.assertEqual([row['decision']['status'] for row in rejected['decisions']], ['observed', 'rejected'])
        self.assertEqual(self.poll_in_new_process(), rejected)
        self.assertEqual(set(self.manager.mailbox.requests()), {first, second})
        for request in (first, second):
            messages = self.manager.mailbox.thread(request)['messages']
            self.assertEqual([message['type'] for message in messages if message['sender'] == 'factory'], ['request'])


class StandaloneReportHandoffTest(ReportHandoffTest):
    standalone = True


if __name__ == '__main__':
    unittest.main()
