"""Meter actual RSI agent completions across SDK retries and tool rounds."""
import hmac
import json
import secrets
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests


@contextmanager
def metered_provider(base_url, api_key, model, config, authorized, confirmed):
    deadline = time.monotonic() + config['timeout_ms'] / 1000
    client_key = secrets.token_urlsafe(32)
    endpoint = base_url.rstrip('/') + '/chat/completions'
    ledger = {'started': 0, 'calls': [], 'rounds': config['rounds']}
    request_ids = set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, data):
            raw = json.dumps(data, allow_nan=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def reject(self, status, message):
            self.reply(status, {'error': {'message': message}})

        def do_POST(self):
            if self.path != '/v1/chat/completions' or not hmac.compare_digest(
                    self.headers.get('Authorization', ''), 'Bearer ' + client_key):
                return self.reject(403, 'Unknown model route')
            try:
                size = int(self.headers.get('Content-Length', 0))
                if not 0 < size <= config['context_limit']:
                    raise ValueError()
                payload = json.loads(self.rfile.read(size))
                if payload['model'] != model or payload.get('stream'):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                return self.reject(400, 'Expected a bounded non-streaming model request')
            calls = ledger['calls']
            spent = sum(r['input_tokens'] + r['output_tokens'] for r in calls)
            # A routed model can add its own instructions beyond the local request body.
            estimated_input = max(size, max((r['input_tokens'] for r in calls), default=0))
            remaining = deadline - time.monotonic()
            if (ledger['started'] != len(calls) or len(calls) >= config['rounds'] or remaining < 1
                    or spent + estimated_input + 2048 > config['token_limit'] or not authorized()):
                return self.reject(403, 'Model allowance exhausted or awaiting receipt')
            # Leave the agent an opportunity to return an answer when another research round
            # would consume the grant. The agent still supplies every substantive field.
            if calls and (len(calls) + 1 == config['rounds']
                          or spent + 2 * (estimated_input + 2048) > config['token_limit']):
                final_tools = [t for t in payload.get('tools', [])
                               if t.get('function', {}).get('name') == 'submit_signal_diagnosis']
                if final_tools:
                    payload['tools'] = final_tools
                    payload['tool_choice'] = {'type': 'function', 'function': {'name': 'submit_signal_diagnosis'}}
                else:
                    payload.pop('tools', None)
                    payload.pop('tool_choice', None)
                payload['messages'].append({'role': 'system', 'content': 'Conclude this investigation now using the evidence already read. Return the requested final answer and identify any remaining uncertainty.'})
            ledger['started'] += 1
            try:
                response = requests.post(endpoint, headers={'Authorization': 'Bearer ' + api_key},
                                         json=payload, timeout=remaining, allow_redirects=False)
                response.raise_for_status()
                data = response.json()
                usage = data['usage']
                receipt = dict(input_tokens=usage['prompt_tokens'], output_tokens=usage['completion_tokens'],
                               cached_input_tokens=(usage.get('prompt_tokens_details') or {}).get('cached_tokens', 0))
                request_id = data['id']
                if (not isinstance(request_id, str) or not request_id or request_id in request_ids
                        or any(type(v) is not int or v < 0 for v in receipt.values())
                        or not receipt['input_tokens'] or receipt['cached_input_tokens'] > receipt['input_tokens']):
                    raise ValueError('Invalid usage')
                request_ids.add(request_id)
                calls.append(receipt)
                confirmed(len(calls), receipt)
            except (requests.RequestException, ValueError, KeyError, TypeError):
                return self.reject(502, 'Upstream model usage receipt unconfirmed')
            self.reply(200, data)

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield client_key, f'http://127.0.0.1:{server.server_port}/v1', ledger
        finally:
            server.shutdown()
            thread.join()
