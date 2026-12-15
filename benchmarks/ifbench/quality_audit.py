"""Bind retained completion rows to the local process launched by IFBench."""
import json
import os
from pathlib import Path
import re
import shlex

from .bundle import digest


def endpoint(engine):
    command = engine['command']
    args = iter(shlex.split(command) if isinstance(command, str) else command)
    options = {}
    for argument in args:
        key, equal, value = argument.partition('=')
        if key in ('--host', '--port'):
            if key in options:
                raise ValueError('Ambiguous managed server endpoint')
            options[key] = value if equal else next(args, '')
    host = options.get('--host', '127.0.0.1')
    port = int(options.get('--port', '8080'))
    if host not in ('127.0.0.1', 'localhost') or not 0 < port <= 65535:
        raise ValueError('Quality import requires a managed loopback server')
    return f'http://{host}:{port}'


def listener(pid, port):
    """Only attest the exclusive IPv4 loopback listener owned by this child."""
    proc = Path('/proc') / str(pid)
    inodes = set()
    for fd in (proc / 'fd').iterdir():
        try:
            inodes.add(os.readlink(fd))
        except FileNotFoundError:
            continue
    matches = []
    for line in (proc / 'net/tcp').read_text().splitlines()[1:]:
        fields = line.split()
        if fields[3] == '0A' and fields[1] == f'0100007F:{port:04X}':
            matches.append(fields[9])
    if len(matches) != 1 or f'socket:[{matches[0]}]' not in inodes:
        raise ValueError('Managed process does not own the inference endpoint')
    return matches[0]


def managed_server(manifest, pid, upstream):
    """Unverifiable runs still retain diagnostics, without a certification binding."""
    try:
        addr = endpoint(manifest['engine'])
        if upstream.rstrip('/') != addr or not pid:
            return None
        port = int(addr.rsplit(':', 1)[1])
        return dict(run_id=manifest['run_id'], upstream=addr, pid=pid,
                    executable_sha256=digest(Path(f'/proc/{pid}/exe')), socket=listener(pid, port))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def verify_requests(data, manifest, server, benchmark, rows, filters):
    if (not isinstance(server, dict) or server.get('run_id') != manifest['run_id']
            or server.get('upstream') != endpoint(manifest['engine'])
            or server.get('executable_sha256') != manifest['engine']['executable_sha256']
            or not server.get('socket') or type(server.get('pid')) is not int or server['pid'] <= 0):
        raise ValueError('Missing or inconsistent managed server binding')
    observed, ids = {}, set()
    for raw in data.splitlines():
        event = json.loads(raw)
        if event.get('benchmark') != benchmark:
            continue
        request = event['request']
        prompt = request.get('prompt')
        if isinstance(prompt, list) and len(prompt) == 1:
            prompt = prompt[0]
        if (event.get('managed_server') != server or event.get('upstream') != server['upstream']
                or event.get('endpoint') != '/v1/completions' or event.get('http_status') != 200
                or event.get('ok') is not True or event.get('error') or not isinstance(prompt, str)
                or prompt in observed or not event.get('request_id') or event['request_id'] in ids):
            raise ValueError('Ambiguous or misdirected managed completion')
        ids.add(event['request_id'])
        observed[prompt] = event['text']
    regex, = (step['regex_pattern'] for step in filters if step['function'] == 'regex')
    for row in rows:
        prompt = row['arguments']['gen_args_0']['arg_0']
        text = observed.pop(prompt, None)
        if not isinstance(text, str) or row.get('resps') != [[text]]:
            raise ValueError('Scored response differs from the managed request audit')
        match = re.search(regex, text)
        answer = match.group(1) if match else '[invalid]'
        if row['filtered_resps'] != [answer]:
            raise ValueError('GSM8K answer differs from the managed response')
    if observed:
        raise ValueError('Unexpected unscored managed completion')
