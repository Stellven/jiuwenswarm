import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

from provider_transport import metered_provider


class ReceiptTest(unittest.TestCase):
    def test_transport(self):
        for scenario in ('success', 'missing', 'denied', 'pc_failed', 'pc_missing_cached', 'pc_pre_dispatch', 'pc_unproven_zero'):
            with self.subTest(scenario=scenario):
                observed = []
                confirmed = []

                class Upstream(BaseHTTPRequestHandler):
                    def log_message(self, *args):
                        pass

                    def do_POST(self):
                        self.rfile.read(int(self.headers['Content-Length']))
                        observed.append(self.path)
                        data = {'id': 'completion-1'}
                        if scenario == 'success':
                            data['usage'] = {'prompt_tokens': 10, 'completion_tokens': 5}
                        if scenario.startswith('pc_'):
                            data['id'] = self.headers['X-RSI-Provider-Invocation']
                            data['usage'] = {'prompt_tokens': 10, 'completion_tokens': 5}
                            if scenario == 'pc_failed':
                                data['usage']['prompt_tokens_details'] = {'cached_tokens': 3}
                            if scenario in ('pc_pre_dispatch', 'pc_unproven_zero'):
                                data['usage'] = {'prompt_tokens': 0, 'completion_tokens': 0,
                                                 'prompt_tokens_details': {'cached_tokens': 0}}
                                if scenario == 'pc_pre_dispatch':
                                    data.update(provider_state='not_dispatched', proof='cli_spawn_unavailable')
                        body = json.dumps(data).encode()
                        self.send_response(409 if scenario=='pc_pre_dispatch' else 502 if scenario in ('pc_failed','pc_unproven_zero') else 200)
                        self.send_header('Content-Length', str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                with HTTPServer(('127.0.0.1', 0), Upstream) as upstream:
                    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
                    thread.start()
                    try:
                        config = dict(timeout_ms=5000, context_limit=2000, rounds=1, token_limit=5000)
                        pc = scenario.startswith('pc_')
                        if pc:
                            config['provider'] = 'pc-subscription'
                        intents = []
                        outcomes = []

                        def started(index, wire_id):
                            intents.append((index, wire_id))
                            return True

                        def confirmed_call(index, receipt, wire_id=None, outcome=None, proof=None):
                            confirmed.append(receipt)
                            outcomes.append(outcome)
                            if pc:
                                self.assertEqual((index, wire_id), intents[-1])
                                self.assertEqual(proof, 'cli_spawn_unavailable' if scenario=='pc_pre_dispatch' else None)

                        with metered_provider(f'http://127.0.0.1:{upstream.server_port}/v1', 'key', 'fixture', config,
                                              lambda: scenario != 'denied', confirmed_call, started if pc else None) as route:
                            key, url, ledger = route
                            def call():
                                return requests.post(url + '/chat/completions', headers={'Authorization': 'Bearer ' + key},
                                                     json={'model': 'fixture', 'messages': []}, timeout=3).status_code
                            self.assertEqual(call(), {'success': 200, 'missing': 502, 'denied': 403, 'pc_failed': 502, 'pc_missing_cached': 502, 'pc_pre_dispatch': 502, 'pc_unproven_zero': 502}[scenario])
                            self.assertEqual(call(), 403)
                            self.assertEqual(ledger['started'], len(observed))
                            self.assertEqual(ledger['calls'], confirmed)
                            self.assertEqual(len(confirmed), int(scenario in ('success', 'pc_failed', 'pc_pre_dispatch')))
                            if pc:
                                self.assertEqual(len(intents), 1)
                            if scenario == 'pc_failed':
                                self.assertEqual(confirmed[0]['cached_input_tokens'], 3)
                                self.assertEqual(outcomes, ['failed'])
                            if scenario == 'pc_pre_dispatch':
                                self.assertEqual(outcomes, ['not_dispatched'])
                                self.assertEqual(confirmed[0], {'input_tokens': 0, 'cached_input_tokens': 0, 'output_tokens': 0})
                            self.assertEqual(len(observed), int(scenario != 'denied'))
                    finally:
                        upstream.shutdown()
                        thread.join()


if __name__ == '__main__':
    unittest.main()
