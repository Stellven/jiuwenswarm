"""Git-sourced packages in uv.lock, for deploy/factory/Dockerfile.studio (stdlib only).

  python studio_lock_git.py uv.lock names            one package name per line (for uv export --no-emit-package)
  python studio_lock_git.py uv.lock specs <dir> [name ...]
                                                     one install spec per line (only the named packages, if any):
                                                     <dir>/<name> when that holds a checkout (pyproject.toml or
                                                     setup.py), else git+<repository>@<locked commit>[#subdirectory=<sub>]

Hashes cannot pin a git source; the locked commit does. A checkout handed in through <dir> must be that commit
(the build context "gitdeps", see Dockerfile.studio).
"""
from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit


def git_packages(lock_path: str) -> list[dict]:
    lock = tomllib.loads(Path(lock_path).read_text(encoding='utf-8'))
    found = []
    for package in lock.get('package', []):
        source = package.get('source', {})
        if 'git' not in source:
            continue
        url = urlsplit(source['git'])
        query = parse_qs(url.query)
        found.append({
            'name': package['name'],
            'repository': urlunsplit((url.scheme, url.netloc, url.path, '', '')),
            'commit': url.fragment,
            'subdirectory': query.get('subdirectory', [''])[0],
        })
    return found


def spec(package: dict, local: Path | None) -> str:
    if local is not None:
        checkout = local / package['name']
        if (checkout / 'pyproject.toml').is_file() or (checkout / 'setup.py').is_file():
            return str(checkout)
    if not package['commit']:
        raise SystemExit(f"uv.lock pins no commit for {package['name']}")
    text = f"git+{package['repository']}@{package['commit']}"
    return text + (f"#subdirectory={package['subdirectory']}" if package['subdirectory'] else '')


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ('names', 'specs'):
        print(__doc__, file=sys.stderr)
        return 2
    packages = git_packages(argv[0])
    if argv[1] == 'names':
        lines = [p['name'] for p in packages]
    else:
        local = Path(argv[2]) if len(argv) > 2 else None
        wanted = set(argv[3:])
        lines = [spec(p, local) for p in packages if not wanted or p['name'] in wanted]
    print('\n'.join(lines))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
