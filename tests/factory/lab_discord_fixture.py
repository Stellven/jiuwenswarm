"""Local-only webhook fixture shared by Lab Manager boundary tests."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading


def _start_mock_discord(behavior: dict | None = None):
    """Start a local HTTP server mimicking Discord's Incoming Webhook endpoint."""
    state = behavior if behavior is not None else {}
    state.setdefault('received', [])
    state.setdefault('statuses', [])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            body = self.rfile.read(length)
            entry = {
                'path': self.path,
                'content_type': self.headers.get('Content-Type', ''),
                'user_agent': self.headers.get('User-Agent', ''),
                'body': body,
            }
            state['received'].append(entry)
            if state.get('entered') is not None:
                state['entered'].set()
            if state.get('release') is not None:
                state['release'].wait(10)
            code = state['statuses'].pop(0) if state['statuses'] else 200
            if entry['content_type'].startswith('multipart/'):
                message, _ = _parse_multipart(entry['content_type'], body)
            else:
                message = json.loads(body)
            embed_chars = 0
            for embed in message.get('embeds', []):
                embed_chars += len(embed.get('title', '')) + len(embed.get('description', ''))
                embed_chars += len(embed.get('footer', {}).get('text', ''))
                for field in embed.get('fields', []):
                    embed_chars += len(field['name']) + len(field['value'])
                    if len(field['name']) > 256 or not 0 < len(field['value']) <= 1024:
                        code = 400
            if embed_chars > 6000:
                code = 400
            if code == 429:
                payload = json.dumps({'message': 'rate limited', 'retry_after': 0.05}).encode('utf-8')
                self.send_response(429)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Retry-After', '0.05')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if code >= 400:
                payload = json.dumps({'message': f'simulated error on {self.path}'}).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            msg_id = f'9000000000000000{len(state["received"]):02d}'
            payload = json.dumps({'id': msg_id, 'channel_id': '1234567890'}).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{srv.server_port}/api/webhooks/111222333444/SUPER_SECRET_TOKEN_XYZ'
    return url, srv, state


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict, tuple[str, bytes] | None]:
    assert 'boundary=' in content_type
    boundary = content_type.split('boundary=', 1)[1].strip().strip('"').encode('ascii')
    chunks = body.split(b'--' + boundary)
    payload_json = None
    attachment = None
    for chunk in chunks:
        if b'\r\n\r\n' not in chunk:
            continue
        head, data = chunk.split(b'\r\n\r\n', 1)
        if data.endswith(b'\r\n'):
            data = data[:-2]
        head_str = head.decode('utf-8', errors='replace')
        if 'name="payload_json"' in head_str:
            payload_json = json.loads(data.decode('utf-8'))
        elif 'name="files[0]"' in head_str:
            fname = 'attachment.md'
            for line in head_str.splitlines():
                if 'filename=' in line:
                    for part in line.split(';'):
                        part = part.strip()
                        if part.startswith('filename='):
                            fname = part.split('=', 1)[1].strip().strip('"')
            attachment = (fname, data)
    assert payload_json is not None
    return payload_json, attachment
