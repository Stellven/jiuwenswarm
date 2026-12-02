"""Static measurement of an executable from an operator-admitted OCI image."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile

from jiuwenswarm.factory.release import _oci_blob
from jiuwenswarm.factory.store import Store


def checked_blob(layout, descriptor):
    digest = descriptor['digest']
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('Invalid OCI descriptor digest')
    path = _oci_blob(layout, digest)
    if path.resolve(strict=True) != path:
        raise ValueError('Linked OCI blob path')
    stream = path.open('rb')
    try:
        if os.fstat(stream.fileno()).st_size != descriptor['size'] or hashlib.file_digest(stream, 'sha256').hexdigest() != digest[7:]:
            raise ValueError(f'OCI blob differs from its descriptor: {digest}')
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise


def metadata(layout, descriptor):
    if not 0 < descriptor['size'] <= 16 << 20:
        raise ValueError('Unsupported OCI metadata size')
    with checked_blob(layout, descriptor) as stream:
        return json.load(stream)


def layer_member(stream, wanted):
    """Apply same-layer entries before whiteouts of inherited entries, independent of tar order."""
    parts = wanted.split('/')
    parents = {'/'.join(parts[:i]) for i in range(1, len(parts))}
    masks = {'/'.join(parts[:i] + ['.wh.' + parts[i]]) for i in range(len(parts))}
    masks.update('/'.join(parts[:i] + ['.wh..wh..opq']) for i in range(len(parts)))
    found, hidden, blocked = None, False, False
    with tarfile.open(fileobj=stream, mode='r|*') as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or '..' in path.parts:
                raise ValueError('Unsafe member path in OCI layer')
            name = str(path)
            if name in masks:
                hidden = True
            elif name in parents and not member.isdir():
                blocked = True
            elif name == wanted:
                if found is not None or not member.isfile():
                    raise ValueError('Executable is ambiguous or not a regular file')
                with archive.extractfile(member) as data:
                    found = dict(bytes=member.size, sha256=hashlib.file_digest(data, 'sha256').hexdigest())
    if blocked or (found is None and hidden):
        raise ValueError('Executable is masked in the effective OCI filesystem')
    return found


def measure(layout, image, expected):
    layout = Path(layout)
    path = expected['path']
    if not path.startswith('/') or str(PurePosixPath(path)) != path or '..' in PurePosixPath(path).parts:
        raise ValueError('Expected an absolute canonical OCI member path')
    if image['executable'] != expected:
        raise ValueError('Executable pin disagrees between enrolled inputs')
    platform = image['platform']
    index = layout / 'index.json'
    if index.resolve(strict=True) != index or index.stat().st_size > 16 << 20:
        raise ValueError('Invalid OCI layout index')
    entries = list(json.loads(index.read_bytes())['manifests'])
    seen = set()
    while entries:
        entry = entries.pop()
        if entry['digest'] in seen:
            continue
        seen.add(entry['digest'])
        if len(seen) > 128:
            raise ValueError('OCI index nesting exceeds inspection limit')
        if entry['digest'] == image['manifest']['digest'] and entry['size'] == image['manifest']['size']:
            declared_platform = entry.get('platform') or {}
            if any(k in declared_platform and declared_platform[k] != v for k, v in platform.items()):
                raise ValueError('Index platform differs from admission')
            manifest = metadata(layout, entry)
            break
        if entry.get('mediaType', '').endswith(('image.index.v1+json', 'manifest.list.v2+json')):
            entries.extend(metadata(layout, entry)['manifests'])
    else:
        raise ValueError('Pinned manifest absent from the OCI index')
    if manifest['config']['digest'] != image['config']['digest']:
        raise ValueError('Manifest config differs from pinned image')
    config = metadata(layout, manifest['config'])
    if any(config.get(k) != v for k, v in platform.items()):
        raise ValueError('Image config platform differs from admission')
    if [d['digest'] for d in manifest['layers']] != [d['digest'] for d in image['layers']]:
        raise ValueError('Manifest layer order differs from pinned image')
    for layer in reversed(manifest['layers']):
        with checked_blob(layout, layer) as stream:
            found = layer_member(stream, path[1:])
        if found:
            if found['sha256'] != expected['sha256']:
                raise ValueError('Measured executable differs from its admission digest')
            return dict(manifest_digest=entry['digest'], layer_digest=layer['digest'], member_path=path,
                        platform=platform, method='OCI top-down overlay with verified descriptors and SHA-256 of regular-file bytes', **found)
    raise ValueError('Executable absent from the effective OCI filesystem')


def enrolled(store, task, node, provenance, release_args):
    obs = store.read(task, provenance)
    if obs.get('kind') != 'operator_input' or not obs.get('host_run') or obs['values'].get('node_id') != node:
        raise ValueError('Expected this node\'s operator-admitted provenance')
    rows = store._db.execute("SELECT source_artifacts,host_run FROM observations WHERE task_id=? AND kind='operator_input'", (task,))
    if not any(json.loads(host) and release_args in json.loads(artifacts) for artifacts, host in rows):
        raise ValueError('Release arguments must be an operator-admitted artifact')
    args = json.loads(store.artifact_bytes(task, release_args))['engine']
    layout = Path(args['oci_layout'])
    root = (store.home / 'agent-workspace').resolve(strict=True)
    if not layout.is_absolute() or not layout.is_relative_to(root) or layout.resolve(strict=True) != layout:
        raise ValueError('OCI layout must be an owned workspace directory')
    image = obs['values']['provenance']['image']
    if '/'.join(image['platform'][k] for k in ('os', 'architecture')) != args['platform']:
        raise ValueError('Release and image platform pins disagree')
    return measure(layout, image, args['executable'])


def dispatch(store, task, packet):
    from jiuwenswarm.factory.final_binding import frozen_binding, require_binding_current
    from jiuwenswarm.factory.inspector import _actor_dispatch
    from jiuwenswarm.factory.parallel import bound_node
    inputs = packet['inputs']
    if packet['capability'] == 'verify_executable':
        receipt = store.read(task, inputs['measurement_id'])
        scope = receipt.get('host_run') or {}
        node = inputs['node_id']
        if bound_node() and node != bound_node():
            raise ValueError('Cross-node measurement reference')
        if receipt.get('kind') != 'inspector.measure_executable' or not node or scope.get('node_id') != node:
            raise ValueError('Expected the current node actor measurement')
        binding = frozen_binding(store, task, node)
        if not binding or scope.get('dispatch_digest') != binding['digest']:
            raise ValueError('Superseded actor measurement')
        require_binding_current(store, task, node, binding)
        values = receipt['values']
        fresh = enrolled(store, task, node, values['provenance_id'], values['release_args_id'])
        if fresh != values['measurement']:
            raise ValueError('Independent measurement disagrees with the actor')
        return dict(done=True, checks=[dict(name='executable_bytes', stage='native CC execution', status='pass',
                    detail=f"Rehashed {fresh['bytes']} bytes at {fresh['member_path']}: {fresh['sha256']}")])
    scope = _actor_dispatch(store, task, packet)
    if not scope:
        raise ValueError('Engine measurement requires the current actor dispatch')
    node = scope['node_id']
    fresh = enrolled(store, task, node, inputs['provenance_id'], inputs['release_args_id'])
    receipt = store.append_observation(task, dict(kind='inspector.measure_executable', source_artifacts=[inputs['release_args_id']],
        values=dict(node_id=node, measurement=fresh, **inputs), host_run=scope,
        limitations='Static executable identity from the admitted OCI layers.'))
    return dict(measurement=fresh, evidence=dict(observation_id=receipt['obs_id']))


if __name__ == '__main__':
    packet = json.load(sys.stdin)
    try:
        with Store(os.environ['FACTORY_HOME']) as store:
            out = dispatch(store, os.environ['FACTORY_TASK_ID'], packet)
        result = dict(outcome='ok', outputs=out)
    except (KeyError, OSError, ValueError, RuntimeError, tarfile.TarError) as exc:
        if packet['capability'] == 'verify_executable':
            result = dict(outcome='ok', outputs=dict(done=False, checks=[dict(name='executable_bytes',
                stage='native CC execution', status='fail', detail=str(exc))]))
        else:
            result = dict(outcome='error', error=dict(code='MEASUREMENT_FAILED', message=str(exc)))
    print(json.dumps(result))
