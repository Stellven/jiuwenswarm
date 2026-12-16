"""The lab mailbox over HTTP, so the factory and a lab agent can sit on different machines.

``serve`` exposes one mailbox directory (``lab_mailbox``). ``RemoteMailbox`` is a client
with the same methods as ``Mailbox``, so the lab manager and every lab agent work
unchanged against a local directory or a remote address. Typical use is between two
machines on a private network such as Tailscale, which encrypts the traffic::

    # on the machine that keeps the mailbox
    jiuwenswarm-factory lab-server --host 100.x.y.z --port 8790 \\
        --factory-token-file ~/.config/jiuwenswarm-factory/factory.token \\
        --lab-token-file ~/.config/jiuwenswarm-factory/lab.token
    # on the factory machine and on the lab machine
    export FACTORY_LAB_MAILBOX=http://100.x.y.z:8790 FACTORY_LAB_TOKEN=<its token>

Two tokens give the two sides different rights: only the factory token may open requests
and post factory messages; only the lab token may post lab messages. Either may read and
upload files. Files are content addressed: an upload is installed only when the whole
content hashes to the digest it was sent under, uploads and downloads resume after a
broken connection, and a client checks every download against its digest.

Every file and release blob lives once in the server's blob cache (``blobstore``), shared by
all requests: asking first (``HEAD`` or ``POST .../blobs``) tells a sender which digests the
lab already holds, so a repeated delivery moves no payload bytes, and a changed pack moves only
its changed shards. Blobs of a release (``factory.release/1``) are authorized per request: a
digest the request's release does not name is refused. The protocol is written up in
``docs/architecture/factory/DELIVERY.md``.

Routes (JSON unless noted)::

    GET  /v1/health
    PUT  /v1/device                         (lab) report this worker's GPU observation
    PUT  /v1/requests/<id>/close-if-unclaimed  (factory) permanently fence a delivery before failover
    GET  /v1/requests
    GET  /v1/queue                          deliveries in durable receipt order
    GET  /v1/requests/<id>/readiness        the published delivery and its current readiness
    PUT  /v1/requests/<id>/readiness        (lab) {ready, reason?} holds/releases a pending delivery
    GET  /v1/requests/<id>/package          PUT (factory) writes it once
    GET  /v1/requests/<id>/messages         POST {type, body, files} posts one message
    HEAD /v1/requests/<id>/files/<sha256>   size, or 404 with X-Partial-Size
    GET  /v1/requests/<id>/files/<sha256>   bytes; honours Range
    PUT  /v1/requests/<id>/files/<sha256>?size=N&offset=K   one chunk of an upload
    POST /v1/requests/<id>/blobs            {"blobs": [{sha256, size}]} -> {"missing": [{sha256, size, partial}]}
    HEAD /v1/requests/<id>/blobs/<sha256>   size, or 404 with X-Partial-Size
    GET  /v1/requests/<id>/blobs/<sha256>   bytes; honours Range
    PUT  /v1/requests/<id>/blobs/<sha256>?size=N&offset=K   (factory) one chunk of a release blob
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from copy import copy
import errno
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.parse

from .lab_mailbox import (BLOCK, FORMAT, REQUEST_ID, SHA256, Mailbox, MailboxError, canonical,
                          check_reference, diagnosis_inbox, fold, sha256_file)

CHUNK = 64 << 20            # upload chunk: one broken connection loses at most this much
MAX_JSON = 32 << 20         # package or message body
MAX_FILE = 256 << 30        # one attachment; an engine image is a few GiB
DELIVERY_RECEIPT_HEADER = 'X-Lab-Delivery-Receipt'
MAX_DELIVERY_RECEIPT = 8 << 10
ROUTE = re.compile(r'^/v1/requests/(?P<id>[^/]+)(?:/(?P<what>package|messages|files|blobs|diagnoses|readiness|close-if-unclaimed)(?:/(?P<sha>[^/]+))?)?$')


def read_token(value=None, path=None, env='FACTORY_LAB_TOKEN'):
    """A token given directly, from a file, from ``$FACTORY_LAB_TOKEN`` or ``$FACTORY_LAB_TOKEN_FILE``."""
    if value:
        return value.strip()
    path = path or os.environ.get(env + '_FILE')
    if path:
        return Path(path).expanduser().read_text(encoding='utf-8').strip()
    return (os.environ.get(env) or '').strip() or None


# ---- server ----------------------------------------------------------------------------
class _Handler(BaseHTTPRequestHandler):
    server_version = 'factory-lab-mailbox/1'
    protocol_version = 'HTTP/1.1'
    # A sender that vanished (a killed container behind NAT leaves no FIN) must not hold its blob's
    # writer lock forever: a stalled read ends the request, and the sender resumes from the staged bytes.
    timeout = float(os.environ.get('FACTORY_LAB_HTTP_TIMEOUT', '120'))

    # plumbing
    def log_message(self, fmt, *args):
        if self.server.log:
            self.server.log('%s %s' % (self.address_string(), fmt % args))

    def _send(self, status, value=None, headers=None):
        data = (canonical(value) + '\n').encode() if value is not None else b''
        self.send_response(status)
        if value is not None:
            self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        for key, item in (headers or {}).items():
            self.send_header(key, str(item))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def _error(self, status, message):
        self._send(status, dict(error=message))

    @property
    def mailbox_io(self):
        return self.server

    def _role(self):
        header = self.headers.get('Authorization', '')
        token = header[7:].strip() if header.startswith('Bearer ') else ''
        for role, expected in self.server.tokens.items():
            if expected and token and hmac.compare_digest(token.encode(), expected.encode()):
                return role
        return None

    def _json_body(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length <= 0 or length > MAX_JSON:
            raise MailboxError('JSON body is missing or too large')
        return json.loads(self.rfile.read(length))

    def _drain(self):
        # Keep the connection usable after an early error on a request with a body.
        length = int(self.headers.get('Content-Length') or 0)
        if 0 < length <= MAX_JSON:
            self.rfile.read(length)
        else:
            self.close_connection = True

    def _route(self):
        parsed = urllib.parse.urlsplit(self.path)
        match = ROUTE.match(parsed.path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if match:
            request_id, what, sha = match.group('id'), match.group('what'), match.group('sha')
            if not REQUEST_ID.fullmatch(request_id) or (sha is not None and (what not in {'files', 'blobs'} or not SHA256.fullmatch(sha))):
                raise MailboxError('Invalid request id or file digest')
            return parsed.path, request_id, what, sha, query
        return parsed.path, None, None, None, query

    def _handle(self, method):
        role = self._role()
        if role is None:
            if method in {'PUT', 'POST'}:
                self._drain()
            return self._error(401, 'A valid bearer token is required')
        mailbox = self.mailbox_io.mailbox
        try:
            path, request_id, what, sha, query = self._route()
            if method == 'GET' and what == 'diagnoses':
                after = query.get('after', '0')
                if not re.fullmatch('[0-9]{1,6}', after):
                    raise MailboxError('Invalid diagnosis message cursor')
                return self._send(200, diagnosis_inbox(mailbox.thread(request_id), int(after)))
            if role == 'rsi':
                if method == 'POST' and request_id is not None and what == 'messages' and sha is None:
                    body = self._json_body()
                    if (not isinstance(body, dict)
                            or body.get('sender', 'rsi') != 'rsi'
                            or body.get('type') != 'diagnosis_advisory'
                            or body.get('files')):
                        return self._error(403, 'RSI may only read diagnosis requests or post diagnosis_advisory messages')
                    with self.mailbox_io.post_lock:
                        message = mailbox.post(request_id, 'rsi', 'diagnosis_advisory', body.get('body'), [])
                    return self._send(201, message)
                if method in {'POST', 'PUT'}:
                    self._drain()
                return self._error(403, 'RSI may only read diagnosis requests or post diagnosis_advisory messages')
            if path == '/v1/device' and method == 'PUT':
                if role != 'lab':
                    self._drain()
                    return self._error(403, 'Only a Lab worker may report device status')
                mailbox.publish_device(self._json_body())
                return self._send(200)
            if path == '/v1/health' and method == 'GET':
                result = dict(format=FORMAT, role=role)
                if device := mailbox.device():
                    result['device'] = device
                if role == 'factory' and (os.environ.get('FACTORY_LAB_PROFILE') == 'bluezone-sm89'
                                          or os.environ.get('FACTORY_LAB_NSYS_BIN')
                                          or os.environ.get('FACTORY_LAB_NCU_BIN')):
                    from .kernel_profile import tool
                    from .kernel_counters import access
                    result['capabilities'] = dict(kernel_profile=dict(
                        nsys=bool(tool('nsys')), ncu=bool(tool('ncu')), counter_access=access()))
                return self._send(200, result)
            if path == '/v1/requests' and method == 'GET':
                return self._send(200, dict(requests=mailbox.requests()))
            if path == '/v1/queue' and method == 'GET':
                return self._send(200, dict(deliveries=mailbox.delivery_queue()))
            if request_id is None or what is None:
                if method in {'PUT', 'POST'}:
                    self._drain()
                return self._error(404, 'No such route')
            if what == 'package':
                if method == 'GET':
                    return self._send(200, mailbox.package(request_id))
                if method == 'PUT':
                    if role != 'factory':
                        self._drain()
                        return self._error(403, 'Only the factory opens requests')
                    created = mailbox.open_request(request_id, self._json_body())
                    return self._send(201 if created else 200, dict(created=created))
            if what == 'close-if-unclaimed' and method == 'PUT':
                if role != 'factory':
                    self._drain()
                    return self._error(403, 'Only the factory may close an unclaimed delivery')
                if self._json_body() != {}:
                    return self._error(400, 'Expected an empty object')
                return self._send(200, dict(request_id=request_id, closed=mailbox.close_if_unclaimed(request_id)))
            if what == 'readiness' and method == 'GET':
                return self._send(200, dict(delivery=mailbox.delivery_receipt(request_id)))
            if what == 'readiness' and method == 'PUT':
                if role != 'lab':
                    self._drain()
                    return self._error(403, 'Only the Lab may change delivery readiness')
                body = self._json_body()
                if (not isinstance(body, dict) or set(body) - {'ready', 'reason'}
                        or not isinstance(body.get('ready'), bool)
                        or not isinstance(body.get('reason', ''), str)):
                    return self._error(400, 'Expected a boolean ready and an optional string reason')
                return self._send(200, mailbox.set_delivery_readiness(request_id, body['ready'], body.get('reason', '')))
            if what == 'messages' and sha is None:
                if method == 'GET':
                    good, bad = mailbox.messages(request_id)
                    return self._send(200, dict(messages=good, invalid=bad))
                if method == 'POST':
                    body = self._json_body()
                    if body.get('sender', role) != role:
                        return self._error(403, f'This token posts as {role}')
                    with self.mailbox_io.post_lock:
                        message = mailbox.post(request_id, role, body.get('type'), body.get('body'), body.get('files') or [])
                    headers = None
                    if role == 'factory' and message['type'] == 'request':
                        row = mailbox.delivery_receipt(request_id)
                        if row is not None:
                            receipt = json.dumps(row, ensure_ascii=True, separators=(',', ':'))
                            if len(receipt) <= MAX_DELIVERY_RECEIPT:
                                headers = {DELIVERY_RECEIPT_HEADER: receipt}
                    return self._send(201, message, headers)
            if what == 'files' and sha is not None:
                if method in {'GET', 'HEAD'}:
                    if role == 'factory' and mailbox.file_size(request_id, sha) is None:
                        mailbox.adopt(request_id, sha)  # already cached for another request: no bytes move
                    return self._file(mailbox, request_id, sha, method)
                if method == 'PUT':
                    length = int(self.headers.get('Content-Length') or -1)
                    if length < 0 or length > CHUNK * 4:
                        self.close_connection = True
                        return self._error(411, 'Send each chunk with a Content-Length up to 256 MiB')
                    try:
                        size, offset = int(query['size']), int(query.get('offset', 0))
                    except (KeyError, ValueError):
                        self._drain()
                        return self._error(400, 'size and offset query parameters are required')
                    try:
                        with self.mailbox_io.writer(sha):
                            have = mailbox.receive(request_id, sha, size, offset, self.rfile, length, self.mailbox_io.max_file)
                    except Busy:
                        self.close_connection = True
                        return self._error(503, 'Another transfer of this file is in progress; retry')
                    except MailboxError:
                        self.close_connection = True
                        raise
                    return self._send(200, dict(received=have, complete=have == size))
            if what == 'blobs':
                return self._blobs(mailbox, role, request_id, sha, method, query)
            if method in {'PUT', 'POST'}:
                self._drain()
            return self._error(405, 'Method not allowed here')
        except MailboxError as exc:
            status = 404 if 'Unknown lab request' in str(exc) else 409
            return self._error(status, str(exc))
        except (ValueError, TypeError) as exc:
            return self._error(400, str(exc)[:500])

    def _blobs(self, mailbox, role, request_id, sha, method, query):
        if sha is None:
            if method != 'POST':
                return self._error(405, 'POST the digests to ask which are missing')
            body = self._json_body()
            wanted = body.get('blobs')
            if not isinstance(wanted, list) or len(wanted) > 100000:
                return self._error(400, 'blobs is a list of {sha256, size}')
            return self._send(200, dict(missing=mailbox.blobs_missing(request_id, wanted)))
        if method in {'GET', 'HEAD'}:
            size = mailbox.blob_size(request_id, sha)
            if size is None:
                partial = mailbox.blobs.partial_size(sha)
                return self._send(404, dict(error='No such blob', partial=partial), {'X-Partial-Size': partial})
            return self._bytes(mailbox.blobs.path(sha), size, method)
        if method == 'PUT':
            if role != 'factory':
                self._drain()
                return self._error(403, 'Only the factory uploads release blobs')
            length = int(self.headers.get('Content-Length') or -1)
            if length < 0 or length > CHUNK * 4:
                self.close_connection = True
                return self._error(411, 'Send each chunk with a Content-Length up to 256 MiB')
            try:
                size, offset = int(query['size']), int(query.get('offset', 0))
            except (KeyError, ValueError):
                self._drain()
                return self._error(400, 'size and offset query parameters are required')
            if size > self.mailbox_io.max_file:
                self._drain()
                return self._error(413, 'Blob over the size limit')
            try:
                with self.mailbox_io.writer(sha):
                    have = mailbox.blob_receive(request_id, sha, size, offset, self.rfile, length)
            except Busy:
                self.close_connection = True
                return self._error(503, 'Another transfer of this blob is in progress; retry')
            except MailboxError:
                self.close_connection = True
                raise
            return self._send(200, dict(received=have, complete=have == size))
        if method == 'POST':
            self._drain()
        return self._error(405, 'Method not allowed here')

    def _file(self, mailbox, request_id, sha, method):
        size = mailbox.file_size(request_id, sha)
        if size is None:
            return self._send(404, dict(error='No such file', partial=mailbox.partial_size(request_id, sha)),
                              {'X-Partial-Size': mailbox.partial_size(request_id, sha)})
        return self._bytes(mailbox.root / 'requests' / request_id / 'files' / sha, size, method)

    def _bytes(self, path, size, method):
        start, end = 0, size - 1
        ranged = self.headers.get('Range', '')
        match = re.fullmatch(r'bytes=(\d+)-(\d*)', ranged)
        if match:
            start = int(match.group(1))
            end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
            if start >= size and size:
                return self._send(416, dict(error='Range not satisfiable'), {'Content-Range': f'bytes */{size}'})
        length = max(0, end - start + 1)
        self.send_response(206 if match else 200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        if match:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.end_headers()
        if method == 'HEAD':
            return None
        with Path(path).open('rb') as stream:
            stream.seek(start)
            left = length
            while left:
                block = stream.read(min(BLOCK, left))
                if not block:
                    break
                self.wfile.write(block)
                left -= len(block)
        return None

    def do_GET(self):
        self._handle('GET')

    def do_HEAD(self):
        self._handle('HEAD')

    def do_PUT(self):
        self._handle('PUT')

    def do_POST(self):
        self._handle('POST')


class MailboxIO:
    """Shared storage and per-digest writer exclusion for an HTTP mailbox or gateway."""

    def __init__(self, mailbox, max_file=MAX_FILE):
        self.mailbox, self.max_file = mailbox, max_file
        mailbox.background = True
        self.post_lock = threading.Lock()
        self._locks, self._locks_guard = {}, threading.Lock()

    def file_lock(self, sha):
        # One writer per digest: the blob cache is shared by every request.
        with self._locks_guard:
            return self._locks.setdefault(sha, threading.Lock())

    @contextmanager
    def writer(self, sha, wait_s=30.0):
        lock = self.file_lock(sha)
        if not lock.acquire(timeout=wait_s):
            raise Busy(sha)
        try:
            yield
        finally:
            lock.release()


class MailboxServer(MailboxIO, ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, mailbox, tokens, max_file=MAX_FILE, log=None):
        if not any(tokens.values()):
            raise ValueError('The lab mailbox server needs at least one token')
        configured = [token for token in tokens.values() if token]
        if len(configured) != len(set(configured)):
            raise ValueError('Mailbox role tokens must be distinct')
        self.tokens, self.log = tokens, log
        MailboxIO.__init__(self, mailbox, max_file)
        ThreadingHTTPServer.__init__(self, address, _Handler)


class Busy(Exception):
    pass


def serve(root, host='127.0.0.1', port=8790, factory_token=None, lab_token=None, log=print, *, rsi_token=None):
    server = MailboxServer((host, port), Mailbox(root), dict(factory=factory_token, lab=lab_token, rsi=rsi_token), log=log)
    if log:
        log(f'lab mailbox {Path(root).expanduser()} on http://{host}:{server.server_port}/v1')
    return server


# ---- client ----------------------------------------------------------------------------
class RemoteError(MailboxError):
    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status

    @property
    def retryable(self):
        if self.status is not None:
            return self.status in {408, 425, 429, 500, 502, 503, 504}
        cause = self.__cause__ or self.__context__
        return (isinstance(cause, (ConnectionError, TimeoutError, socket.gaierror, http.client.HTTPException))
                or isinstance(cause, OSError) and cause.errno in {errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH})


def _error_message(body):
    try:
        detail = json.loads(body)
        if isinstance(detail, dict) and detail.get('error'):
            return str(detail['error'])[:300]
    except ValueError:
        pass
    return body.decode(errors='replace')[:300]


class RemoteMailbox:
    """``Mailbox`` methods over HTTP. Downloads are cached and checked against their digest."""

    def __init__(self, url, token=None, cache=None, timeout_s=120.0, retries=5):
        parsed = urllib.parse.urlsplit(url.rstrip('/'))
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            raise ValueError('The lab mailbox address must be http(s)://host:port')
        self.url, self.scheme, self.host = url.rstrip('/'), parsed.scheme, parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        self.base = parsed.path.rstrip('/')
        self.token = read_token(token)
        if not self.token:
            raise ValueError('A lab mailbox address needs a token ($FACTORY_LAB_TOKEN or $FACTORY_LAB_TOKEN_FILE)')
        self.cache = Path(cache or os.environ.get('FACTORY_LAB_CACHE')
                          or Path(tempfile.gettempdir()) / 'factory-lab-cache').expanduser()
        self.timeout_s, self.retries = timeout_s, retries
        self.root = self.url  # where the mailbox is, for messages and logs
        self._verified = set()

    # plumbing
    def _connection(self):
        kind = http.client.HTTPSConnection if self.scheme == 'https' else http.client.HTTPConnection
        return kind(self.host, self.port, timeout=self.timeout_s)

    def _headers(self, extra=None):
        return {'Authorization': f'Bearer {self.token}', **(extra or {})}

    def _call(self, method, path, value=None, ok=(200, 201)):
        data = (canonical(value)).encode() if value is not None else None
        headers = self._headers({'Content-Type': 'application/json'} if data is not None else {})
        for attempt in range(self.retries):
            connection = self._connection()
            try:
                connection.request(method, self.base + path, body=data, headers=headers)
                response = connection.getresponse()
                body = response.read()
                if response.status in ok:
                    return json.loads(body) if body else None
                error = RemoteError(f'{method} {path}: {response.status} {_error_message(body)}', status=response.status)
                if method != 'POST' and error.retryable and attempt + 1 < self.retries:
                    time.sleep(min(30, 2 ** attempt))
                    continue
                raise error
            except (OSError, http.client.HTTPException) as exc:
                if attempt + 1 >= self.retries or method == 'POST':
                    raise RemoteError(f'{method} {path}: {type(exc).__name__}: {exc}') from exc
                time.sleep(min(30, 2 ** attempt))
            finally:
                connection.close()
        raise RemoteError(f'{method} {path}: no response')

    # Mailbox interface
    def health(self):
        return self._call('GET', '/v1/health')

    def publish_device(self, device):
        # The next heartbeat supersedes this one. Keep normal transfer retries unchanged.
        client = copy(self)
        client.timeout_s, client.retries = min(self.timeout_s, 2), 1
        client._call('PUT', '/v1/device', device)

    def requests(self):
        return self._call('GET', '/v1/requests')['requests']

    def delivery_queue(self):
        snapshot = self.delivery_queue_snapshot()
        unavailable = snapshot.get('unavailable_targets', [])
        return [row for row in snapshot['deliveries'] if row.get('target_id') not in unavailable]

    def device_queue_sequence(self, request_id, package_sha256):
        """Verify Manager admission without scanning the fleet. Direct mailboxes have no sequence."""
        client = copy(self)
        client.timeout_s, client.retries = min(self.timeout_s, 2), 1
        try:
            receipt = client._call('GET', f'/v1/queue/{request_id}')
        except RemoteError as exc:
            if exc.status in {404, 405, 501}:
                return None
            raise
        if (not isinstance(receipt, dict) or receipt.get('request_id') != request_id
                or receipt.get('package_sha256') != package_sha256
                or type(receipt.get('sequence')) is not int or receipt['sequence'] < 1):
            raise RemoteError('Invalid Manager device queue receipt')
        return receipt['sequence']

    def delivery_queue_snapshot(self):
        """Include the gateway's availability information for operator views."""
        try:
            response = self._call('GET', '/v1/queue')
        except RemoteError as exc:
            if exc.status == 404:
                raise NotImplementedError('This mailbox does not support the delivery queue') from exc
            raise
        if not isinstance(response, dict):
            raise RemoteError('Invalid delivery queue response')
        deliveries = response.get('deliveries')
        unavailable = response.get('unavailable_targets', [])
        if (not isinstance(deliveries, list) or not all(isinstance(row, dict) for row in deliveries)
                or not isinstance(unavailable, list) or not all(isinstance(target, str) for target in unavailable)):
            raise RemoteError('Invalid delivery queue response')
        return response

    def set_delivery_readiness(self, request_id, ready, reason=''):
        return self._call('PUT', f'/v1/requests/{request_id}/readiness', dict(ready=ready, reason=reason))

    def close_if_unclaimed(self, request_id):
        response = self._call('PUT', f'/v1/requests/{request_id}/close-if-unclaimed', {})
        if (not isinstance(response, dict) or response.get('request_id') != request_id
                or type(response.get('closed')) is not bool):
            raise RemoteError('Invalid delivery closure response')
        return response['closed']

    def delivery_receipt(self, request_id):
        try:
            response = self._call('GET', f'/v1/requests/{request_id}/readiness')
            if (not isinstance(response, dict) or 'delivery' not in response
                    or response['delivery'] is not None and not isinstance(response['delivery'], dict)):
                raise RemoteError('Invalid delivery receipt response')
            return response['delivery']
        except RemoteError as exc:
            if exc.status not in {404, 405, 501}:
                raise
        try:
            return next((row for row in self.delivery_queue() if row['request_id'] == request_id), None)
        except NotImplementedError:
            return None

    def open_request(self, request_id, package):
        return self._call('PUT', f'/v1/requests/{request_id}/package', package)['created']

    def package(self, request_id):
        try:
            return self._call('GET', f'/v1/requests/{request_id}/package')
        except RemoteError as exc:
            if exc.status == 404:
                raise MailboxError('Unknown lab request') from None
            raise

    def messages(self, request_id):
        result = self._call('GET', f'/v1/requests/{request_id}/messages')
        return result['messages'], result['invalid']

    def thread(self, request_id):
        return fold(request_id, *self.messages(request_id))

    def latest(self, request_id, kind):
        found = [m for m in self.messages(request_id)[0] if m['type'] == kind]
        return found[-1] if found else None

    def post(self, request_id, sender, kind, body=None, files=()):
        files = list(files)
        for reference in files:
            check_reference(reference)
        return self._call('POST', f'/v1/requests/{request_id}/messages',
                          dict(sender=sender, type=kind, body=body or {}, files=files))

    def file_size(self, request_id, sha256):
        return self._head(request_id, sha256)[0]

    def attach(self, request_id, source, name, media_type='application/octet-stream', progress=None, sha256=None):
        """Upload a file (resuming a partial upload) and return its file reference.

        With ``sha256`` (a digest the caller already holds, for example from a sealed package)
        the server is asked first and nothing is read when it already has the bytes; otherwise
        the file is hashed once. Bytes sent are hashed as they go: a file that changed under the
        sender is refused at the end.
        """
        reference = dict(name=name, media_type=media_type)
        if sha256 is None:
            sha256, size = sha256_file(source)
        else:
            size = Path(source).stat().st_size
        reference.update(sha256=sha256, size=size)
        check_reference(reference)
        self._upload('files', request_id, sha256, size, source, name, progress)
        return reference

    def profile_wave(self, wave_handoff, requests):
        return self._call('POST', '/v1/kernel-profiles', dict(wave_handoff=wave_handoff, requests=requests))

    def submit_compiled_package(self, package, request_id, delivery_key):
        return self._call('POST', '/v1/packages/v2', dict(
            package=package, request_id=request_id, delivery_key=delivery_key))

    # ---- release blobs ------------------------------------------------------------------
    def blobs_missing(self, request_id, wanted):
        rows = [dict(sha256=w['sha256'], size=w['size']) for w in wanted]
        return self._call('POST', f'/v1/requests/{request_id}/blobs', dict(blobs=rows))['missing']

    def blob_size(self, request_id, sha256):
        return self._head(request_id, sha256, 'blobs')[0]

    def blob_upload(self, request_id, descriptor, source, progress=None):
        """Upload one release blob the server lacks (resuming). Returns the bytes sent."""
        return self._upload('blobs', request_id, descriptor['sha256'], descriptor['size'], source,
                            descriptor.get('name') or descriptor['sha256'][:16], progress)

    def blob_download(self, request_id, descriptor, store, progress=None):
        """Fetch one release blob into a ``BlobStore`` (resuming, hashed while received). Returns bytes received."""
        return self._download('blobs', request_id, descriptor, store, progress)

    # ---- transfer plumbing --------------------------------------------------------------
    def _head(self, request_id, sha, kind='files'):
        connection = self._connection()
        try:
            connection.request('HEAD', f'{self.base}/v1/requests/{request_id}/{kind}/{sha}', headers=self._headers())
            response = connection.getresponse()
            response.read()
            if response.status == 200:
                return int(response.getheader('Content-Length')), 0
            if response.status == 404:
                return None, int(response.getheader('X-Partial-Size') or 0)
            raise RemoteError(f'HEAD {kind}: {response.status}', status=response.status)
        finally:
            connection.close()

    def _upload(self, kind, request_id, sha, size, source, name, progress=None):
        from .pack_parts import open_source
        failures, sent = 0, 0
        conflict = None
        while True:
            offset = None
            try:
                complete, offset = self._head(request_id, sha, kind)
                if complete is not None:
                    if complete != size:
                        raise RemoteError(f'upload {name}: staged file size differs from the sealed size')
                    return sent
                if not 0 <= offset <= size:
                    raise RemoteError(f'upload {name}: receiver offset is outside the sealed size')
                if conflict is not None and offset == conflict[0]:
                    raise conflict[1]
                conflict = None
                hasher = hashlib.sha256()
                with open_source(source) as stream:
                    # Hash the prefix the server already holds so the whole file is checked once.
                    left = offset
                    while left:
                        block = stream.read(min(BLOCK, left))
                        if not block:
                            raise RemoteError('The file is shorter than the bytes already uploaded')
                        hasher.update(block)
                        left -= len(block)
                    # A zero-byte commit finishes a full partial left by an interrupted receiver.
                    while offset <= size:
                        length = min(CHUNK, size - offset)
                        connection = self._connection()
                        try:
                            connection.putrequest('PUT', f'{self.base}/v1/requests/{request_id}/{kind}/{sha}?size={size}&offset={offset}')
                            for key, item in self._headers({'Content-Type': 'application/octet-stream',
                                                            'Content-Length': str(length)}).items():
                                connection.putheader(key, item)
                            connection.endheaders()
                            left = length
                            while left:
                                block = stream.read(min(BLOCK, left))
                                if not block:
                                    raise RemoteError('The file changed while uploading')
                                hasher.update(block)
                                connection.send(block)
                                left -= len(block)
                            if offset + length == size and hasher.hexdigest() != sha:
                                raise RemoteError(f'{name}: the local file no longer hashes to {sha[:16]}; not sent')
                            response = connection.getresponse()
                            raw = response.read()
                        finally:
                            connection.close()
                        if response.status != 200:
                            raise RemoteError(f'upload {name}: {response.status} {_error_message(raw)}', status=response.status)
                        try:
                            body = json.loads(raw)
                        except ValueError as exc:
                            raise RemoteError(f'upload {name}: invalid receiver acknowledgement') from exc
                        if not isinstance(body, dict):
                            raise RemoteError(f'upload {name}: invalid receiver acknowledgement')
                        acknowledged, complete = body.get('received'), body.get('complete')
                        if type(acknowledged) is not int or type(complete) is not bool:
                            raise RemoteError(f'upload {name}: invalid receiver acknowledgement')
                        if complete and acknowledged != size:
                            raise RemoteError(f'upload {name}: receiver completed a different size')
                        if not complete and (acknowledged != offset + length or not offset < acknowledged < size):
                            raise RemoteError(f'upload {name}: receiver did not acknowledge the expected progress')
                        sent += length
                        offset = acknowledged
                        if progress:
                            progress(name, offset, size)
                        if complete:
                            return sent
                        stream.seek(offset)
            except (OSError, http.client.HTTPException, RemoteError) as exc:
                if conflict is not None and exc is conflict[1]:
                    raise
                failures += 1
                # A stale partial from an earlier sender with other bytes is discarded by the server on a
                # digest mismatch: start once more from zero before giving up.
                restart = isinstance(exc, RemoteError) and 'discarded' in str(exc) and failures == 1
                if (failures < self.retries and not restart and offset is not None
                        and isinstance(exc, RemoteError) and exc.status == 409):
                    # Another sender may advance the shared partial after our HEAD. Resume only
                    # when the next HEAD confirms that the receiver's offset actually changed.
                    conflict = offset, exc
                    continue
                fatal = not restart and isinstance(exc, RemoteError) and not exc.retryable
                if failures >= self.retries or fatal:
                    if isinstance(exc, RemoteError):
                        raise
                    raise RemoteError(f'upload {name}: {exc}') from exc
                time.sleep(min(30, 2 ** failures))

    def _download(self, kind, request_id, reference, store, progress=None):
        sha, size = reference['sha256'], reference['size']
        if store.has(sha, size):
            return 0
        with store.download_lock(sha):
            return self._download_locked(kind, request_id, reference, store, progress)

    def _download_locked(self, kind, request_id, reference, store, progress):
        from .blobstore import BlobError
        sha, size = reference['sha256'], reference['size']
        name = reference.get('name') or sha[:16]
        if store.has(sha, size):
            return 0
        failures, received = 0, 0
        while True:
            have = store.partial_size(sha)
            if have == size:
                if store.install_complete_partial(sha, size):
                    return received
                have = 0
            elif have > size:
                (store.root / 'partial' / sha).unlink(missing_ok=True)
                have = 0
            try:
                connection = self._connection()
                try:
                    connection.request('GET', f'{self.base}/v1/requests/{request_id}/{kind}/{sha}',
                                       headers=self._headers({'Range': f'bytes={have}-'} if have else {}))
                    response = connection.getresponse()
                    if response.status == 404:
                        response.read()
                        raise MailboxError(f'Attachment {name!r} is missing')
                    if response.status not in (200, 206):
                        response.read()
                        raise RemoteError(f'download {name}: {response.status}', status=response.status)
                    if response.status == 200 and have:
                        (store.root / 'partial' / sha).unlink(missing_ok=True)
                        have = 0
                    length = size - have
                    while True:
                        step = min(CHUNK, length)
                        before = have
                        try:
                            have = store.receive(sha, size, have, response, step)
                        except BlobError as exc:
                            if 'early' in str(exc):
                                raise RemoteError(str(exc), status=503) from exc
                            raise MailboxError(f'Attachment {name!r} differs from its digest') from None
                        received += have - before
                        length -= step
                        if progress:
                            progress(name, have, size)
                        if have >= size or length <= 0:
                            break
                finally:
                    connection.close()
                if store.has(sha, size):
                    return received
                raise MailboxError(f'Attachment {name!r} differs from its digest')
            except (OSError, http.client.HTTPException, RemoteError) as exc:
                failures += 1
                if failures >= self.retries or isinstance(exc, RemoteError) and not exc.retryable:
                    if isinstance(exc, RemoteError):
                        raise
                    raise RemoteError(f'download {name}: {exc}') from exc
                time.sleep(min(30, 2 ** failures))

    def file_path(self, request_id, reference, progress=None):
        """Download an attachment into the local blob cache (resuming, verified) and return its path."""
        from .blobstore import BlobStore
        check_reference(reference)
        store = BlobStore(self.cache / 'blobs')
        self._download('files', request_id, reference, store, progress)
        return store.path(reference['sha256'])


# ---- command line ----------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(prog='lab-server', description='Serve a lab mailbox over HTTP.')
    parser.add_argument('--mailbox', help='mailbox directory (default: $FACTORY_LAB_MAILBOX or $FACTORY_HOME/lab-mailbox)')
    parser.add_argument('--home', help='factory home, for the default mailbox directory')
    parser.add_argument('--host', default='127.0.0.1', help='address to listen on, for example the Tailscale address')
    parser.add_argument('--port', type=int, default=int(os.environ.get('FACTORY_LAB_PORT', '8790')))
    parser.add_argument('--factory-token-file', help='token that may open requests and post factory messages')
    parser.add_argument('--lab-token-file', help='token that may post lab messages')
    parser.add_argument('--rsi-token-file', help='read-only token for report-linked diagnosis requests')
    parser.add_argument('--max-file-gib', type=float, default=MAX_FILE / (1 << 30))
    args = parser.parse_args(argv)
    from .lab_mailbox import default_root
    root = args.mailbox or os.environ.get('FACTORY_LAB_MAILBOX') or default_root(args.home)
    if str(root).startswith(('http://', 'https://')):
        raise SystemExit('lab-server serves a directory; --mailbox is a path here')
    tokens = dict(factory=read_token(path=args.factory_token_file, env='FACTORY_LAB_FACTORY_TOKEN'),
                  lab=read_token(path=args.lab_token_file, env='FACTORY_LAB_LAB_TOKEN'),
                  rsi=read_token(path=args.rsi_token_file, env='FACTORY_LAB_RSI_TOKEN'))
    if not any(tokens.values()):
        raise SystemExit('Give --factory-token-file and --lab-token-file (or $FACTORY_LAB_FACTORY_TOKEN/$FACTORY_LAB_LAB_TOKEN)')
    if tokens['factory'] and tokens['factory'] == tokens['lab']:
        raise SystemExit('The factory and lab tokens must differ')
    Path(root).expanduser().mkdir(parents=True, exist_ok=True)
    server = MailboxServer((args.host, args.port), Mailbox(root), tokens, int(args.max_file_gib * (1 << 30)),
                           log=lambda line: print(line, file=sys.stderr, flush=True))
    print(json.dumps(dict(mailbox=str(Path(root).expanduser()), url=f'http://{args.host}:{server.server_port}',
                          roles=[r for r, t in tokens.items() if t])), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())

