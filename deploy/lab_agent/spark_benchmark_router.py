"""Dispatch sealed compiled workloads to locally installed benchmark adapter versions."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys

from jiuwenswarm.factory.lab_manager import PAIRED_VERIFICATION_EXTENSION


CURRENT = Path(__file__).with_name('spark_command_adapter.py')


def adapter_for_package(package, retained_dir):
    """Select an exact retained adapter for a delivery with one benchmark version."""
    contract_extensions = package['contract']['document'].get('extensions') or {}
    if PAIRED_VERIFICATION_EXTENSION in contract_extensions:
        return CURRENT  # Stage 1 has its own runner and does not consume the compiled test pin.
    extensions = package['lab_task'].get('extensions') or {}
    compiled = extensions.get('factory.lab-package-v2') or {}
    pins = {test['benchmark']['sha256'] for test in compiled.get('tests', [])
            if test['benchmark']['ref'] == 'llama-server' and test['profiled'] is False}
    if len(pins) != 1:
        return CURRENT
    digest, = pins
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        return CURRENT
    with CURRENT.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() == digest:
            return CURRENT

    # Only the worker operator installs executable adapter sources here. The
    # package can select a digest, and never supplies a filesystem path or code.
    path = retained_dir / f'{digest}.py'
    try:
        with path.open('rb') as stream:
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    except FileNotFoundError:
        return CURRENT  # The current adapter reports the usual per-test digest mismatch.
    if actual != digest:
        raise ValueError(f'Retained benchmark adapter {path} does not match SHA-256 {digest}')
    return path


def main():
    args = sys.argv[1:]
    retained = os.environ.get('FACTORY_LAB_BENCHMARK_ADAPTERS')
    adapter = CURRENT
    if retained and args and args[0] != '--recover':
        package_args = args[1:] if args[0] == '--preflight' else args
        if package_args:
            try:
                package = json.loads(Path(package_args[0]).read_bytes())
                adapter = adapter_for_package(package, Path(retained))
            except (OSError, KeyError, TypeError, ValueError) as exc:
                print(f'Cannot select Spark benchmark adapter: {exc}', file=sys.stderr)
                return 2
    os.execv(sys.executable, [sys.executable, str(adapter), *args])


if __name__ == '__main__':
    raise SystemExit(main())
