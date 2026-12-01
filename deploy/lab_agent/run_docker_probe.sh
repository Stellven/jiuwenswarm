#!/usr/bin/env bash
# Exercise the real Spark service and a temporary loopback-only Muk Manager; keep all run evidence.
set -euo pipefail
if [[ $# != 2 && !( $# == 4 && $1 != --fixture && $3 == --host-lock ) ]]; then
    echo "For simulated Docker with an actual HTTP exchange: $0 --fixture NEW_ABSOLUTE_EVIDENCE_DIRECTORY" >&2
    echo "Usage: $0 NEW_ABSOLUTE_EVIDENCE_DIRECTORY LOCAL_ARM64_PYTHON_IMAGE@sha256:DIGEST [--host-lock PATH]" >&2
    exit 2
fi
repo=$(cd "$(dirname "$0")/../.." && pwd)
python=$(command -v "${PYTHON:-python3}")
python=$(realpath -s "$python")
runtime=$(mktemp -d)
trap 'rm -rf -- "$runtime"' EXIT
"$repo/deploy/lab_agent/prepare_muk_runtime.sh" "$runtime/source"
ln -s "$repo/deploy" "$runtime/source/deploy"
cd "$runtime/source"
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$runtime/source" FACTORY_EXTENSIONS=
if [[ $1 == --fixture ]]; then
    "$python" "$repo/tests/unit_tests/lab_agent/fake_docker_cli.py" --fixture "$2"
else
    "$python" -m deploy.lab_agent.docker_probe_roundtrip "$@"
fi
