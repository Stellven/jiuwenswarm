"""Host-side evidence projection for the standard Source Workbench checker."""
from collections import defaultdict
import hashlib
import json
import math
import re
import sqlite3

from jiuwenswarm.ccv2.ccv2 import CCError
from .store import FactoryError

CC = 'factory.source_workbench'
CLAIM_LOCATION = ('Put the authenticated recheck reference in values.workbench of the linked observation. '
                  'Submit its observation ID in candidates[output].refs.evidence_ids.')
FORMAT = 'factory.source-check-evidence/1'
POLICY = 6
MAX_TRACE_BYTES = 64 * 1024
MAX_PROMPT_BYTES = 192 * 1024
READS = {'read', 'inspect'}
CHANGES = {'write', 'edit', 'localcommit', 'apply_input'}
SOURCE_TOOLS = READS | CHANGES | {'find'}
# Hashes of the numbered rule bodies in the sealed Source Workbench CHECKER.md.
# A semantic revision needs its own evidence policy.
RULE_DIGESTS = {
    '1': '885ef304d17db5b5ff88856b3fb0f761551bc469cfb1915a4f13e578b106c762',
    '2': '774708793a66b2636b8f945bd3fe8663251d4205354f533c08414f9c4962a54d',
}


class CoverageError(ValueError):
    """The checker cannot assess the candidate with complete inline evidence."""

    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


class ReviewerContractError(ValueError):
    """A deterministic defect in the source reviewer's reply."""

    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _fields(row, *keys):
    return {k: row[k] for k in keys if k in row}


def capability_name(value):
    return value.removeprefix('source_workbench.') if isinstance(value, str) else ''


def _cap(row):
    return capability_name(row.get('capability'))


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)


def _objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _refs(row):
    refs = []
    for key in ('call_id', 'receipt_id', 'bounded_read_call_ids'):
        if key in row:
            value = row[key]
            refs.extend(value if isinstance(value, list) else [value])
    return refs


def _ranges(row):
    if 'covered_lines' in row:
        value = row['covered_lines']
        if not isinstance(value, str) or not re.fullmatch(r'\s*\d+(?:[-–]\d+)?(?:\s*,\s*\d+(?:[-–]\d+)?)*\s*', value):
            raise ValueError('invalid covered_lines')
        spans = [tuple(map(int, re.split('[-–]', part.strip()))) for part in value.split(',')]
        ranges = [('lines', span[0], span[-1]) for span in spans]
    elif 'start_line' in row or 'end_line' in row:
        ranges = [('lines', row.get('start_line'), row.get('end_line', row.get('start_line')))]
    elif 'offset' in row and ('end_offset' in row or 'next_offset' in row):
        end = row.get('end_offset', row.get('next_offset'))
        ranges = [('bytes', row['offset'], row.get('bytes') if end is None else end)]
    else:
        return []
    if any(type(start) is not int or type(end) is not int or start < (unit == 'lines')
           or end < start + (unit == 'bytes')
           for unit, start, end in ranges):
        raise ValueError('invalid source extent')
    return ranges


def _claims(packet, *, linked_workbench=False):
    """Only structured claims in submitted records can require positive receipt coverage."""
    claims, problems = [], defaultdict(list)
    locked = packet.get('locked_source_profile')
    recorded = False
    for name, subject in packet['outputs'].items():
        def file(item):
            path = item.get('path')
            digest = item.get('complete_file_sha256') or item.get('sha256')
            if not isinstance(path, str) or not _sha(digest):
                problems[name].append('Supply a source path and its complete SHA256.')
                return
            groups = [item]
            for key in ('bounded_reads', 'observed_pages'):
                rows = item.get(key, [])
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    problems[name].append(f'{path}: supply explicit source extents and receipt IDs.')
                    continue
                groups.extend(rows)
            for group in groups:
                try:
                    ranges = _ranges(group)
                except ValueError:
                    problems[name].append(f'{path}: correct the claimed source extent.')
                    continue
                refs = _refs(group)
                if group is item and len(groups) > 1 and not refs and not ranges:
                    continue
                claims.append(dict(output=name, file=dict(path=path, sha256=digest), ranges=ranges, refs=refs))

        records = list(subject.get('records', []))
        explicit_values = {id(values) for record in records if record.get('obs_id')
                           and isinstance(values := record.get('values'), dict) and 'workbench' in values
                           and linked_workbench and subject['kind'] == 'evidence'}
        sources = {row['artifact_id'] for row in records if 'artifact_id' in row}
        sources.update(subject.get('refs', {}).get('artifact_ids', []))
        sources.update(aid for row in records for aid in row.get('source_artifacts', []))
        for aid in sorted(sources):
            artifact = packet['artifact_sources'].get(aid, {})
            if isinstance(artifact.get('content'), (dict, list)):
                records.append(artifact['content'])
            elif isinstance(artifact.get('content'), str):
                try:
                    records.append(json.loads(artifact['content']))
                except ValueError:
                    pass
        if locked:
            artifacts = packet['artifact_sources'] | {row['artifact_id']: row for row in records if isinstance(row, dict) and 'artifact_id' in row}
            for record in records:
                if not isinstance(record, dict):
                    continue
                value = record.get('values', {})
                if not isinstance(value, dict) or not _sha(locked.get('sha256')):
                    continue
                is_operator_input = (
                    record.get('kind') == 'operator_input' and record.get('host_run')
                    and value.get('key') == locked['id']
                    and value.get('sha256') == locked['sha256'] and value.get('bytes') == locked.get('size')
                )
                is_gui_cuda_profile = (
                    record.get('obs_id') == 'gui-cuda-op-profile' and record.get('kind') == 'cuda_op_profile'
                    and not record.get('error') and not record.get('host_run')
                    and not value.get('node_id') and not value.get('attempt_id')
                    and locked.get('id') == 'cuda-op-profile'
                    and value.get('sha256') == locked['sha256']
                    and 'wave-kernel-profile' in (record.get('source_artifacts') or ())
                )
                if not (is_operator_input or is_gui_cuda_profile):
                    continue
                aid = value.get('artifact_id') if is_operator_input else 'wave-kernel-profile'
                artifact = artifacts.get(aid, {})
                content = artifact.get('content')
                if (aid not in record.get('source_artifacts', []) or not isinstance(content, str)
                        or hashlib.sha256(content.encode('utf-8')).hexdigest() != locked['sha256']
                        or artifact.get('size') != locked['size']):
                    continue
                # Retained adoptions that record an original Intent-read receipt must
                # still carry that receipt alongside the exact document.
                if read := value.get('intent_read_artifact_id'):
                    if (read not in record['source_artifacts'] or
                            artifacts.get(read, {}).get('sha256') != value.get('intent_read_sha256')
                            or 'content' not in artifacts.get(read, {})):
                        continue
                claims.append(dict(output=name, artifact=aid))
                recorded = True
        for row in _objects(records):
            if id(row) not in explicit_values and isinstance(root := row.get('checkout') or row.get('root'), str):
                head, tree = row.get('head') or row.get('commit'), row.get('tree')
                if isinstance(head, str) or isinstance(tree, str):
                    identity = {k: v for k, v in dict(root=root, head=head, tree=tree).items() if v is not None}
                    # A scoped inspection can itself attest the submitted checkout identity.
                    claims.append(dict(output=name, checkout=identity))
            if (all(isinstance(row.get(key), str) for key in ('commit', 'parent', 'tree'))
                    and isinstance(row.get('paths'), list)):
                claims.append(dict(output=name, commit=_fields(row, 'commit', 'tree', 'parent', 'paths')))
            if 'path' in row and ('sha256' in row or 'complete_file_sha256' in row) and (
                    _refs(row) or 'next_offset' in row):
                file(row)
            for key in ('source_files', 'receipt_mapping'):
                if key in row:
                    if not isinstance(row[key], list) or not row[key] or any(not isinstance(v, dict) for v in row[key]):
                        problems[name].append(f'{key}: supply a list of source paths, hashes and receipts.')
                        continue
                    for item in row[key]:
                        file(item)
            frozen = row.get('frozen_input')
            if isinstance(frozen, dict) and _sha(frozen.get('sha256')):
                digest = frozen['sha256']
                artifacts = packet['artifact_sources'] | {r['artifact_id']: r for r in records
                    if isinstance(r, dict) and 'artifact_id' in r}
                matching = [aid for aid in sorted(sources) if (r := artifacts.get(aid, {}))
                            and r.get('sha256') == digest and 'content' in r]
                if matching:
                    claims.append(dict(output=name, artifact=matching[0]))
                else:
                    problems[name].append(f'Submit the exact frozen {frozen.get("name", "input")} artifact '
                                          f'with SHA256 {digest} in this task.')
    if locked and not recorded:
        for name, subject in packet['outputs'].items():
            if subject.get('kind') == 'diff':
                continue
            problems[name].append(f'Submit the host-recorded {locked["id"]} and exact artifact '
                                  f'for the active contract SHA256 {locked.get("sha256")}.')
    return claims, problems


def _covered_lines(evidence):
    rows = list(evidence.get('lines') or [])
    for group in (evidence, *(evidence.get('also_found') or {}).values()):
        for match in group.get('matches') or []:
            rows.extend(match.get('context') or [])
    return {row['line']: row['text'] for row in rows if type(row.get('line')) is int
            and isinstance(row.get('text'), str) and not row.get('truncated')}


def _read_lines(pages, file):
    """Recover line positions from a gapless prefix of authenticated byte pages."""
    prefix = bytearray()
    for offset, data in sorted(pages.items()):
        if offset > len(prefix):
            break
        shared = min(len(data), len(prefix) - offset)
        if prefix[offset:offset + shared] != data[:shared]:
            return {}
        prefix.extend(data[shared:])
    complete = len(prefix) == file['bytes']
    if complete and hashlib.sha256(prefix).hexdigest() != file['sha256']:
        return {}
    try:
        text = prefix.decode('utf-8')
    except UnicodeDecodeError:
        return {}
    lines = text.splitlines(keepends=True)
    if lines and not complete and (lines[-1] == lines[-1].splitlines()[0] or text.endswith('\r')):
        lines.pop()
    byte = 0
    rows = {}
    for number, line in enumerate(lines, 1):
        end = byte + len(line.encode('utf-8'))
        rows[number] = (byte, end, line.splitlines()[0])
        byte = end
    return rows


def _page_bytes(receipt, text):
    if not isinstance(text, str):
        return None
    page, file = receipt['page'], receipt['file']
    data = text.encode('utf-8')
    if len(data) != page['end_offset'] - page['offset']:
        return None
    if page['offset'] == 0 and len(data) == file['bytes']:
        return data if hashlib.sha256(data).hexdigest() == file['sha256'] else None
    # Legacy reads replace invalid or partial UTF-8. Only use such a page
    # when the complete digest can establish a lossless round trip.
    return data if '\ufffd' not in text else None


def _coverage(receipt, numbered, raw_pages, unit, start, end):
    if receipt['capability'] == 'find' and unit == 'lines':
        # Old literal lookups omitted the clipping flag. Compare their displayed
        # text to the exact archived bytes as well as respecting any flag.
        lines = {n: text for n, text in _covered_lines(receipt['evidence']).items()
                 if n in numbered and text == numbered[n][2]}
    elif receipt['capability'] == 'read':
        page = receipt['page']
        if unit == 'bytes':
            data = raw_pages.get(receipt['call'])
            offset = page['offset']
            if data is None or not offset <= start <= end <= page['end_offset']:
                return False
            receipt.setdefault('verified_bytes', {})[f'{start}:{end}'] = hashlib.sha256(
                data[start - offset:end - offset]).hexdigest()
            return True
        if end not in numbered or start not in numbered or numbered[start][0] < page['offset'] or (
                numbered[end][1] > page['end_offset']):
            return False
        lines = {n: numbered[n][2] for n in range(start, end + 1)}
    else:
        return False
    # Check length before iterating over an actor-provided range.
    if end - start >= len(lines) or any(n not in lines for n in range(start, end + 1)):
        return False
    excerpts = receipt.setdefault('verified_lines', {})
    excerpts.update((str(n), lines[n]) for n in range(start, end + 1))
    return True


def _describe(claim):
    if 'checkout' in claim:
        return f'checkout {claim["checkout"]["root"]}'
    if 'artifact' in claim:
        return f'artifact {claim["artifact"]}'
    if 'commit' in claim:
        return f'local commit {claim["commit"]["commit"]}'
    extent = ', '.join(f'{unit} {start}–{end}' for unit, start, end in claim['ranges'])
    return ' '.join(filter(None, (claim['file']['path'], extent)))


def _incident(row):
    return _fields(row, 'call_id', 'call', 'turn', 'seq', 'time', 'ts', 'capability', 'outcome', 'status',
                   'state', 'error_code', 'tool_error', 'local_patch', 'source_inputs', 'result_sha256',
                   'telemetry_sha256', 'reason')


def _negative(row):
    return (row.get('tool_error') is True or bool(row.get('error_code')) or bool(row.get('reason')) or
            any(key in row and row[key] not in allowed for key, allowed in (
                ('status', ('success', 'ok')), ('outcome', ('ok',)), ('state', ('succeeded',)))) or
            row.get('local_patch', {}).get('passed') is False)


def _source_receipt(native, receipt, pin):
    if receipt['producer'] != CC or receipt['capability'] not in READS | (CHANGES - {'apply_input'}):
        raise ValueError('receipt is for another capsule or capability')
    result = receipt['outputs']['result']
    inputs, capability = receipt['inputs'], receipt['capability']
    if native.get('capability') and _cap(native) not in (capability, 'apply_input'):
        raise ValueError('the recorded capability differs from the receipt')
    started, finished = receipt['started'], receipt['finished']
    if (not all(type(t) in (float, int) and math.isfinite(t) for t in (started, finished))
            or started > finished):
        raise ValueError('invalid archived call interval')
    out = dict(call=receipt['call_id'], capability=capability, release=receipt['release'],
               started=started, finished=finished,
               release_matches_review=receipt['release'] == pin,
               **_fields(receipt, 'request_sha256', 'receipt_sha256'))
    if capability == 'inspect':
        out['checkout'] = _fields(result, 'root', 'head', 'tree')
        if len(out['checkout']) != 3 or not all(isinstance(v, str) for v in out['checkout'].values()):
            raise ValueError('incomplete checkout identity')
        out['request'] = _fields(inputs, 'prefix', 'offset', 'limit')
    elif capability == 'localcommit':
        if (result.get('paths') != inputs.get('paths') or result.get('parent') != inputs.get('expected_head')
                or not result.get('commit') or not result.get('tree')):
            raise ValueError('commit receipt differs from expected HEAD or explicit paths')
        out['commit'] = _fields(result, 'commit', 'parent', 'tree', 'paths')
    else:
        if ((path := result.get('path')) != inputs.get('path') or not isinstance(path, str)
                or not _sha(result.get('sha256')) or type(result.get('bytes')) is not int):
            raise ValueError('incomplete file identity')
        if any(key in inputs and inputs[key] != result.get(target) for key, target in (
                ('expected_sha256', 'before_sha256'), ('result_sha256', 'sha256'))):
            raise ValueError('receipt differs from expected preimage or result digest')
        if (requested := native.get('source_inputs', {}).get('path')) is not None and requested != path:
            raise ValueError('telemetry path differs from receipt')
        out['file'] = _fields(result, 'path', 'sha256', 'bytes', 'before_sha256')
        if capability == 'read':
            offset = inputs.get('offset', 0)
            end = result['next_offset'] if result['next_offset'] is not None else result['bytes']
            limit = inputs.get('limit', 65536)
            if (type(offset) is not int or type(limit) is not int or offset < 0 or limit < 1 or
                    type(end) is not int or end != min(offset + limit, result['bytes'])):
                raise ValueError('invalid archived byte extent')
            out['page'] = dict(offset=offset, limit=limit,
                               next_offset=result['next_offset'], end_offset=end)
    return out


def _inspector_ranges(row, file_bytes):
    ranges = []
    if 'covered_lines' in row:
        ranges.extend(_ranges(_fields(row, 'covered_lines')))
    if 'start_line' in row or 'end_line' in row:
        ranges.extend(_ranges(_fields(row, 'start_line', 'end_line')))
    endpoints = [row[key] for key in ('end_offset', 'next_offset', 'returned_end_exclusive') if key in row]
    if endpoints or 'offset' in row:
        if 'offset' not in row or not endpoints:
            raise ValueError('incomplete byte extent')
        for end in endpoints:
            ranges.extend(_ranges(dict(offset=row['offset'], end_offset=end, bytes=row.get('bytes', file_bytes))))
    return ranges


def inspector_claims(subject, scope):
    """Read receipt citations from the submitted engine map's structured source fields."""
    def rows(value):
        return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []

    def in_scope(values):
        return isinstance(values, dict) and all(values.get(key, expected) == expected for key, expected in (
            ('node_id', scope['node_id']), ('dispatch', scope['dispatch']), ('final_contract', scope['final'])))

    def read_claims(row, groups):
        digest = row.get('complete_file_sha256') or row.get('sha256')
        if not isinstance(row.get('path'), str) or not _sha(digest):
            return
        identity = dict(path=row['path'], sha256=digest, **_fields(row, 'bytes'))
        for group in groups:
            try:
                ranges = _inspector_ranges(group, row.get('bytes'))
            except ValueError:
                continue
            refs = _refs(group) + [group.get('call')]
            yield from ((ref, 'read', identity, ranges) for ref in refs if isinstance(ref, str))

    records = [row for row in subject.get('records', []) if in_scope(row.get('values'))]
    maps = {row['obs_id'] for row in records if row.get('kind') == 'engine_map'}
    for record in records:
        values = record['values']
        linked_map = values.get('engine_map_observation_id')
        if (record.get('kind') == 'engine_map_receipt_addendum'
                and isinstance(linked_map, str) and linked_map in maps):
            for row in rows(values.get('receipt_mapping')):
                yield from read_claims(row, rows(row.get('pages')))
        if record.get('kind') != 'engine_map':
            continue
        parent = values.get('parent')
        for row in (values, parent):
            if not isinstance(row, dict):
                continue
            identity = dict(root=row.get('checkout') or row.get('root'),
                            head=row.get('commit') or row.get('head'), tree=row.get('tree'))
            if isinstance(identity['head'], str) and isinstance(identity['tree'], str):
                identity = {key: value for key, value in identity.items() if isinstance(value, str) and value}
                refs = row.get('inspection_call_ids', [])
                if isinstance(refs, list):
                    yield from ((ref, 'inspect', identity, []) for ref in refs if isinstance(ref, str))
                for key in ('inspection_call_id', 'inspection_receipt', 'tree_receipt'):
                    if isinstance(ref := row.get(key), str):
                        yield ref, 'inspect', identity, []
        inspect = values.get('source_workbench_inspect')
        if (isinstance(inspect, dict) and isinstance(inspect.get('call'), str)
                and isinstance(result := inspect.get('result'), dict)):
            identity = _fields(result, 'root', 'head', 'tree')
            if len(identity) == 3 and all(isinstance(v, str) and v for v in identity.values()):
                yield inspect['call'], 'inspect', identity, []
        for row in rows(values.get('source_files')) + rows(values.get('read_receipts')):
            yield from read_claims(row, [row, *rows(row.get('bounded_reads')), *rows(row.get('observed_pages'))])


def inspector_receipts(claims, traces, archived_call, pin):
    """Join scoped observations to verified native calls, then expose only the cited view."""
    from jiuwenswarm.ccv2.ccv2 import encoded, sha

    native = defaultdict(list)
    wrappers = {}
    results = {row['call_id']: row for row in traces['tool_results']}
    for row in traces['calls']:
        if 'ts' in row and row.get('outcome') == 'ok':
            native[row['call_id']].append((row, None))
        elif 'time' in row and (result := results.get(row['call_id'])) and not _negative(result):
            if result.get('state') == 'succeeded' and result.get('native_receipt_sha256'):
                wrappers[row['call_id']] = result['call']
                native[result['call']].append((row, result))
    calls, tool_results = {}, {}
    verified = {}
    for ref, capability, identity, ranges in claims:
        call_id = wrappers.get(ref, ref)
        if call_id not in native or ref in calls:
            continue
        try:
            if call_id not in verified:
                verified[call_id] = archived_call(call_id)
            archived = verified[call_id]
            if (archived['call_id'], archived['release'], archived['capability']) != (call_id, pin, capability):
                continue
            for row, wrapper in native[call_id]:
                if ref != call_id and (wrapper is None or row['call_id'] != ref):
                    continue
                if (not traces['started_turns'][row['turn']] <= archived['started'] <= row.get('ts', float('inf'))
                        or (wrapper and wrapper['native_receipt_sha256'] != archived['receipt_sha256'])):
                    continue
                if any(archived['inputs'].get(key) != value for key, value in row.get('source_inputs', {}).items()):
                    continue
                receipt = _source_receipt(row, archived, pin)
                result = archived['outputs']['result']
                actual = receipt['file' if capability == 'read' else 'checkout']
                if any(actual.get(k) != v for k, v in identity.items()):
                    continue
                if capability == 'read' and ranges:
                    data = _page_bytes(receipt, result.get('text'))
                    if data is None:
                        continue
                    numbered = _read_lines({receipt['page']['offset']: data}, receipt['file'])
                    if any(not _coverage(dict(receipt), numbered, {call_id: data}, *extent) for extent in ranges):
                        continue
                if capability == 'inspect' and 'next_offset' in result:
                    receipt['next_offset'] = result['next_offset']
                calls[ref] = dict(call_id=ref, call=call_id, cc=CC, capability=capability, release=pin,
                                  **_fields(row, 'turn', 'seq', 'ts', 'time', 'attempt_id', 'telemetry_sha256'))
                tool_results[ref] = dict(receipt, call_id=ref, result_sha256=sha(encoded(result)))
                break
        except (KeyError, OSError, sqlite3.DatabaseError, TypeError, ValueError):
            continue  # An unresolved citation supplies no authenticated evidence to the Inspector.
    return dict(calls=list(calls.values()), tool_results=list(tool_results.values()))


def project(packet, traces, archived_call, resolve_claims=None):
    """Inspect every scoped row. Resolve positive evidence from retained, host-authenticated calls."""
    calls, results = traces['calls'], traces['tool_results']
    by_alias = {row['call_id']: row for row in calls if 'time' in row}
    by_native = defaultdict(list)
    aliases = defaultdict(list)
    problems, incidents, local_patches = [], [], []
    seen_results, shared_mutations, finds = set(), set(), {}
    results_by_alias = {}
    for row in calls:
        if 'ts' in row and row.get('call_id'):
            by_native[row['call_id']].append(row)
            if row.get('shared_checkout_mutation'):
                shared_mutations.add(row['call_id'])
        if _negative(row):
            incidents.append(_incident(row))
            if 'outcome' in row and row['outcome'] not in ('ok', 'error'):
                problems.append('a scoped backend observation has an unknown outcome')
    for row in results:
        alias = row['call_id']
        seen_results.add(alias)
        results_by_alias[alias] = row
        submitted = by_alias.get(alias, {})
        if _negative(row):
            incidents.append(_incident(_fields(submitted, 'time', 'turn', 'capability', 'source_inputs') | row))
        if 'local_patch' in row:
            local_patches.append(_fields(row, 'call_id', 'call', 'result_sha256', 'state', 'local_patch'))
            continue
        cap = _cap(submitted)
        if submitted.get('cc') != CC or cap not in SOURCE_TOOLS:
            continue
        if cap == 'find' and not _negative(row) and (found := row.get('found_source')):
            if found.get('path') != submitted.get('source_inputs', {}).get('path') or not _sha(found.get('sha256')):
                incidents.append(dict(_incident(submitted | row), reason='source find identity differs from the request'))
                problems.append('a scoped source find result has an invalid file identity')
            else:
                finds[alias] = dict(call=alias, capability=cap, observed_at=submitted['time'],
                                    file=_fields(found, 'path', 'sha256'),
                                    request=submitted['source_inputs'],
                                    evidence=_fields(found, 'next_line', 'lines', 'matches', 'also_found'),
                                    **_fields(row, 'result_sha256'))
        elif row.get('state') in ('succeeded', 'failed', 'blocked', 'skipped') and row.get('call'):
            native_id = row['call']
            aliases[native_id].append(alias)
            if submitted.get('shared_checkout_mutation'):
                shared_mutations.add(native_id)
            if native_id not in by_native:
                by_native[native_id].append(dict(row, call_id=native_id, time=submitted['time'],
                                                capability=row.get('capability') or submitted['capability'],
                                                source_inputs=submitted.get('source_inputs', {})))
        elif not _negative(row) or row.get('state') == 'unknown':
            incidents.append(dict(_incident(submitted), reason='missing or unknown source tool result'))
            problems.append('a scoped source tool result is unresolved')
        elif cap in CHANGES:
            problems.append('a source mutation has no authenticated terminal result')
    for alias, row in by_alias.items():
        if _cap(row) in SOURCE_TOOLS and alias not in seen_results:
            incidents.append(dict(_incident(row), reason='no source tool result recorded'))
            problems.append('a scoped source call has no recorded result')

    claims, claim_problems = _claims(packet, linked_workbench=resolve_claims is not None)
    relevant = {claim['file']['path'] for claim in claims if 'file' in claim}
    for subject in packet['outputs'].values():
        relevant.update(subject.get('file_versions', {}))
    checkouts = any('checkout' in claim for claim in claims)
    citations = {ref for claim in claims for ref in claim.get('refs', ()) if isinstance(ref, str)}
    alias_to_native = {alias: native for native, ids in aliases.items() for alias in ids}
    selected = {alias_to_native.get(ref, ref) for ref in citations}
    authenticated, inspections, latest, mutations = {}, {}, {}, {}
    line_files = {(claim['file']['path'], claim['file']['sha256']) for claim in claims
                  if any(unit == 'lines' for unit, _, _ in claim.get('ranges', ()))}
    line_pages = defaultdict(dict)
    raw_pages = {}
    read_versions, latest_group, latest_inspection = [], {}, {}
    for call in by_native:
        rows = by_native[call]
        # A replay may carry an additional error observation. Preserve it independently above.
        good = [row for row in rows if not _negative(row)]
        if not good:
            continue
        row = good[0]
        cap, path = _cap(row), row.get('source_inputs', {}).get('path')
        if cap == 'read' and path is not None and path not in relevant and call not in selected:
            continue
        if cap == 'read' and not relevant and call not in selected:
            continue
        if cap == 'inspect' and not checkouts and call not in selected:
            continue
        if cap not in READS | CHANGES:
            continue
        try:
            archived = archived_call(call)
            receipt = _source_receipt(row, archived, packet['reviewing_release'])
            if receipt['call'] != call:
                raise ValueError('retained call ID differs from scoped call')
            if receipt['capability'] == 'read' and receipt['release_matches_review']:
                file, page = receipt['file'], receipt['page']
                file_id = (file['path'], file['sha256'])
                if call in selected or file_id in line_files:
                    data = _page_bytes(receipt, archived['outputs']['result'].get('text'))
                    if data is not None:
                        if call in selected:
                            raw_pages[call] = data
                        if file_id in line_files and data:
                            pages = line_pages[file_id]
                            offset = page['offset']
                            if len(data) > len(pages.get(offset, b'')):
                                pages[offset] = data
        except (KeyError, OSError, sqlite3.DatabaseError, TypeError, ValueError):
            incidents.append(dict(_incident(row), reason='the scoped source receipt could not be authenticated'))
            problems.append('a relevant source receipt could not be authenticated')
            continue
        authenticated[call] = receipt
        receipt['observed_at'] = row.get('ts', row.get('time'))
        if 'seq' in row:
            receipt['telemetry_seq'] = row['seq']
        if call in aliases:
            receipt['transcript_call_ids'] = sorted(set(aliases[call]))
            for alias in receipt['transcript_call_ids']:
                observed = results_by_alias[alias]
                if not _negative(observed) and (
                        observed.get('release', receipt['release']) != receipt['release']
                        or observed.get('capability', receipt['capability']) != receipt['capability']
                        or any(key in observed and any(receipt.get(key, {}).get(k) != v for k, v in observed[key].items())
                               for key in ('file', 'checkout', 'commit'))):
                    incidents.append(dict(_incident(observed), reason='transcript contradicts the archived source receipt'))
                    problems.append('a source tool result contradicts its archived file or checkout identity')
    # The retained host execution interval orders changes and observations.
    # Transcript and telemetry timestamps still identify incidents and aliases.
    ordered = sorted(authenticated, key=lambda call: (authenticated[call]['finished'], call))
    checkout_epoch = commit_epoch = float('-inf')
    latest_commit = {}
    for call in ordered:
        receipt = authenticated[call]
        cap = receipt['capability']
        if cap == 'read':
            file = receipt['file']
            if file['path'] not in relevant and call not in selected:
                continue
            group = latest_group.get(file['path'])
            if not group or group['file'] != file or group['latest']['release'] != receipt['release']:
                group = dict(file=file, first_observed_at=receipt['observed_at'], observations=0)
                read_versions.append(group)
                latest_group[file['path']] = group
            group['observations'] += 1
            group['latest'] = receipt
            latest[file['path']] = receipt
        elif cap == 'inspect':
            identity = tuple(receipt['checkout'].values()) + (receipt['release'],)
            group = inspections.setdefault(identity, dict(checkout=receipt['checkout'], observations=0))
            group['observations'] += 1
            group['latest'] = receipt
            latest_inspection[receipt['checkout']['root']] = receipt
        else:
            selected.add(call)  # Keep every genuine mutation, including superseded postimages.
            checkout_epoch = receipt['finished']
            if call in shared_mutations:
                # Another node's mutation advances the epoch without signing this node's work.
                receipt['shared_checkout_mutation'] = True
            if 'file' in receipt:
                mutations[receipt['file']['path']] = checkout_epoch
            if cap == 'localcommit':
                commit_epoch = checkout_epoch
                latest_commit = {} if call in shared_mutations else receipt

    cited_finds = {}
    for ref in sorted(citations & finds.keys()):
        receipt = finds[ref]
        current = latest.get(receipt['file']['path'], {})
        epoch = max(commit_epoch, mutations.get(receipt['file']['path'], float('-inf')))
        if (current.get('release_matches_review') and current['started'] >= epoch
                and receipt['observed_at'] >= epoch) and all(
                current['file'][k] == v for k, v in receipt['file'].items()):
            cited_finds[ref] = dict(receipt, corroborating_read=current['call'], started=receipt['observed_at'])

    required = defaultdict(set)
    commits = defaultdict(set)
    source_outputs = set()
    numbered_lines = {}
    for claim in claims:
        output = claim['output']
        bound = claim['authenticated_receipts'] = []
        if 'artifact' in claim:
            bound.append(claim['artifact'])
            required[output].add(claim['artifact'])
            continue
        if 'commit' in claim:
            identity = claim['commit']
            if (latest_commit.get('release_matches_review') and
                    all(latest_commit['commit'].get(k) == v for k, v in identity.items())):
                bound.append(latest_commit['call'])
                required[output].add(latest_commit['call'])
                commits[output].add(latest_commit['call'])
                source_outputs.add(output)
            else:
                claim_problems[output].append(f'{_describe(claim)}: cite the current commit with its explicit paths.')
            continue
        if 'checkout' in claim:
            identity = claim['checkout']
            found = latest_inspection.get(identity['root'], {})
            if (found.get('release_matches_review') and found['started'] >= checkout_epoch
                    and all(found['checkout'].get(k) == v for k, v in identity.items())):
                bound.append(found['call'])
                required[output].add(found['call'])
                source_outputs.add(output)
            else:
                claim_problems[output].append(f'{_describe(claim)}: inspect the submitted revision after the last mutation.')
            continue
        path, digest = claim['file']['path'], claim['file']['sha256']
        found = latest.get(path, {})
        epoch = max(commit_epoch, mutations.get(path, float('-inf')))
        if (not found.get('release_matches_review') or found['file']['sha256'] != digest or
                found['started'] < epoch):
            claim_problems[output].append(f'{_describe(claim)}: read the submitted SHA256 after the last source mutation.')
        refs = claim['refs']
        if not refs:
            claim_problems[output].append(f'{_describe(claim)}: cite a scoped read or source-find receipt.')
            continue
        matched = []
        for ref in refs:
            if not isinstance(ref, str):
                claim_problems[output].append(f'{_describe(claim)}: supply a valid receipt ID.')
                continue
            native = alias_to_native.get(ref, ref)
            receipt = cited_finds.get(ref) or authenticated.get(native)
            if (not receipt or receipt['capability'] not in ('read', 'find') or
                    not receipt.get('release_matches_review', ref in cited_finds) or
                    any(receipt['file'].get(k) != v for k, v in claim['file'].items()) or
                    receipt['started'] < epoch):
                claim_problems[output].append(
                    f'{_describe(claim)}: receipt {ref[:128]} does not match the current path, hash and review scope.')
                continue
            matched.append(receipt)
            if receipt['call'] not in bound:
                bound.append(receipt['call'])
            required[output].add(receipt['call'])
            source_outputs.add(output)
        for extent in claim['ranges']:
            unit, start, end = extent
            if unit == 'lines' and matched and found and (path, digest) not in numbered_lines:
                # Epoch checks apply to the cited observation. Archived pages of
                # the same complete digest can establish its exact line positions.
                numbered_lines[path, digest] = _read_lines(line_pages[path, digest], found['file'])
            numbered = numbered_lines.get((path, digest), {})
            if not any(_coverage(r, numbered, raw_pages, unit, start, end) for r in matched):
                claim_problems[output].append(f'{path}: cite a receipt that actually contains {unit} {start}–{end}.')

    rule_evidence = {'1': {}, '2': {}}
    source_claims = []
    for name, subject in packet['outputs'].items():
        claim_refs = set()
        if resolve_claims is not None and subject['kind'] == 'evidence':
            try:
                proofs = resolve_claims(name, subject)
            except (CCError, FactoryError, KeyError, OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
                claim_problems[name].append(f'The submitted Workbench source claim could not be authenticated: {exc}')
            else:
                source_claims.extend(proofs)
                claim_refs.update(proof['ref'] for proof in proofs)
                if claim_refs:
                    required[name].update(claim_refs)
                    source_outputs.add(name)
        verified = set()
        if subject['kind'] == 'diff':
            verified = {row['verified_diff']['observation'] for row in packet.get('tool_rows', ())
                        if row.get('tool') == f'{CC}.verify_change' and row.get('output') == name
                        and row.get('status') == 'pass' and 'verified_diff' in row
                        and row['verified_diff'].get('sha256') == subject.get('diff_sha256')
                        and row['verified_diff'].get('head') == subject.get('head')
                        and row['verified_diff'].get('observation')}
            if verified:
                required[name].update(verified)
            else:
                claim_problems[name].append('Run verify_change against the exact reserved patch and base.')
        elif name not in source_outputs:
            claim_problems[name].append('Submit an authenticated source or checkout claim for this output. ' + CLAIM_LOCATION)
        # Match source identity to read/inspection evidence, and include authenticated
        # preimage and postimage facts for mutations of the submitted paths.
        paths = {claim['file']['path'] for claim in claims if claim['output'] == name and 'file' in claim}
        paths.update(subject.get('file_versions', {}))
        writes = {call for call, receipt in authenticated.items()
                  if call not in shared_mutations and receipt['capability'] in {'write', 'edit'}
                  and receipt['file']['path'] in paths}
        required[name].update(writes)
        rule_evidence['1'][name] = dict(scope='source_identity', citations=sorted(required[name]))
        if verified or commits[name]:
            rule_evidence['2'][name] = dict(scope='verified_change' if verified else 'local_commit',
                                            citations=sorted(verified | commits[name]))
        else:
            # A source receipt establishes the scope of a read-only submission.
            # An unrelated tool call or profile alone cannot do so.
            candidates = [ref for ref in sorted(required[name])
                          if ref in cited_finds or authenticated.get(ref, {}).get('capability') in READS]
            rule_evidence['2'][name] = dict(scope='read_only', citations=sorted(claim_refs) or candidates[:1])

    claim_problems = {name: list(dict.fromkeys(rows)) for name, rows in claim_problems.items() if rows}
    problems.extend(f'{name}: {row}' for name, rows in claim_problems.items() for row in rows)
    represented = {group['latest']['call'] for group in [*read_versions, *inspections.values()]}
    return dict(format=FORMAT, scope=_fields(traces, 'node_id', 'since'),
                history_counts=dict(calls=len(calls), tool_results=len(results),
                                    backend_calls=sum('ts' in row for row in calls),
                                    successful_reads=sum(1 for row in calls if _cap(row) == 'read'
                                                         and row.get('outcome') == 'ok'),
                                    source_find_calls=sum(_cap(row) == 'find' for row in calls),
                                    incidents=len(incidents)),
                read_versions=read_versions, inspections=list(inspections.values()),
                receipts=[authenticated[call] for call in ordered
                          if call in selected and call in authenticated and call not in represented],
                source_finds=list(cited_finds.values()), required_citations={name: sorted(ids) for name, ids in required.items()},
                rule_evidence=rule_evidence,
                claim_problems=claim_problems, claims=claims, source_claims=source_claims,
                local_patches=local_patches, incidents=incidents), list(dict.fromkeys(problems))


def sealed_rules(text):
    section = text.partition('**Rules:**')[2].split('\n**', 1)[0]
    intro, *parts = re.split(r'^(\d+)\.[ \t]+', section, flags=re.MULTILINE)
    return not intro.strip() and len(parts) == 2 * len(RULE_DIGESTS) and {
        number: hashlib.sha256(body.strip().encode()).hexdigest() for number, body in zip(parts[::2], parts[1::2])
    } == RULE_DIGESTS


def review_facts(packet):
    """Project checkable facts from the authenticated inline evidence, keyed by citation."""
    trace = packet['traces']
    facts = {}
    receipts = trace['receipts'] + trace['source_finds'] + [
        group['latest'] for group in trace['read_versions'] + trace['inspections']]
    for receipt in receipts:
        if 'checkout' in receipt:
            fact = dict(kind='checkout', **receipt['checkout'])
        elif 'commit' in receipt:
            fact = dict(kind='local_commit', **receipt['commit'])
        else:
            file = receipt['file']
            fact = dict(kind='file', **_fields(file, 'path', 'sha256', 'before_sha256'))
            if lines := receipt.get('verified_lines'):
                line = min(lines, key=int)
                fact['excerpt'] = dict(line=int(line), text=lines[line])
            elif spans := receipt.get('verified_bytes'):
                span = min(spans, key=lambda item: tuple(map(int, item.split(':'))))
                start, end = map(int, span.split(':'))
                fact['span'] = dict(start=start, end=end, sha256=spans[span])
            elif page := receipt.get('page'):
                fact.update(_fields(page, 'offset', 'end_offset'))
        facts[receipt['call']] = fact
    for proof in trace.get('source_claims', ()):
        facts[proof['ref']] = dict(kind='source_claim', **proof['checkout'], ranges=[
            _fields(row, 'path', 'sha256', 'offset', 'end_offset', 'span_sha256') for row in proof['ranges']])
    for row in packet['tool_rows']:
        if (row.get('tool') == f'{CC}.verify_change' and row.get('status') == 'pass'
                and (diff := row.get('verified_diff'))):
            facts[diff['observation']] = dict(kind='patch', output=row['output'], **_fields(diff, 'head', 'sha256'))
    for record in [*packet['artifact_sources'].values(), *(row for output in packet['outputs'].values()
                   for row in output.get('records', []) if 'artifact_id' in row)]:
        facts[record['artifact_id']] = dict(kind='artifact', sha256=record['sha256'])
    return facts


def check_pass_rules(rows, packet):
    facts = review_facts(packet)
    for row in rows:
        scopes = packet['traces']['rule_evidence'][row['rule']]
        citations = {ref for scope in scopes.values() for ref in scope['citations']}
        if not citations or set(row['citations']) != citations:
            raise ReviewerContractError('source_verdict_unbound',
                f'Rule {row["rule"]} must cite the authenticated IDs assigned to that rule.')
        judgment = dict(scope={name: scope['scope'] for name, scope in scopes.items()},
                        facts={ref: facts[ref] for ref in citations})
        if row.get('judgment') != judgment:
            raise ReviewerContractError('source_rule_judgment',
                f'Rule {row["rule"]} must report the scope and exact facts supported by its own citations.')
