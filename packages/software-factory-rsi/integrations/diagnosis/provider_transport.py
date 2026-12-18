"""Meter actual RSI agent completions across SDK retries and tool rounds."""
import hmac
import json
import secrets
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

PC_PRE_DISPATCH = {'subscription_preflight_failed', 'pc_deadline_exhausted', 'cli_spawn_unavailable',
                   'bridge_request_rejected', 'pc_node_spawn_unavailable'}


@contextmanager
def metered_provider(base_url, api_key, model, config, authorized, confirmed, started=None):
    deadline = time.monotonic() + config['timeout_ms'] / 1000
    client_key = secrets.token_urlsafe(32)
    endpoint = base_url.rstrip('/') + '/chat/completions'
    ledger = {'started': 0, 'calls': [], 'rounds': config['rounds'], 'failed': False}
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
                if size > config['context_limit']:
                    ledger['denial'] = 'provider_context_limit'
                    return self.reject(413, 'Model request exceeds its authorized wire size')
                if size <= 0:
                    raise ValueError()
                payload = json.loads(self.rfile.read(size))
                if payload['model'] != model or payload.get('stream'):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                ledger['denial'] = 'provider_request_invalid'
                return self.reject(400, 'Expected a bounded non-streaming model request')
            calls = ledger['calls']
            spent = sum(r['input_tokens'] + r['output_tokens'] for r in calls)
            # A routed model can add its own instructions beyond the local request body.
            estimated_input = max(size, max((r['input_tokens'] for r in calls), default=0))
            remaining = deadline - time.monotonic()
            if (ledger['failed'] or ledger['started'] != len(calls) or len(calls) >= config['rounds'] or remaining < 1
                    or spent + estimated_input + 2048 > config['token_limit'] or not authorized()):
                ledger['denial'] = 'provider_allowance_denied'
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
            wire_id = uuid.uuid4().hex
            index = ledger['started'] + 1
            if started is not None and not started(index, wire_id):
                ledger['denial'] = 'provider_intent_unconfirmed'
                return self.reject(403, 'Model invocation intent not recorded')
            ledger['started'] = index
            pc = config.get('provider') == 'pc-subscription'
            try:
                headers = {'Authorization': 'Bearer ' + api_key, 'X-RSI-Provider-Invocation': wire_id}
                if pc:
                    headers['X-RSI-Provider-Timeout-Ms'] = str(max(1, int((deadline - time.monotonic()) * 1000)))
                with requests.Session() as session:
                    session.trust_env = not pc
                    response = session.post(endpoint, headers=headers, json=payload, timeout=remaining, allow_redirects=False)
                if not pc:
                    response.raise_for_status()
                data = response.json()
                usage = data['usage']
                details = usage.get('prompt_tokens_details') or {}
                receipt = dict(input_tokens=usage['prompt_tokens'], output_tokens=usage['completion_tokens'],
                               cached_input_tokens=details['cached_tokens'] if pc else details.get('cached_tokens', 0))
                request_id = data['id']
                proof = data.get('proof')
                zero = (pc and response.status_code == 409 and data.get('provider_state') == 'not_dispatched'
                        and isinstance(proof, str) and proof in PC_PRE_DISPATCH and not any(receipt.values()))
                if (not isinstance(request_id, str) or not request_id or request_id in request_ids
                        or (pc and request_id != wire_id)
                        or any(type(v) is not int or v < 0 for v in receipt.values())
                        or (not zero and not receipt['input_tokens']) or receipt['cached_input_tokens'] > receipt['input_tokens']):
                    raise ValueError('Invalid usage')
                request_ids.add(request_id)
                calls.append(receipt)
                ok = response.status_code == 200
                if started is None:
                    confirmed(index, receipt)
                else:
                    confirmed(index, receipt, wire_id, 'not_dispatched' if zero else 'completed' if ok else 'failed', proof if zero else None)
                if not ok:
                    ledger['failed'] = True
                    return self.reject(502, 'Upstream model completion failed with confirmed usage')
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
