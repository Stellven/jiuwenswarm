#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
python=${FACTORY_PYTHON:-python3}
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    printf '%s\n' 'Install Python 3.11 or newer, or set FACTORY_PYTHON to its executable.' >&2
    exit 1
fi

frontend="$repo/jiuwenswarm/channels/web/frontend"
if [[ ! -f "$frontend/dist/index.html" ]]; then
    (
        cd -- "$frontend"
        if command -v node >/dev/null && [[ -f node_modules/vite/bin/vite.js ]]; then
            node node_modules/vite/bin/vite.js build
        elif command -v node >/dev/null && command -v npm >/dev/null; then
            npm ci
            node node_modules/vite/bin/vite.js build
        else
            printf '%s\n' 'Install Node.js and npm, or use a checkout with a prebuilt frontend dist/.' >&2
            exit 1
        fi
    )
fi

"$python" -m venv "$repo/.venv"
"$repo/.venv/bin/python" -m pip install -r "$repo/deploy/factory/requirements-cockpit.txt"
bin="$HOME/.local/bin"
mkdir -p -- "$bin"
{
    printf '#!/usr/bin/env bash\n'
    printf 'cd -- %q || exit 1\n' "$repo"
    printf 'exec .venv/bin/python -m deploy.factory.cockpit_desktop "$@"\n'
} > "$bin/factory-cockpit"
chmod 755 "$bin/factory-cockpit"
printf 'Installed %s\n' "$bin/factory-cockpit"
if [[ ":${PATH}:" != *":$bin:"* ]]; then
    printf '%s\n' 'To run factory-cockpit by name, add it to this shell with export PATH="$HOME/.local/bin:$PATH"'
fi
