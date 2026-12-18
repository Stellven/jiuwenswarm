"""Relay a private remote model endpoint to the PC subscription bridge over SSH stdio."""

import argparse
import hmac
import json
import os
from pathlib import Path, PurePosixPath
from queue import Empty, Full, Queue
import re
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer


MAX_BODY = 2 * 1024 * 1024
MAX_FRAME = 6 * 1024 * 1024
COMPLETION = '/v1/chat/completions'
HEALTH = '/healthz'
AUTH_HEADERS = ('authorization', 'x-rsi-provider-invocation', 'x-rsi-provider-timeout-ms')


def private_token(path):
    if os.name != 'nt' and path.stat().st_mode & 0o077:
        raise ValueError('Relay token file must be private to its owner')
    token = path.read_text(encoding='utf-8').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', token):
        raise ValueError('Expected a private relay token of 32 to 256 URL-safe characters')
    return token


def read_frame(source):
    frame = source.readline(MAX_FRAME + 1)
    if not frame:
        return None
    if not frame.endswith(b'\n') or len(frame) > MAX_FRAME:
        raise ValueError('Invalid relay frame size')
    return json.loads(frame)


def write_frame(destination, frame):
    data = json.dumps(frame, ensure_ascii=True, separators=(',', ':')).encode() + b'\n'
    if len(data) > MAX_FRAME:
        raise ValueError('Relay frame exceeds size limit')
    destination.write(data)
    destination.flush()


def serve(token_file):
    token = private_token(token_file)
    replies = Queue(maxsize=1)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, body):
            raw = json.dumps(body, separators=(',', ':')).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            if self.path == HEALTH:
                self.forward(None)
            else:
                self.respond(404, {'error': {'message': 'Unknown relay route'}})

        def do_POST(self):
            if self.path != COMPLETION:
                return self.respond(404, {'error': {'message': 'Unknown relay route'}})
            authorization = self.headers.get('authorization', '').encode()
            if not hmac.compare_digest(authorization, ('Bearer ' + token).encode()):
                return self.respond(401, {'error': {'message': 'Relay authentication required'}})
            self.connection.settimeout(10)
            try:
                size = int(self.headers.get('content-length', ''))
                if not 0 < size <= MAX_BODY or self.headers.get('transfer-encoding'):
                    raise ValueError('Invalid relay size')
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError('Expected object')
            except (ValueError, TimeoutError):
                return self.respond(400, {'error': {'message': 'Invalid completion request'}})
            self.forward(body)

        def forward(self, body):
            headers = {key: self.headers[key] for key in AUTH_HEADERS if key in self.headers}
            timeout = headers.get('x-rsi-provider-timeout-ms', '120000')
            if not re.fullmatch(r'[0-9]{1,8}', timeout):
                return self.respond(400, {'error': {'message': 'Invalid completion deadline'}})
            try:
                write_frame(sys.stdout.buffer, {'method': self.command, 'path': self.path,
                                               'headers': headers, 'body': body})
                result = replies.get(timeout=min(245, int(timeout) / 1000 + 5))
                if result is None:
                    raise ValueError('PC bridge disconnected')
                status = result['status']
                if type(status) is not int or not 200 <= status <= 599:
                    raise ValueError('Invalid bridge status')
                return self.respond(status, result['body'])
            except (Empty, KeyError, TypeError, ValueError, BrokenPipeError):
                # A late reply must never be associated with a later request.
                threading.Thread(target=server.shutdown, daemon=True).start()
                return self.respond(502, {'error': {'message': 'PC relay has no matching reply'}})

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        def receive():
            try:
                while (frame := read_frame(sys.stdin.buffer)) is not None:
                    replies.put(frame, timeout=1)
            except (ValueError, OSError, Full):
                pass
            finally:
                try:
                    replies.put_nowait(None)
                except Full:
                    pass
                server.shutdown()

        write_frame(sys.stdout.buffer, {'ready': True, 'base_url': f'http://127.0.0.1:{server.server_port}/v1'})
        threading.Thread(target=receive, daemon=True).start()
        server.serve_forever(poll_interval=0.2)


def connect(args):
    private_token(args.token_file)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.@_-]*', args.ssh_host):
        raise ValueError('Expected an SSH config host or user@host')
    for path in (args.remote_script, args.remote_token_file):
        if not PurePosixPath(path).is_absolute():
            raise ValueError('Expected an absolute path inside the private remote transport directory')
    remote = shlex.join([args.remote_python, args.remote_script, 'serve', '--token-file', args.remote_token_file])
    root = Path(__file__).resolve().parents[3]
    bridge_cmd = [sys.executable, '-m', 'jiuwenswarm.server.runtime.codex_subscription.factory_api',
                  '--pc-subscription', '--stdio', '--token-file', str(args.token_file.resolve()),
                  '--model', args.model, '--timings', str(args.timings.resolve())]
    if args.native_receipts:
        bridge_cmd.extend(['--native-receipts', str(args.native_receipts.resolve())])
    if args.catalog_receipt:
        bridge_cmd.extend(['--catalog-receipt', str(args.catalog_receipt.resolve())])
    ssh_cmd = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes']
    if args.ssh_identity:
        ssh_cmd.extend(['-i', str(args.ssh_identity.resolve()), '-o', 'IdentitiesOnly=yes'])
    ssh_cmd.extend(['--', args.ssh_host, remote])
    with subprocess.Popen(bridge_cmd, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as bridge:
        with subprocess.Popen(ssh_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as ssh:
            def stop_on_stdin_close():
                try:
                    while os.read(sys.stdin.fileno(), 4096):
                        pass
                finally:
                    if ssh.poll() is None:
                        ssh.terminate()

            def stop_on_operator_signal():
                deadline=time.monotonic()+args.deadline_seconds if args.deadline_seconds else None
                while ssh.poll() is None:
                    if (args.stop_file and args.stop_file.exists()) or (deadline and time.monotonic()>=deadline):
                        ssh.terminate()
                        return
                    time.sleep(0.25)

            if not args.stop_file:
                threading.Thread(target=stop_on_stdin_close, daemon=True).start()
            if args.stop_file or args.deadline_seconds:
                threading.Thread(target=stop_on_operator_signal, daemon=True).start()
            try:
                ready = read_frame(ssh.stdout)
                if not ready or ready.get('ready') is not True:
                    raise RuntimeError('Private Bluezone relay did not start')
                # Verify the PC side has initialized before signaling readiness.
                write_frame(bridge.stdin, {'method': 'GET', 'path': HEALTH})
                health = read_frame(bridge.stdout)
                if health != {'status': 200, 'body': {'status': 'ready', 'model': args.model}}:
                    raise RuntimeError('PC subscription bridge did not start')
                write_frame(sys.stdout.buffer, ready)
                while (request := read_frame(ssh.stdout)) is not None:
                    write_frame(bridge.stdin, request)
                    result = read_frame(bridge.stdout)
                    if result is None:
                        raise RuntimeError('PC subscription bridge stopped')
                    write_frame(ssh.stdin, result)
            finally:
                for child in (ssh, bridge):
                    if child.poll() is None:
                        child.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    server = modes.add_parser('serve')
    client = modes.add_parser('connect')
    for mode in (server, client):
        mode.add_argument('--token-file', type=Path, required=True)
    client.add_argument('--ssh-host', required=True)
    client.add_argument('--ssh-identity', type=Path)
    client.add_argument('--remote-python', default='python3')
    client.add_argument('--remote-script', required=True)
    client.add_argument('--remote-token-file', required=True)
    client.add_argument('--model', required=True)
    client.add_argument('--timings', type=Path, required=True)
    client.add_argument('--native-receipts', type=Path, help='Append sanitized PC-native lifecycle and turn usage with invocation identity.')
    client.add_argument('--catalog-receipt', type=Path, help='Append only the pinned model and its authenticated catalog presence.')
    client.add_argument('--stop-file', type=Path, help='Terminate when this operator-owned file appears, instead of monitoring stdin.')
    client.add_argument('--deadline-seconds', type=int, help='Maximum lifetime of the private relay.')
    args = parser.parse_args()
    if getattr(args,'deadline_seconds',None) not in (None,0) and args.deadline_seconds<1:
        parser.error('Expected a positive relay lifetime')
    if args.mode == 'serve':
        serve(args.token_file)
    else:
        connect(args)


if __name__ == '__main__':
    main()
