"""CCv2 entry point for discovery-authored Python, always inside Bubblewrap."""
from __future__ import annotations

import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile


LIMIT = 65536


def _worker():
    import resource

    resource.setrlimit(resource.RLIMIT_NPROC, (16, 16))
    actor = runpy.run_path('/candidate/actor.py')['validate']
    result = actor(json.loads(sys.stdin.buffer.read(LIMIT)))
    print(json.dumps(result, allow_nan=False))


def _sandbox(entry, argument):
    # Fixed executable paths and mounts. The authored code receives only the
    # JSON argument, its own read-only package and the system Python runtime.
    command = [
        '/usr/bin/prlimit', '--as=268435456', '--cpu=3', '--fsize=65536',
        '--nofile=32', '--',
        '/usr/bin/bwrap', '--unshare-all', '--unshare-user', '--disable-userns',
        '--die-with-parent', '--new-session', '--cap-drop', 'ALL',
        '--clearenv', '--ro-bind', '/usr', '/usr', '--dev', '/dev', '--size', '8388608', '--tmpfs', '/tmp',
    ]
    for directory in ('/lib', '/lib64'):
        if Path(directory).exists():
            command.extend(['--ro-bind', directory, directory])
    command.extend([
        '--ro-bind', str(entry.parent), '/candidate', '--chdir', '/tmp',
        '/usr/bin/python3', '-I', '-B', '/candidate/discovery_native.py', '--worker',
    ])
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as diagnostics:
        proc = subprocess.run(command, input=argument, stdout=output, stderr=diagnostics, timeout=7, check=False)
        if proc.returncode:
            diagnostics.seek(0)
            failure = diagnostics.read(200)
            if b'bwrap:' in failure or b'prlimit:' in failure:
                raise OSError('The host could not start the isolated candidate runtime')
            raise ValueError('Candidate execution failed inside the isolated runtime')
        output.seek(0)
        result = json.loads(output.read(LIMIT))
    return result


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _check(entry):
    plan = json.loads((entry.parent.parent / 'CHECKER.json').read_bytes())
    checks = []
    for case in plan['cases']:
        try:
            result = _sandbox(entry, _canonical(case['argument']).encode())
            checks.append({'name': case['name'], 'passed': _canonical(result) == _canonical(case['expected'])})
        except (TypeError, ValueError, KeyError, subprocess.TimeoutExpired):
            checks.append({'name': case['name'], 'passed': False})
    return {'passed': all(check['passed'] for check in checks), 'checks': checks}


def main():
    if sys.argv[1:] == ['--worker']:
        _worker()
        return
    try:
        request = json.loads(sys.stdin.buffer.read(LIMIT))
        entry = Path(__file__).resolve()
        if request['capability'].startswith('factory_check_'):
            result = _check(entry)
        else:
            argument = _canonical(request['inputs']['argument']).encode()
            result = _sandbox(entry, argument)
        reply = {'outcome': 'ok', 'outputs': {'result': result}}
    except OSError:
        reply = {'outcome': 'error', 'error': {'code': 'ISOLATION_UNAVAILABLE',
                                               'message': 'The isolated candidate runtime is unavailable'}}
    except (TypeError, ValueError, KeyError, subprocess.TimeoutExpired):
        reply = {'outcome': 'error', 'error': {'code': 'CANDIDATE_EXECUTION_FAILED',
                                               'message': 'Candidate did not return a valid result within its limits'}}
    print(json.dumps(reply, allow_nan=False))


if __name__ == '__main__':
    main()
