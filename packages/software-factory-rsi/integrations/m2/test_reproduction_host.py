"""Exercise the PC controller CLI, read-only observer and real M2 HTTP Lab Manager on loopback."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from test_trace import HERE
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_http import serve
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class ReproductionHostTest(unittest.TestCase):
    def test_decode_report_after_controller_exit_and_observer_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            self.run_scenario(Path(temp), 'decode_tokens_per_second')

    def test_ttft_request_with_a_measured_decode_guard_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            self.run_scenario(Path(temp), 'client_ttft_ms')

    def run_scenario(self, root, primary):
        decode = primary == 'decode_tokens_per_second'
        home, observer, controller, source = [root / name for name in ('factory', 'observer', 'controller', 'source')]
        source.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=source, check=True)
        (source / 'cc.md').write_text('interface: sealed engine\n')
        subprocess.run(['git', 'add', 'cc.md'], cwd=source, check=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.test', 'commit', '-qm', 'fixture'],
                       cwd=source, check=True)
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=source, text=True).strip()
        mailbox = Mailbox(root / 'lab')
        agent = LabAgent(mailbox, 'spark-fixture', 'operator', 'spark-gb10')
        server = serve(root / 'lab', port=0, factory_token='fixture-producer', lab_token='fixture-lab', log=None)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        env = dict(os.environ, FACTORY_LAB_MANAGER_URL=f'http://127.0.0.1:{server.server_port}',
                   FACTORY_LAB_TOKEN='fixture-producer', FACTORY_LAB_TOKEN_FILE='', FACTORY_LAB_MAILBOX='')

        def cli(cmd, workspace, *args):
            proc = subprocess.run(['node', str(HERE.parents[1] / 'rsi/cli/index.js'), cmd, '--workspace', str(workspace),
                                   *map(str,args)], env=env, text=True, capture_output=True, timeout=90)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        def observe():
            return cli('observe', observer, '--home', home, '--once', '--python', sys.executable)['observer']

        def measure(request, speed):
            agent.accept(request)
            self.assertEqual(agent.admit(request)['decision'], 'admitted')
            agent.report(request, dict(outcome='completed', summary='Decode and correctness fixture',
                results=[dict(test_id='timing', arm='C3', request='p512', metric='decode_tokens_per_second',
                              unit='tokens/s', samples=[speed-1,speed,speed+1]),
                         dict(test_id='timing', arm='C3', request='p512', metric='client_ttft_ms',
                              unit='ms', samples=[9,11,10] if speed == 20 else [15,17,16])],
                checks=[dict(test_id='parity', check='gate_unset_parity', arm='C3', verdict='pass')]))

        cost = dict(spark_time_h=0.25, tokens=0, model_calls=0, hidden_loop_queries=0)
        def ref(name):
            return dict(id=name, sha256=sha(name))
        target = dict(kind='cc', id='engine-cc', paths=['cc.md'], factory_revision=revision,
                      target_ref=ref('engine'), headroom_minimum=0.1,
                      mandatory_checks=[dict(test_id='parity', check='gate_unset_parity')])
        selectors, run_ids = [], []
        pack = root / 'model.gguf'
        pack.write_bytes(b'GGUF' + bytes(512))
        home.mkdir()
        self.assertEqual(observe()['processed_reports'], 0)
        with Store(home) as store:
            manager = LabManager(store, mailbox, route='mailbox')
            for task in ['baseline', 'slow-one', 'slow-two', 'slow-three', 'reproduction']:
                store.create_task(dict(task_id=task, objective='decode fixture', contract_id='star-deepseek-v2'))
                release = manager.release(task, pack_files=[str(pack)])['release_digest']
                lab_task = dict(schema='factory.lab-task/1', lab_task_id='engine-performance',
                    purpose='Measure server decode throughput', contract=dict(id='star-deepseek-v2'),
                    arms=dict(C3=dict(subject='candidate')),
                    subjects=dict(candidate=dict(kind='native_build', identity=dict(executable_sha256=sha(
                        'baseline' if task == 'baseline' else 'parent')))),
                    tests=[dict(id='timing', arms=['C3'], requests=['p512'],
                                measure=['decode_tokens_per_second','client_ttft_ms']),
                           dict(id='parity', arms=['C3'], check='gate_unset_parity')])
                package = manager.compose(task, lab_task, release=release)
                run = sha(str(home) + '\0' + task)[:24]
                run_ids.append(run)
                if task == 'reproduction':
                    destination = dict(scheduler_home='.', task_id=task, run_id=run, package_id=package['package_id'],
                        package_sha256=store.read_artifact(task,package['artifact_id'])['sha256'], release_digest=release,
                        deadline='2098-01-01T00:00:00Z', guards=[
                            dict(test_id='timing', metric='client_ttft_ms', unit='ms', aggregation='median', maximum=20)
                            if decode else dict(test_id='timing', metric='decode_tokens_per_second', unit='tokens/s',
                                                aggregation='median', minimum=15)])
                    continue
                request = manager.send(task, package['package_id'], 'fixture')['request_id']
                measure(request, 20 if task == 'baseline' else 10)
                self.assertTrue(manager.report(task, request)['valid'])
                store.advance_decision(task, 0, dict(action=dict(type='accept')))
                selectors.append(dict(run_id=run, request_id=request, report_pointer='/body/results/0' if decode else '/body/results/1',
                    report_sha256=store.read_artifact(task, request + ':report.json')['sha256'],
                    contract_sha256=package['contract_sha256'], test_id='timing', arm='C3', request='p512',
                    quantity=primary, unit='tokens/s' if decode else 'ms', direction='higher' if decode else 'lower',
                    boundary='server_decode_after_first_token' if decode else 'client_send_to_first_streamed_token',
                    aggregation='median', profiler_attached=False,
                    lab=agent.identity, hardware_ref=ref('spark-one'), environment_ref=ref('env-one'),
                    workload_ref=ref('p512'), model_ref=ref('model'), protocol_ref=ref('after-first-warm')))
            self.assertEqual(observe()['processed_reports'], 4)
            cli('init', controller, '--factory', source)
            budget = root / 'budget.json'
            budget.write_text(json.dumps(dict(id='budget/test',expires_at='2099-01-01T00:00:00Z',autonomy_level_ceiling='A1',
                spark_time_h=4,tokens=100,model_calls=5,improver_share=0,concurrent_sessions=1,
                hidden_loop_queries=dict(per_session=0,lifetime=0))))
            cli('budget', controller, '--set', budget)
            cli('refresh', controller)
            destination['source'] = {k:selectors[1][k] for k in ('run_id','request_id','report_pointer')}
            destination['hardware_ref'] = ref('spark-one')
            destination['environment_ref'] = ref('env-one')
            review = root / 'review.json'
            review.write_text(json.dumps(dict(schema='software-factory-rsi/m2-opportunity-review/1',targets=[target],
                mapping=dict(schema='software-factory-rsi/m2-metric-mapping/1',measurements=[
                    dict(target_ref=target['target_ref'], measurement=s, baseline=selectors[0]) for s in selectors[1:]]),
                development_run_ids=run_ids, diagnosis_cost=cost, session_cost=cost, lab_reproduction=destination)))
            launched = cli('reproduce',controller,'--once','--home',home,'--observer-workspace',observer,
                           '--python',sys.executable,'--review',review)
            self.assertEqual(launched['status'],'running',launched)
            key, request = launched['key'], launched['job_id']
            # No RSI process is running while the Lab executes and posts its report.
            measure(request,10)
            store.advance_decision('reproduction',0,dict(action=dict(type='accept')))
            review.unlink()
            def resume():
                return cli('reproduce',controller,'--key',key,'--once','--python',sys.executable)
            self.assertEqual(resume()['status'],'awaiting_report')
            self.assertEqual(observe()['processed_reports'],5)
            result = resume()
            self.assertEqual(result['status'],'opened' if decode else 'no_attempt',result)
            proof_path = controller / 'artifacts' / (result['reproduction_ref']['sha256'] + '.json')
            proof = json.loads(proof_path.read_text())['payload']['content']
            self.assertEqual(proof['measurement']['metric']['quantity'],primary)
            self.assertEqual(proof['numeric_guards'][0]['passed'],decode)
            self.assertEqual(proof['numeric_guards'][0]['value'],16 if decode else 10)
            self.assertEqual(proof['measurement']['report_ref']['sha256'],result['report_sha256'])
            self.assertEqual(resume()['assessment_ref'],result['assessment_ref'])
            self.assertEqual(result['job_id'],request)
            self.assertEqual([m['type'] for m in mailbox.thread(request)['messages']].count('request'),1)
            self.assertEqual(len(mailbox.requests()),5)
            state = cli('status',controller)
            self.assertEqual(state['budget']['spent'],cost)
            self.assertEqual(len(state.get('opportunityOpenings',{})),1 if decode else 0)
            self.assertEqual(len(state['reproductions']),1)
            self.assertEqual(state['reproductions'][0]['assessment_ref'],result['assessment_ref'])


if __name__ == '__main__':
    unittest.main()
