"""Content-addressed build results: build once per key, reuse everywhere else.

A build is named by what decides its output::

    key = sha256(canonical({source_tree, recipe_sha256, flags, toolchain, target_platform, deps}))

``key_for`` computes it; ``record`` keeps the build receipt and its artifact digests under that
key; ``lookup`` returns the receipt again (or None) after checking that every artifact it names
still exists with its size, and logs the reuse. A second request with the same key gets the
existing receipt instead of compiling; when the key changes, warm build slots and ccache
(``lab_build``) keep the rebuild incremental. Verifiers and node checks call ``lookup`` and never
build themselves.

The index lives beside the factory store (``<FACTORY_HOME>/build-cache``) or in any directory::

    <root>/<key>.json          the receipt (written once, atomically)
    <root>/<key>.reuse.jsonl   one line per reuse (who, when)
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

KEY = re.compile(r'^[0-9a-f]{64}$')
FORMAT = 'factory.build-cache/1'


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def toolchain_id(versions):
    """A stable id for tool versions (``{'cmake': '...', 'nvcc': '...'}``) or a builder image digest."""
    if isinstance(versions, str):
        return versions
    return hashlib.sha256(_canonical(versions or {}).encode()).hexdigest()


def key_for(source_tree, recipe_sha256, flags=(), toolchain=None, target_platform=None, deps=(), packaging=None):
    """The build key. ``deps`` are (name, tree) pairs or dicts with ``name`` and ``head_tree``; ``packaging``
    names the builder's packaging version, so a change in how results are packaged never reuses an old one."""
    if not isinstance(source_tree, str) or not source_tree:
        raise ValueError('source_tree is the git tree (or content digest) of the exact source')
    rows = sorted((d['name'], d['head_tree']) if isinstance(d, dict) else tuple(d) for d in deps)
    identity = dict(source_tree=source_tree, recipe_sha256=recipe_sha256, flags=list(flags),
                    toolchain=toolchain_id(toolchain) if toolchain is not None else None,
                    target_platform=target_platform, deps=[list(r) for r in rows])
    if packaging is not None:
        identity['packaging'] = packaging
    return hashlib.sha256(_canonical(identity).encode()).hexdigest()


def _root(where):
    if isinstance(where, (str, os.PathLike)):
        root = Path(where).expanduser()
    else:  # a factory Store: the index sits beside it
        root = Path(where.home) / 'build-cache'
    root.mkdir(parents=True, exist_ok=True)
    return root


def _check(key):
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise ValueError('A build key is 64 hex characters (key_for)')
    return key


def record(where, key, receipt, artifacts=None):
    """Keep ``receipt`` under ``key``. ``artifacts`` maps names to {path, sha256, size} (or a path).

    The first record wins: a key names one result. Returns the stored entry.
    """
    root = _root(where)
    target = root / f'{_check(key)}.json'
    if target.is_file():
        return json.loads(target.read_text())
    described = {}
    for name, item in (artifacts or {}).items():
        if not isinstance(item, dict):
            path = Path(item)
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1 << 20), b''):
                    digest.update(block)
            item = dict(path=str(path), sha256=digest.hexdigest(), size=path.stat().st_size)
        described[name] = dict(item)
    entry = dict(format=FORMAT, key=key, receipt=receipt, artifacts=described, recorded=time.time())
    fd, temporary = tempfile.mkstemp(dir=root, prefix='.pending-')
    with os.fdopen(fd, 'w') as stream:
        stream.write(_canonical(entry))
    try:
        os.link(temporary, target)  # never replaces an existing entry
    except FileExistsError:
        pass
    finally:
        Path(temporary).unlink(missing_ok=True)
    return json.loads(target.read_text())


def lookup(where, key, by=None, check=None):
    """The receipt built under ``key`` (with ``reused: True``), or None.

    Every artifact must still exist with its recorded size; ``check`` (a callable taking the
    entry) may add a check of its own, for example that a Docker image is still present. A hit
    is logged with ``by`` (who reused it).
    """
    root = _root(where)
    path = root / f'{_check(key)}.json'
    if not path.is_file():
        return None
    entry = json.loads(path.read_text())
    for item in entry['artifacts'].values():
        location = item.get('path')
        if location and (not Path(location).is_file() or Path(location).stat().st_size != item.get('size')):
            return None
    if check is not None and not check(entry):
        return None
    with (root / f'{key}.reuse.jsonl').open('a') as stream:
        stream.write(_canonical(dict(at=time.time(), by=by)) + '\n')
    return dict(entry['receipt'], reused=True, build_key=key, artifacts=entry['artifacts'])


def reuses(where, key):
    path = _root(where) / f'{_check(key)}.reuse.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []
