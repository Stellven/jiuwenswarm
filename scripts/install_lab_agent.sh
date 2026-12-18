#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd -- "$repo"
python=${FACTORY_PYTHON:-python3}
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    printf '%s\n' 'Install Python 3.11 or newer, or set FACTORY_PYTHON to its executable.' >&2
    exit 1
fi

"$python" -m venv .venv
.venv/bin/python -m pip install -r deploy/factory/requirements.txt

exec .venv/bin/python -m deploy.factory.lab_agent_bootstrap --init "$@"
