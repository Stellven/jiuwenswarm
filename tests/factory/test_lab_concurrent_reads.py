"""Overlapping report readers share one verified attachment download."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import json
import subprocess
import sys
from threading import Event, Lock

import pytest

from jiuwenswarm.factory import lab_http
from jiuwenswarm.factory.blobstore import BlobStore
from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox
import test_lab_http
from test_lab_http import FACTORY

server = test_lab_http.server


@pytest.mark.parametrize('separate_processes', [False, True], ids=['threads', 'processes'])
def test_overlapping_readers_share_one_download(server, tmp_path, monkeypatch, separate_processes):
    url, root = server
    source = tmp_path / 'evidence.json'
    expected = b'{"verified": true}\n' * 8192
    source.write_bytes(expected)
    request_id = 'labreq-' + 'a' * 24
    mailbox = Mailbox(root)
    mailbox.open_request(request_id, {'package_id': 'fixture'})
    ref = mailbox.attach(request_id, source, 'evidence.json', 'application/json')

    original = lab_http._Handler._bytes
    count = 0
    counter_lock = Lock()
    first_started, second_started, allow_first_response = Event(), Event(), Event()

    def delayed_response(handler, path, size, method):
        nonlocal count
        with counter_lock:
            count += 1
            first = count == 1
        if first:
            first_started.set()
            assert allow_first_response.wait(10)
        else:
            second_started.set()
        return original(handler, path, size, method)

    monkeypatch.setattr(lab_http._Handler, '_bytes', delayed_response)
    cache = tmp_path / 'shared-cache'

    def fetch():
        if separate_processes:
            run = subprocess.run(
                [sys.executable, '-c',
                 'import json,sys; from jiuwenswarm.factory.lab_http import RemoteMailbox; '
                 'url,token,cache,request,ref=sys.argv[1:]; '
                 'print(RemoteMailbox(url,token,cache).file_path(request,json.loads(ref)))',
                 url, FACTORY, str(cache), request_id, json.dumps(ref)],
                capture_output=True, text=True, check=True, timeout=15,
            )
            return Path(run.stdout.strip()).read_bytes()
        return RemoteMailbox(url, token=FACTORY, cache=cache).file_path(request_id, ref).read_bytes()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(fetch)
        try:
            assert first_started.wait(5)
            second = pool.submit(fetch)
            second_started.wait(0.75)
        finally:
            allow_first_response.set()
        assert first.result(timeout=10) == second.result(timeout=10) == expected
    assert count == 1


@pytest.mark.parametrize('valid_partial', [True, False], ids=['intact', 'damaged'])
def test_restart_recovers_a_full_uninstalled_partial(server, tmp_path, monkeypatch, valid_partial):
    url, root = server
    source = tmp_path / 'report.json'
    expected = b'{"outcome":"completed"}\n'
    source.write_bytes(expected)
    request_id = 'labreq-' + 'b' * 24
    mailbox = Mailbox(root)
    mailbox.open_request(request_id, {'package_id': 'fixture'})
    ref = mailbox.attach(request_id, source, 'report.json', 'application/json')

    cache = tmp_path / 'cache'
    store = BlobStore(cache / 'blobs')
    partial = store.root / 'partial' / ref['sha256']
    partial.parent.mkdir(parents=True)
    partial.write_bytes(expected if valid_partial else b'x' * len(expected))
    partial.chmod(0o444)
    ranges = []
    original = lab_http._Handler._bytes

    def count_request(handler, path, size, method):
        ranges.append(handler.headers.get('Range'))
        return original(handler, path, size, method)

    monkeypatch.setattr(lab_http._Handler, '_bytes', count_request)
    client = RemoteMailbox(url, token=FACTORY, cache=cache, retries=1)
    assert client.file_path(request_id, ref).read_bytes() == expected
    assert not partial.exists()
    assert ranges == ([] if valid_partial else [None])


@pytest.mark.parametrize('valid_partial', [True, False], ids=['intact', 'damaged'])
def test_restart_finalizes_or_replaces_a_full_remote_partial(server, tmp_path, monkeypatch, valid_partial):
    url, root = server
    source = tmp_path / 'source.tar'
    expected = b'sealed source artifact'
    source.write_bytes(expected)
    request_id = 'labreq-' + 'c' * 24
    mailbox = Mailbox(root)
    mailbox.open_request(request_id, {'package_id': 'fixture'})
    digest = sha256(expected).hexdigest()
    partial = mailbox.blobs.root / 'partial' / digest
    partial.parent.mkdir(parents=True)
    partial.write_bytes(expected if valid_partial else b'x' * len(expected))
    partial.chmod(0o444)
    client = RemoteMailbox(url, token=FACTORY, cache=tmp_path / 'cache', retries=2)
    original_head = client._head
    heads = []

    def bounded_head(*args):
        assert len(heads) < 2, 'The uploader keeps polling the same offset without committing it'
        result = original_head(*args)
        heads.append(result)
        return result

    monkeypatch.setattr(client, '_head', bounded_head)
    monkeypatch.setattr(lab_http.time, 'sleep', lambda _: None)
    ref = client.attach(request_id, source, 'source.tar')
    assert mailbox.file_path(request_id, ref).read_bytes() == expected
    assert not partial.exists()
    assert heads == ([(None, len(expected))] if valid_partial else [(None, len(expected)), (None, 0)])


def test_upload_rejects_remote_offset_larger_than_sealed_bytes(tmp_path, monkeypatch):
    source = tmp_path / 'changed-source.tar'
    source.write_bytes(b'grown')
    client = RemoteMailbox('http://127.0.0.1:1', token=FACTORY, retries=1)
    calls = []

    def invalid_head(*args):
        assert not calls, 'The client should refuse the invalid offset on the first probe'
        calls.append(args)
        return None, 4

    monkeypatch.setattr(client, '_head', invalid_head)
    with pytest.raises(RemoteError, match='offset is outside the sealed size'):
        client.blob_upload('labreq-' + 'd' * 24, {'sha256': 'e' * 64, 'size': 3}, source)


@pytest.mark.parametrize('reply', [b'[]', b'Bad response'])
def test_upload_surfaces_a_malformed_200_acknowledgement(server, tmp_path, monkeypatch, reply):
    url, root = server
    source = tmp_path / 'source.tar'
    source.write_bytes(b'sealed source artifact')
    request_id = 'labreq-' + 'f' * 24
    Mailbox(root).open_request(request_id, {'package_id': 'fixture'})
    send = lab_http._Handler._send

    def invalid_send(handler, status, value=None, headers=None):
        if handler.command != 'PUT' or status != 200:
            return send(handler, status, value, headers)
        handler.send_response(status)
        handler.send_header('Content-Length', str(len(reply)))
        handler.end_headers()
        handler.wfile.write(reply)

    monkeypatch.setattr(lab_http._Handler, '_send', invalid_send)
    client = RemoteMailbox(url, token=FACTORY, retries=1)
    with pytest.raises(RemoteError, match='invalid receiver acknowledgement'):
        client.attach(request_id, source, source.name)
