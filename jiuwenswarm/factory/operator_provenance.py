"""Source identity for Factory operator, service and wave execution receipts."""

import os
from pathlib import Path
import re
import subprocess

REVISION_HEADER = 'X-Factory-Revision'
REVISION_SOURCE_HEADER = 'X-Factory-Revision-Source'
SERVICE_HEADER = 'X-Factory-Service'


def full_revision(value):
    return isinstance(value, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value) is not None


def source_revision():
    root = Path(__file__).resolve().parents[2]
    if (root / '.git').exists():
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env['GIT_OPTIONAL_LOCKS'] = '0'

        def git(*args):
            result = subprocess.run(
                ['git', '-C', str(root), *args], env=env, capture_output=True, text=True, timeout=2,
            )
            return result.stdout.strip() if result.returncode == 0 else None

        try:
            revision = git('rev-parse', '--verify', 'HEAD^{commit}')
            if full_revision(revision):
                changed = git('status', '--porcelain', '--untracked-files=normal')
                return {'sha': revision, 'source': 'checkout_head',
                        'tree': 'unavailable' if changed is None else 'modified' if changed else 'clean'}
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        revision = os.environ.get('FACTORY_BUILD_REVISION')
        if full_revision(revision):
            return {'sha': revision, 'source': 'build_metadata'}
    return {'sha': None, 'source': 'unavailable'}


def revision_headers(revision):
    if not revision['sha']:
        return {}
    source = revision['source']
    if 'tree' in revision:
        source = f"{source}/{revision['tree']}"
    return {REVISION_HEADER: revision['sha'], REVISION_SOURCE_HEADER: source}
