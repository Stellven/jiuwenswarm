#!/usr/bin/env bash
# Start the interactive single-request fixture with the actual pinned factory mailbox.
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
python=$(command -v "${PYTHON:-python3}")
python=$(realpath -s "$python")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
"$repo/deploy/lab_agent/prepare_muk_runtime.sh" "$work/runtime"
ln -s "$repo/deploy" "$work/runtime/deploy"
cd "$work/runtime"
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$work/runtime" FACTORY_EXTENSIONS=
"$python" -m deploy.lab_agent.serve_mailbox_demo "$@"
