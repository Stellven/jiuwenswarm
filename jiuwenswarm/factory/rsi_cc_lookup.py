"""Read the capsule IDs and operations visible to Scheduler for one enrolled node."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from jiuwenswarm.ccv2.ccv2 import ID, load

from . import cc_selection, final_binding, rsi_cc_requests, scheduler, scheduler_actions, scheduler_brief
from .store import Store, encoded

PAGE_SIZE = 12
OPERATIONS_PER_ROW = 8
SHA = re.compile(r'[0-9a-f]{64}')
ABSOLUTE_PATH = re.compile(r'(?<![\w/])(?:[a-zA-Z]:[\\/]|\\\\|/)[^\s,;]*')


def _valid_id(value):
    return isinstance(value, str) and len(value) <= 160 and ID.fullmatch(value)


def _matches(cc, operation, names):
    return sorted(name for name in names if operation is None or operation in (name, f'{cc}.{name}'))


def _selection(store, task_id, node_id, cc, pin):
    """The resolved row identifies a release; its immutable registration supplies the verified scope."""
    if pin.get('origin_task'):
        # Campaign offers were already re-verified through the exact originating registration.
        return pin['capabilities']
    registration = pin['registration']
    ref = registration.removeprefix('cc-registration:')
    request = cc_selection._request(store, task_id, ref)
    record = cc_selection._registration(store, task_id, ref)
    if (registration == ref or not record or record['obs_id'] != registration or request.get('node_id') != node_id
            or request['target']['cc'] != cc or any(pin[k] != record['values'][k]
                for k in ('cc', 'version', 'release', 'capabilities'))):
        raise ValueError('Capsule selection differs from its request registration')
    cc_selection.require_selected_runner(store.home / 'ccstore', pin, record['values'])
    return pin['capabilities']


def _folder(store, cc, entry, release):
    if release is not None:
        if not isinstance(release, str) or not SHA.fullmatch(release):
            raise ValueError('Invalid pinned capsule digest')
        sealed = store.home / 'ccstore' / 'releases' / release / 'bundle'
        if sealed.is_dir():
            return sealed
    if entry is None:
        raise ValueError('Missing pinned capsule bundle')
    root = scheduler_brief.ccs_root().resolve()
    path = (root / entry['folder']).resolve()
    if not path.is_relative_to(root):
        raise ValueError('Capsule declaration lies outside the deployed catalog')
    return path


def _row(store, cc, source, evidence_id, release, entry, names, operation, version):
    folder = _folder(store, cc, entry, release)
    declaration = load(folder / 'cc.yaml')
    actual = final_binding.release_digest(folder, ccstore=store.home / 'ccstore')
    if (release is not None and actual != release) or declaration['id'] != cc or declaration['version'] != version:
        raise ValueError('Capsule content differs from its pinned identity')
    if set(names) - declaration['capabilities'].keys():
        raise ValueError('A capsule operation differs from its live declaration')
    names = _matches(cc, operation, names)
    operations = []
    for name in names[:OPERATIONS_PER_ROW]:
        description = ' '.join(str(declaration['capabilities'][name].get('does', '')).split())
        description = ABSOLUTE_PATH.sub('[path]', description).encode()[:192].decode(errors='ignore')
        operations.append(dict(name=name, description=description))
    return dict(cc=cc, version=version, release=actual, source=source,
                evidence_id=evidence_id or ('sha256:' + actual), operations=operations,
                operations_truncated=len(names) > len(operations))


def lookup(store, task_id, node_id, finding_id, query):
    if not isinstance(query, dict) or set(query) - {'cc', 'operation', 'offset'}:
        raise ValueError('Unsupported capsule lookup fields')
    if any(not _valid_id(query[k]) for k in ('cc', 'operation') if k in query):
        raise ValueError('Lookup requires exact capsule or operation identifiers')
    offset = query.get('offset', 0)
    if type(offset) is not int or not 0 <= offset <= 100000:
        raise ValueError('Invalid capsule lookup offset')
    finding = store.read(task_id, finding_id)
    graph = scheduler._graph(store, task_id)
    node = next((item for item in graph['nodes'] if item['node_id'] == node_id), None)
    if node is None:
        raise ValueError('Unknown enrolled capsule lookup node')
    final = {}
    if node.get('final_contract'):
        resolved = final_binding.require_for_node(store, store.get_task(task_id), node, purpose='RSI capsule lookup', graph=graph)
        final = store.read(task_id, resolved['record_id'])
    pins = final.get('values', {}).get('cc_releases', {})
    versions = final.get('values', {}).get('cc_versions', {})
    selected = scheduler.selected_catalog(store, task_id, node_id)
    bound = scheduler_actions.selected_capsules(store, task_id, node_id, bound_releases=pins) if pins else {}
    catalog = scheduler.catalog(store=store, task_id=task_id)
    route = None
    if finding['kind'] == rsi_cc_requests.ROI_ROUTE:
        route = finding['values']
        if (finding['host_run'] != rsi_cc_requests.ORIGIN or route['node_id'] != node_id
                or node['state'] in {'done', 'cancelled', 'superseded'}):
            raise ValueError('Lookup must match the active ROI repair route')
        parent = route['parent_release']
        if pins.get(route['cc'], parent) != parent:
            raise ValueError('The active repair binding differs from its enrolled parent')
        from jiuwenswarm.ccv2.ccv2 import Host

        declaration, _ = Host(store.home / 'ccstore').release(parent)
        if declaration['id'] != route['cc']:
            raise ValueError('The repair parent belongs to another capsule')
        route = dict(route, version=declaration['version'], capabilities=declaration['capabilities'])
    operation = query.get('operation')
    candidates = []
    metadata = hashlib.sha256()
    # Keep node bindings first. A final's parent is the same one Scheduler will check on a repair.
    known = [route['cc']] if route else sorted(catalog.keys() | selected.keys() | pins.keys(),
                                               key=lambda cc: (cc not in pins, cc not in selected, cc))
    for cc in known:
        if 'cc' in query and cc != query['cc']:
            continue
        entry, pin = catalog.get(cc), selected.get(cc)
        if route:
            source, evidence, release, version = 'node_selection', finding_id, route['parent_release'], route['version']
            names = route['capabilities']
        elif cc in pins:
            source, evidence, release, version = 'node_final', final['obs_id'], pins[cc], versions[cc]
            if cc in bound:
                names = _selection(store, task_id, node_id, cc, bound[cc])
            else:
                names = load(_folder(store, cc, entry, release) / 'cc.yaml')['capabilities']
        elif pin:
            source, evidence, release, version = 'node_selection', pin['registration'], pin['release'], pin['version']
            names = _selection(store, task_id, node_id, cc, pin)
        else:
            source, evidence, release, version = 'catalog', None, None, entry['version']
            names = entry['capabilities']
        if operation is None or _matches(cc, operation, names):
            candidates.append((cc, source, evidence, release, entry, names, operation, version))
            # Pages show a bounded number of full releases. One compact fingerprint also covers
            # changes to off-page declarations and node-scoped qualification, so cached no-match
            # decisions are reconsidered when an existing capsule gains the requested operation.
            declaration_id = release or hashlib.sha256(
                (_folder(store, cc, entry, None) / 'cc.yaml').read_bytes()).hexdigest()
            metadata.update(encoded([cc, version, source, evidence, declaration_id, sorted(names)]).encode())
            metadata.update(b'\n')
    rows = [_row(store, *candidate) for candidate in candidates[offset:offset + PAGE_SIZE]]
    ids = []
    size = 0
    for cc, *_ in candidates:
        size += len(cc.encode()) + 4
        if size > 8192:
            break
        ids.append(cc)
    end = offset + len(rows)
    return dict(task_id=task_id, node_id=node_id, finding_id=finding_id, query=query,
                candidates=rows, total=len(candidates), truncated=offset > 0 or end < len(candidates),
                catalog_metadata_sha256=metadata.hexdigest(),
                next_offset=end if end < len(candidates) else None, cc_ids=ids,
                cc_ids_truncated=len(ids) < len(candidates))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('home', type=Path)
    parser.add_argument('task_id')
    parser.add_argument('node_id')
    parser.add_argument('finding_id')
    args = parser.parse_args()
    data = sys.stdin.buffer.read(2049)
    if len(data) > 2048:
        parser.error('Capsule lookup exceeds input limit')
    try:
        with Store.open_readonly(args.home) as store:
            result = lookup(store, args.task_id, args.node_id, args.finding_id, json.loads(data))
        print(json.dumps(result, ensure_ascii=False))
    except Exception:
        # The model gets a failure, never a host path or partially verified inventory.
        parser.exit(2, 'Factory capsule lookup unavailable for this route or query\n')


if __name__ == '__main__':
    main()
