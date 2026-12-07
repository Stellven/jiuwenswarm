"""Transport the fixed Factory compile operation across a same-user Unix socket."""
import json
import os
from pathlib import Path
import socket
import struct
import sys

# Bound both sides before decoding. The underlying compiler bounds its source and output.
MAX_PACKET = 16 * 1024 * 1024


def encode(value):
    data = json.dumps(value, allow_nan=False).encode()
    if len(data) > MAX_PACKET:
        raise ValueError('Planner compiler packet exceeds transport limit')
    return data


def receive(stream):
    data = stream.read(MAX_PACKET + 1)
    if len(data) > MAX_PACKET:
        raise ValueError('Planner compiler packet exceeds transport limit')
    return json.loads(data)


def compile_remote(endpoint, source, ir, selection, task_input, catalog):
    from jiuwenswarm.factory import planner_versions
    from jiuwenswarm.factory.plan_compile import CompileError

    data = encode(dict(host=planner_versions.host_revision(), source=source.decode('utf-8'),
                       ir=ir, selection=selection, task_input=task_input, catalog=catalog))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(45)
        peer.connect(endpoint)
        peer.sendall(data)
        peer.shutdown(socket.SHUT_WR)
        with peer.makefile('rb') as stream:
            reply = receive(stream)
    if 'problems' in reply:
        raise CompileError(reply['problems'])
    if 'error' in reply:
        raise ValueError(reply['error'])
    return reply['compiled']


def serve():
    from jiuwenswarm.factory import planner_versions
    from jiuwenswarm.factory.plan_compile import CompileError

    # systemd accepts the stream. Paths, commands and sandbox settings are fixed locally.
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        if struct.unpack('3i', credentials)[1] != os.getuid():
            raise PermissionError('Planner compiler peer UID differs')
    try:
        packet = receive(sys.stdin.buffer)
        if set(packet) != {'host', 'source', 'ir', 'selection', 'task_input', 'catalog'}:
            raise ValueError('Unexpected planner compiler request')
        if packet.pop('host') != planner_versions.host_revision():
            raise ValueError('Planner compiler host revision differs')
        source = packet.pop('source').encode('utf-8')
        result = dict(compiled=planner_versions.isolated_compile(source, **packet))
    except CompileError as exc:
        result = dict(problems=exc.problems)
    except (ValueError, OSError, TypeError, KeyError) as exc:
        result = dict(error=str(exc)[:400])
    sys.stdout.buffer.write(encode(result))


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
    serve()
