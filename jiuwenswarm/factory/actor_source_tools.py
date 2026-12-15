"""Use a bound Source Workbench to find edit anchors and compute exact patch digests."""
import hashlib
import json
import re
from functools import lru_cache, partial

from jiuwenswarm.ccv2.ccv2 import CCError
from . import source_claim
from .source_workbench import MAX_FILE_BYTES, Workbench, replacement_text
from .store import Store


def _native_result(host, release, capability, inputs):
    call = host.call(release, capability, inputs)
    if call['state'] != 'succeeded' or call['completeness'] != 'complete':
        raise ValueError(f"Bound source {capability} failed: {call['reason']} {call.get('diagnostics', [])}")
    return call['call'], call['outputs']['result']


def _recheck_ranges(host, release, dispatch, expected_head, ranges, *, workbench=None):
    if not isinstance(expected_head, str) or not re.fullmatch(r'[a-f0-9]{40}', expected_head):
        raise ValueError('Use the full expected source commit')
    source_claim.range_inputs(ranges)
    if workbench is not None:
        consumer = host.consumer_scope(release)
        if not consumer or consumer['binding'] != dispatch:
            raise ValueError('Source claim requires the current bound consumer')
        if host.resources.get('workspace') != source_claim.workspace_resource(workbench):
            raise ValueError('Source claim requires the assigned Workbench workspace resource')
        identity, stamps = source_claim.snapshot(workbench, (row['path'] for row in ranges))

    def checkout():
        receipt, result = _native_result(host, release, 'inspect', {'limit': 1})
        if result['head'] != expected_head or result['status']:
            raise ValueError('The current binding does not identify the expected clean checkout')
        return receipt, {key: result[key] for key in ('root', 'head', 'tree')}

    prior, native_checkout = checkout()
    verified = []
    for row in ranges:
        limit = row['end_offset'] - row['offset']
        receipt, result = _native_result(host, release, 'read',
                                         dict(path=row['path'], offset=row['offset'], limit=limit))
        endpoint = result['bytes'] if result['next_offset'] is None else result['next_offset']
        text = result['text'].encode('utf-8')
        if (result['path'] != row['path'] or result['sha256'] != row['sha256']
                or result['bytes'] < row['end_offset'] or endpoint != row['end_offset']
                or len(text) != limit):
            raise ValueError(f"Bound source bytes differ for {row['path']}")
        if workbench is not None:
            data, _ = workbench.bytes(row['path'])
            if text != data[row['offset']:row['end_offset']]:
                raise ValueError(f"Bound source bytes differ for {row['path']}")
        verified.append(dict(row, bounded_read_call_ids=[receipt]))
    final, final_identity = checkout()
    if final_identity != native_checkout:
        raise ValueError('The source checkout changed during bounded reads')
    result = dict(dispatch=dispatch, checkout=native_checkout, inspection_call_ids=[prior, final], ranges=verified)
    if workbench is not None:
        if (source_claim.snapshot(workbench, stamps) != (identity, stamps)
                or any(identity[key] != value for key, value in native_checkout.items())):
            raise ValueError('The worktree or certified files changed during bounded reads')
        result['workbench'] = source_claim.seal(workbench.store.home, consumer, release, identity, stamps, result)
    return result


def _page(host, release, path, offset, limit):
    call = host.call(release, 'read', dict(path=path, offset=offset, limit=limit))
    if call['state'] != 'succeeded' or call['completeness'] != 'complete':
        raise ValueError(f"Bound source read failed: {call['reason']} {call.get('diagnostics', [])}")
    return call['outputs']['result']


def _text(host, release, path, digest):
    parts = []
    offset = 0
    while True:
        page = _page(host, release, path, offset, 65536)
        if page['bytes'] > MAX_FILE_BYTES or digest != page['sha256']:
            raise ValueError('Source changed or exceeds the file budget. Read it again.')
        text = page['text']
        if page['next_offset'] is not None:
            # read() uses byte offsets. Repeat a partial UTF-8 character in the next page.
            text = text.rstrip('\ufffd')
        parts.append(text)
        if page['next_offset'] is None:
            break
        step = len(text.encode('utf8'))
        if not step or offset + step > MAX_FILE_BYTES:
            raise ValueError('Cannot decode this source file consistently as UTF-8')
        offset += step
    text = ''.join(parts)
    if hashlib.sha256(text.encode('utf8')).hexdigest() != digest:
        raise ValueError('The assembled UTF-8 text differs from the source digest')
    return text, digest


def _matches(lines, literal, start_line, limit):
    hits = []
    for i in range(start_line - 1, len(lines)):
        pos = lines[i].find(literal)
        if pos < 0:
            continue
        if len(hits) == limit:
            return dict(matches=hits, next_line=i + 1)
        context = [dict(line=j + 1, text=lines[j][:350], truncated=len(lines[j]) > 350)
                   for j in range(max(0, i - 2), min(len(lines), i + 3))]
        hits.append(dict(line=i + 1, column=pos + 1, context=context))
    return dict(matches=hits, next_line=None)


def register(server, catalog):
    if not catalog.dispatch_digest:
        return
    try:
        release = catalog.release_for('factory.source_workbench')
    except CCError:
        return
    caps = catalog.host.describe(release)['capabilities']
    if 'read' not in caps:
        return
    load = lru_cache(maxsize=4)(partial(_text, catalog.host, release))
    if 'inspect' in caps:
        @server.tool()
        def cc_source_recheck_ranges(expected_head: str, ranges: list[dict]) -> dict:
            """Register fresh native reads under this dispatch for exact already-identified file ranges.
            Supply path, offset, end_offset and full-file sha256 for up to 32 ranges under a clean HEAD.
            Publish the returned workbench object verbatim in the observation's values.workbench, with
            values.node_id set to this node. Submit its observation ID in candidates[output].refs.evidence_ids."""
            if context := getattr(catalog, 'source_claim_context', None):
                home, task_id, node_id, workspace = context
                with Store(home) as store:
                    workbench = Workbench(store, task_id, bound_node=node_id, actor_workspace=workspace)
                    return _recheck_ranges(catalog.host, release, catalog.dispatch_digest, expected_head, ranges,
                                           workbench=workbench)
            return _recheck_ranges(catalog.host, release, catalog.dispatch_digest, expected_head, ranges)

    def current(path):
        # The bound reader hashes the whole file even for a one-byte read. Keep
        # cached content private to this dispatch and always recheck current identity.
        page = _page(catalog.host, release, path, 0, 1)
        return load(path, page['sha256'])

    @server.tool()
    def cc_source_find(path: str, literal: str = '', start_line: int = 1, also_find: list[str] | None = None) -> dict:
        """Read 40 lines at a source-map line number by passing path and start_line. To search, supply literal and optional also_find (up to five more symbols). Returns the file SHA256 and next_line."""
        patterns = [literal, *(also_find or [])] if literal or also_find else []
        if (start_line < 1 or len(patterns) > 6
                or any(not isinstance(item, str) or not 0 < len(item) <= 512 for item in patterns)):
            raise ValueError('Supply up to six nonempty literals of at most 512 characters and a positive start line')
        text, digest = current(path)
        lines = text.splitlines()
        if not patterns:
            end = min(start_line + 39, len(lines))
            window = [dict(line=i + 1, text=lines[i][:1000], truncated=len(lines[i]) > 1000)
                      for i in range(start_line - 1, end)]
            return dict(path=path, sha256=digest, lines=window, next_line=end + 1 if end < len(lines) else None)
        limit = 2 if also_find else 6
        result = dict(path=path, sha256=digest, **_matches(lines, literal, start_line, limit))
        if also_find:
            result['also_found'] = {term: _matches(lines, term, start_line, limit) for term in dict.fromkeys(also_find)}
        return result

    if 'edit' in caps:
        @server.tool()
        def cc_source_edit(path: str, expected_sha256: str, replacements: list[dict]) -> dict:
            """Apply unique literal replacements using the bound edit operation. Use the file digest from read/find. The host computes the result digest. Each replacement has old and new strings."""
            text, digest = current(path)
            if digest != expected_sha256:
                raise ValueError('Source changed. Re-read the current file before editing.')
            changed = replacement_text(text, replacements)
            return catalog.host.call(release, 'edit', dict(path=path, expected_sha256=digest,
                result_sha256=hashlib.sha256(changed.encode('utf8')).hexdigest(), replacements=replacements))

    try:
        evidence = catalog.release_for('factory.evidence')
    except CCError:
        return
    if 'read' not in catalog.host.describe(evidence)['capabilities'] or not {'write', 'edit'} & set(caps):
        return

    @server.tool()
    def cc_source_apply_input(artifact_id: str, sha256: str, path: str) -> dict:
        """Apply one retained Source Workbench write or edit input. Confirm its artifact digest and destination.
        The bound workbench checks the preimage; inspect divergent files and reconcile them separately."""
        result = catalog.host.call(evidence, 'read', {'id': artifact_id})
        if result['state'] != 'succeeded' or result['completeness'] != 'complete':
            raise ValueError('Could not read this source input through the bound evidence capsule')
        record = result['outputs']['record']
        text = record.get('text_preview')
        if (not isinstance(text, str) or record.get('preview_truncated') or record.get('sha256') != sha256 or
                hashlib.sha256(text.encode('utf8')).hexdigest() != sha256):
            raise ValueError('A complete, digest-matched UTF-8 evidence artifact is required')
        inputs = json.loads(text)
        if not isinstance(inputs, dict) or inputs.get('path') != path or 'expected_sha256' not in inputs:
            raise ValueError('Retained source input must match the requested path and specify its preimage')
        operation = 'edit' if 'replacements' in inputs else 'write'
        if operation not in caps:
            raise ValueError(f'This dispatch does not grant the source {operation} capability')
        return catalog.host.call(release, operation, inputs)
