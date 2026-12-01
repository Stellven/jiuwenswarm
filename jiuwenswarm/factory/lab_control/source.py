"""Freeze a shared-tree commit without consulting or modifying its working files."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile


def _git(directory, *args):
    result = subprocess.run(
        ['git', '-C', str(directory), *args], check=True, capture_output=True, text=True,
        timeout=300,
    )
    return result.stdout.strip()


def freeze_source(manager, signal, shared_roots):
    """Use a private bare repository to pin HEAD for upstream source_bundle().

    Fetching local immutable objects avoids both a mutable HEAD race and upstream
    make_bundle's temporary ref creation in the Scheduler's shared checkout.
    No checkout hooks, working-tree edits, network remotes or arbitrary ref names
    are involved. A deleted/unavailable commit fails closed.
    """
    source = signal.source_ref
    checkout = Path(source['checkout']).expanduser().resolve(strict=True)
    if not any(checkout.is_relative_to(Path(root).resolve()) for root in shared_roots):
        raise ValueError('source_ref.checkout must be inside a registered shared root')
    commit, base = source['commit'], source.get('base', source['commit'])
    if _git(checkout, 'rev-parse', '--verify', commit + '^{commit}') != commit:
        raise ValueError('source_ref.commit must name an exact commit')
    tree = _git(checkout, 'rev-parse', commit + '^{tree}')
    with tempfile.TemporaryDirectory(prefix='control-source-', dir=manager.store.home) as scratch:
        _git(scratch, 'init', '--bare', '--quiet')
        _git(scratch, '-c', 'protocol.file.allow=always', 'fetch', '--quiet', '--no-tags',
             str(checkout), commit, base)
        _git(scratch, 'update-ref', 'HEAD', commit)
        bundle = manager.source_bundle(
            signal.task_id, scratch, base, source['recipe'],
            repository=source.get('repository'), include_base=True, worktree=False,
        )
    if bundle['subject']['identity']['head_tree'] != tree:
        raise ValueError('Frozen source tree does not match source_ref.commit')
    return bundle
