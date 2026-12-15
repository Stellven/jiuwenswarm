import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

from provider_transport import metered_provider


class ReceiptTest(unittest.TestCase):
    def test_transport(self):
        for scenario in ('success', 'missing', 'denied'):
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
                        body = json.dumps(data).encode()
                        self.send_response(200)
                        self.send_header('Content-Length', str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                with HTTPServer(('127.0.0.1', 0), Upstream) as upstream:
                    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
                    thread.start()
                    try:
                        config = dict(timeout_ms=5000, context_limit=2000, rounds=1, token_limit=5000)
                        with metered_provider(f'http://127.0.0.1:{upstream.server_port}/v1', 'key', 'fixture', config,
                                              lambda: scenario != 'denied', lambda i, r: confirmed.append(r)) as route:
                            key, url, ledger = route
                            def call():
                                return requests.post(url + '/chat/completions', headers={'Authorization': 'Bearer ' + key},
                                                     json={'model': 'fixture', 'messages': []}, timeout=3).status_code
                            self.assertEqual(call(), {'success': 200, 'missing': 502, 'denied': 403}[scenario])
                            self.assertEqual(call(), 403)
                            self.assertEqual(ledger['started'], len(observed))
                            self.assertEqual(ledger['calls'], confirmed)
                            self.assertEqual(len(confirmed), int(scenario == 'success'))
                            self.assertEqual(len(observed), int(scenario != 'denied'))
                    finally:
                        upstream.shutdown()
                        thread.join()


if __name__ == '__main__':
    unittest.main()
