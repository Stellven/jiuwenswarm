"""Host-enrolled, content-addressed inputs for a frozen dispatch."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat

from .store import FactoryError

PACK_CC = 'weights.build_weight_pack_compiler'
PACK_OPERATION = 'inspect_pack'
PACK_CAPABILITY = f'{PACK_CC}.{PACK_OPERATION}'
PACK_INPUTS = frozenset({'publisher_manifest', 'receiver_inventory', 'readonly_pack_locator'})
INPUT_BINDINGS = PACK_INPUTS | {'operator'}
SHA256 = re.compile(r'^[a-f0-9]{64}$')


def resolve(store, task_id, name, declared):
    """Bind an immutable declaration to the exact artifact in a trusted host enrollment."""
    candidates = []
    for observation_id, raw, artifacts, host_run in store._db.execute(
            'SELECT obs_id, "values", source_artifacts, host_run FROM observations '
            'WHERE task_id=? AND kind=? ORDER BY rowid', (task_id, 'operator_input')):
        if not json.loads(host_run or '{}'):
            continue
        values = json.loads(raw)
        aid = values.get('artifact_id')
        if not isinstance(aid, str) or aid not in json.loads(artifacts or '[]'):
            continue
        record = store._db.execute(
            'SELECT sha256, size, media_type FROM artifacts WHERE task_id=? AND artifact_id=?',
            (task_id, aid)).fetchone()
        if record is None:
            continue
        exact = record['sha256'] == declared['sha256']
        if values.get('key') == name or exact:
            candidates.append((observation_id, aid, values, record, exact))
    if not candidates:
        raise ValueError(f'contract:{name} has no host-enrolled artifact matching its immutable declaration')
    # A trusted exact read can satisfy the declaration without borrowing a similarly named file.
    observation_id, aid, values, record, exact = max(candidates, key=lambda row: (row[4], row[2].get('key') == name))
    if (not exact or record['size'] != declared['size'] or record['media_type'] != declared['media_type']
            or values.get('sha256', record['sha256']) != record['sha256']
            or values.get('bytes', record['size']) != record['size']):
        raise ValueError(f'contract:{name} host enrollment differs from the declared digest, size or media type')
    try:
        store.read_artifact(task_id, aid)
    except FactoryError as exc:
        raise ValueError(f'contract:{name} host artifact failed byte verification: {exc}') from exc
    return dict(kind=declared['binding'], artifact_id=aid, observation_id=observation_id,
                sha256=record['sha256'], size=record['size'], media_type=record['media_type'])


def _json_artifact(store, task_id, pin):
    try:
        value = json.loads(store.artifact_bytes(task_id, pin['artifact_id']))
    except (ValueError, FactoryError) as exc:
        raise ValueError(f'{pin["kind"]} is not readable verified JSON') from exc
    if not isinstance(value, dict):
        raise ValueError(f'{pin["kind"]} must be a JSON object')
    return value


def _members(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError('Pack evidence must declare an ordered list of shards')
    members = []
    for entry in rows:
        if not isinstance(entry, dict):
            raise ValueError('Pack shard evidence must be an object')
        name = entry.get('name', entry.get('file'))
        size = entry.get('size', entry.get('bytes'))
        sha = entry.get('sha256')
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+\.gguf', name)
                or type(size) is not int or size <= 0 or not isinstance(sha, str) or not SHA256.fullmatch(sha)):
            raise ValueError('Pack shard must name a GGUF file, positive byte size and SHA-256')
        members.append(dict(name=name, size=size, sha256=sha))
    if len({row['name'] for row in members}) != len(members):
        raise ValueError('Pack shard file names must be unique')
    return members


def file_identity(path):
    status = path.lstat()
    if not stat.S_ISREG(status.st_mode):
        raise ValueError(f'Pack shard {path.name} is not a regular file')
    return dict(device=status.st_dev, inode=status.st_ino, size=status.st_size,
                mtime_ns=status.st_mtime_ns, ctime_ns=status.st_ctime_ns)


def readonly_path(path):
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def pack_scope(store, task_id, inputs):
    """Join publisher, authenticated cache and immutable read-only source custody before exposing the operation."""
    pins = {}
    for pin in inputs.values():
        enrollment = pin.get('enrollment') or {}
        kind = enrollment.get('kind')
        if kind in PACK_INPUTS:
            if kind in pins:
                raise ValueError(f'Duplicate typed pack input {kind}')
            pins[kind] = enrollment
    if set(pins) != PACK_INPUTS:
        raise ValueError('Read-only pack inspection needs publisher manifest, receiver inventory and approved locator')
    publisher = _json_artifact(store, task_id, pins['publisher_manifest'])
    inventory = _json_artifact(store, task_id, pins['receiver_inventory'])
    locator = _json_artifact(store, task_id, pins['readonly_pack_locator'])
    repo, revision = publisher.get('repo'), publisher.get('revision')
    if (not isinstance(repo, str) or not repo or not isinstance(revision, str)
            or not re.fullmatch(r'[a-f0-9]{40,64}', revision)):
        raise ValueError('Publisher manifest does not name an immutable repository revision')
    members = _members(publisher.get('members'))
    digest = pins['publisher_manifest']['sha256']
    if (inventory.get('format') != 'factory.receiver-pack-inventory/1'
            or inventory.get('publisher_manifest_sha256') != digest
            or not isinstance(inventory.get('receiver'), str) or not inventory['receiver']
            or not isinstance(inventory.get('request_id'), str) or not inventory['request_id']
            or inventory.get('missing') != [] or _members(inventory.get('members')) != members):
        raise ValueError('Authenticated receiver custody does not match the publisher manifest')
    if (locator.get('format') != 'factory.readonly-pack-locator/1'
            or locator.get('publisher_manifest_sha256') != digest
            or locator.get('receiver_inventory_sha256') != pins['receiver_inventory']['sha256']
            or _members(locator.get('members')) != members):
        raise ValueError('Approved read-only locator does not match the publisher and receiver evidence')
    relative = locator.get('workspace_path')
    if not isinstance(relative, str) or not relative:
        raise ValueError('Approved pack locator needs a workspace-relative path')
    path = Path(relative)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('Approved pack locator must stay beneath the owned workspace')
    workspace = store.home / 'agent-workspace'
    candidate = workspace / path
    try:
        if (workspace.resolve(strict=True) != workspace or candidate.resolve(strict=True) != candidate
                or candidate == workspace or not candidate.is_dir() or not readonly_path(candidate)):
            raise ValueError('Approved pack locator must be a real read-only directory in the owned workspace')
        from .ccs.weight_pack_compiler.helpers.gguf_pack import shard_paths
        if [file.name for file in shard_paths(candidate / members[0]['name'])] != [row['name'] for row in members]:
            raise ValueError('Approved members do not match the GGUF split naming and order')
        stamps = {member['name']: file_identity(candidate / member['name']) for member in members}
    except OSError as exc:
        raise ValueError('Approved read-only pack is unavailable') from exc
    if stamps != locator.get('file_identities') or any(stamps[row['name']]['size'] != row['size'] for row in members):
        raise ValueError('Read-only pack file identity or size changed after host custody verification')
    return dict(operation=PACK_CAPABILITY, workspace_path=path.as_posix(), publisher_repo=repo,
                publisher_revision=revision, members=members)


def record_pack_inspection(store, task_id, node_id, binding, receipt, *, caller_pack, native_pack):
    """Make the actual CC result and its pre-dispatch custody available to the node's reviewers."""
    scope = binding['pack_inspection']
    manifest = receipt['outputs']['manifest']
    observed = [{'name': row['name'], 'size': row['bytes']} for row in manifest['files']]
    expected = [{key: member[key] for key in ('name', 'size')} for member in scope['members']]
    if observed != expected:
        raise ValueError('Native header census does not match the pre-dispatch ordered split inventory')
    call_id = receipt['call']
    artifact_id = f'pack-inspection-receipt:{call_id}'
    native_data = (store.home / 'ccstore' / 'attempts' / call_id / 'receipt.json').read_bytes()
    if json.loads(native_data) != receipt:
        raise ValueError('Retained native pack receipt differs from the observed capability result')
    store.put_artifact(task_id, artifact_id, native_data, 'application/json', call_id)
    obs_id = f'pack-inspection:{call_id}'
    from .store import NotFound

    try:
        stored = store.read(task_id, obs_id)
    except NotFound:
        inputs = {name: pin for name, pin in binding['inputs'].items()
                  if (pin.get('enrollment') or {}).get('kind') in PACK_INPUTS}
        evidence = [artifact_id, *(pin['enrollment']['artifact_id'] for pin in inputs.values())]
        stored = store.append_observation(task_id, dict(obs_id=obs_id, kind='pack_inspection', source_artifacts=evidence,
            host_run=dict(by='scoped native pack inspection', call_id=call_id, dispatch_digest=binding['digest']),
            values=dict(node_id=node_id, dispatch_digest=binding['digest'], release=receipt['release'],
                        bound_inputs=inputs, publisher_repo=scope['publisher_repo'],
                        publisher_revision=scope['publisher_revision'], members=scope['members'],
                        invocation=dict(caller_pack=caller_pack, native_pack=native_pack),
                        tensors=manifest['tensors'], total_bytes=manifest['total_bytes'], census=manifest['census']),
            limitations='Fresh GGUF headers and tensor census. Body identity comes from the admitted read-only source and authenticated receiver custody.'))
    if stored['values']['dispatch_digest'] != binding['digest']:
        raise ValueError('Native pack receipt belongs to a different dispatch')
    return dict(observation_id=obs_id, artifact_id=artifact_id)
