#!/usr/bin/env bash
# Exercise the actual pinned factory code with the current working tree's Spark Agent.
set -euo pipefail

if [[ $# -gt 1 || ($# == 1 && $1 != --all) ]]; then
    echo "Usage: $0 [--all]" >&2
    exit 2
fi
repo=$(cd "$(dirname "$0")/../.." && pwd)
python=$(command -v "${PYTHON:-python3}")
python=$(realpath -s "$python")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
"$repo/deploy/lab_agent/prepare_muk_runtime.sh" "$work/runtime"
ln -s "$repo/deploy" "$work/runtime/deploy"
cd "$work/runtime"
if [[ ${1:-} == --all && -n ${PYTHONPATH:-} ]]; then
    # A caller may supply its already-installed optional benchmark packages for the full suite.
    export PYTHONPATH="$work/runtime:$PYTHONPATH"
else
    export PYTHONPATH="$work/runtime"
fi
export PYTHONDONTWRITEBYTECODE=1 FACTORY_EXTENSIONS=
"$python" -c 'from jiuwenswarm.factory.lab_manager import LabManager; from jiuwenswarm.factory.lab_http import MailboxServer'
if [[ ${1:-} == --all ]]; then
    # The standalone real-container check has its own operator opt-in.
    SPARK_AGENT_CPU_DOCKER_TEST=0 "$python" -m unittest discover -v -s "$repo/tests/unit_tests/lab_agent"
    exit
fi
"$python" -m unittest discover -v \
    -s "$repo/tests/unit_tests/lab_agent" -p test_muk_integration.py
"$python" -m unittest discover -v \
    -s "$repo/tests/unit_tests/lab_agent" -p test_docker_probe_exchange.py
