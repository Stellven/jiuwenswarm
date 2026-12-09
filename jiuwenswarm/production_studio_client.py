"""Local Factory clients use the managed Studio's configured Unix socket."""
import json
from pathlib import Path
import subprocess


def settings():
    for path in (Path('/etc/jiuwenswarm/production-studio.json'),
                 Path.home() / '.config/jiuwenswarm/production-studio.json'):
        try:
            raw = path.read_text(encoding='utf-8')
        except FileNotFoundError:
            continue
        config = json.loads(raw)
        for field in ('socket', 'registry'):
            if not isinstance(config.get(field), str) or not Path(config[field]).is_absolute():
                raise ValueError(f'{path} requires an absolute {field} path')
        return config
    return None


def request(socket, path, payload=None):
    command = ['curl', '--silent', '--show-error', '--fail-with-body', '--max-time', '180',
               '--unix-socket', socket, 'http://localhost/api/factory/' + path]
    if payload is not None:
        command.extend(['--header', 'Origin: http://localhost',
                        '--header', 'Content-Type: application/json', '--data-binary', '@-'])
    result = subprocess.run(command, input=json.dumps(payload) if payload is not None else None,
                            text=True, capture_output=True)
    if result.returncode:
        raise ValueError((result.stdout or result.stderr).strip()[:500])
    return json.loads(result.stdout)
