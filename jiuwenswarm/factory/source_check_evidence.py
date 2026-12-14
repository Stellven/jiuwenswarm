"""Host-side evidence projection for the standard Source Workbench checker."""
from collections import defaultdict
import hashlib
import json
import re
import sqlite3

CC = 'factory.source_workbench'
FORMAT = 'factory.source-check-evidence/1'
POLICY = 3
MAX_TRACE_BYTES = 64 * 1024
MAX_PROMPT_BYTES = 192 * 1024
READS = {'read', 'inspect'}
CHANGES = {'write', 'edit', 'localcommit', 'apply_input'}
SOURCE_TOOLS = READS | CHANGES | {'find'}


class CoverageError(ValueError):
    """The checker cannot assess the candidate with complete inline evidence."""

    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _fields(row, *keys):
    return {k: row[k] for k in keys if k in row}


def _cap(row):
    value = row.get('capability')
    return value.removeprefix('source_workbench.') if isinstance(value, str) else ''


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


def _claims(packet):
    """Only structured claims in submitted records can require positive receipt coverage."""
    claims, problems = [], defaultdict(list)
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
        for row in _objects(records):
            if isinstance(root := row.get('checkout') or row.get('root'), str):
                head, tree = row.get('head') or row.get('commit'), row.get('tree')
                if isinstance(head, str) or isinstance(tree, str):
                    identity = {k: v for k, v in dict(root=root, head=head, tree=tree).items() if v is not None}
                    # A scoped inspection can itself attest the submitted checkout identity.
                    claims.append(dict(output=name, checkout=identity))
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
    if len(prefix) == file['bytes'] and hashlib.sha256(prefix).hexdigest() != file['sha256']:
        return {}
    complete = len(prefix) == file['bytes']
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


def _coverage(receipt, raw, numbered, unit, start, end):
    if receipt['capability'] == 'find' and unit == 'lines':
        lines = _covered_lines(receipt['evidence'])
    elif receipt['capability'] == 'read':
        page = receipt['page']
        if unit == 'bytes':
            return page['offset'] <= start <= end <= page['end_offset']
        if page['offset']:
            if end > len(numbered) or numbered[start][0] < page['offset'] or numbered[end][1] > page['end_offset']:
                return False
            lines = {n: numbered[n][2] for n in range(start, end + 1)}
        elif isinstance(raw, str):
            rows = raw.splitlines()
            if page['next_offset'] is not None and rows and not raw.endswith(('\n', '\r')):
                rows.pop()
            lines = dict(enumerate(rows, 1))
        else:
            return False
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
    out = dict(call=receipt['call_id'], capability=capability, release=receipt['release'],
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
            out['page'] = dict(offset=offset, limit=inputs.get('limit', 65536),
                               next_offset=result['next_offset'], end_offset=end)
    return out


def project(packet, traces, archived_call):
    """Inspect every scoped row. Resolve positive evidence from retained, host-authenticated calls."""
    calls, results = traces['calls'], traces['tool_results']
    by_alias = {row['call_id']: row for row in calls if 'time' in row}
    by_native = defaultdict(list)
    aliases = defaultdict(list)
    problems, incidents, local_patches = [], [], []
    seen_results, finds = set(), {}
    results_by_alias = {}
    for row in calls:
        if 'ts' in row and row.get('call_id'):
            by_native[row['call_id']].append(row)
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

    claims, claim_problems = _claims(packet)
    relevant = {claim['file']['path'] for claim in claims if 'file' in claim}
    for subject in packet['outputs'].values():
        relevant.update(subject.get('file_versions', {}))
    checkouts = any('checkout' in claim for claim in claims)
    citations = {ref for claim in claims for ref in claim.get('refs', ()) if isinstance(ref, str)}
    alias_to_native = {alias: native for native, ids in aliases.items() for alias in ids}
    selected = {alias_to_native.get(ref, ref) for ref in citations}
    authenticated, raw_reads, inspections, latest, mutations = {}, {}, {}, {}, {}
    line_files = {(claim['file']['path'], claim['file']['sha256']) for claim in claims
                  if any(unit == 'lines' for unit, _, _ in claim.get('ranges', ()))}
    line_pages = defaultdict(dict)
    read_versions, latest_group, latest_inspection = [], {}, {}
    ordered = sorted(by_native, key=lambda call: (
        min(row.get('ts', row.get('time', 0)) for row in by_native[call]), call))
    for call in ordered:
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
            if call in selected and cap == 'read':
                raw_reads[call] = archived['outputs']['result'].get('text')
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
                if not _negative(observed) and any(
                        key in observed and any(receipt.get(key, {}).get(k) != v for k, v in observed[key].items())
                        for key in ('file', 'checkout', 'commit')):
                    incidents.append(dict(_incident(observed), reason='transcript contradicts the archived source receipt'))
                    problems.append('a source tool result contradicts its archived file or checkout identity')
        if cap == 'read':
            file = receipt['file']
            if file['path'] not in relevant and call not in selected:
                continue
            file_id = (file['path'], file['sha256'])
            if receipt['release_matches_review'] and file_id in line_files:
                page = receipt['page']
                text = archived['outputs']['result'].get('text')
                if isinstance(text, str) and '\ufffd' not in text:
                    data = text.encode('utf-8')
                    if len(data) == page['end_offset'] - page['offset']:
                        pages = line_pages[file_id]
                        prior = pages.get(page['offset'], b'')
                        if len(data) > len(prior):
                            pages[page['offset']] = data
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
            if 'file' in receipt:
                mutations[receipt['file']['path']] = receipt

    cited_finds = {}
    for ref in sorted(citations & finds.keys()):
        receipt = finds[ref]
        current = latest.get(receipt['file']['path'], {})
        if current.get('release_matches_review') and all(
                current['file'][k] == v for k, v in receipt['file'].items()):
            cited_finds[ref] = dict(receipt, corroborating_read=current['call'])

    required = defaultdict(set)
    source_outputs = set()
    numbered_lines = {}
    for claim in claims:
        output = claim['output']
        bound = claim['authenticated_receipts'] = []
        if 'artifact' in claim:
            bound.append(claim['artifact'])
            required[output].add(claim['artifact'])
            continue
        if 'checkout' in claim:
            identity = claim['checkout']
            found = latest_inspection.get(identity['root'], {})
            if found.get('release_matches_review') and all(found['checkout'].get(k) == v for k, v in identity.items()):
                bound.append(found['call'])
                required[output].add(found['call'])
                source_outputs.add(output)
            else:
                claim_problems[output].append(f'{_describe(claim)}: supply an inspection matching the submitted revision.')
            continue
        path, digest = claim['file']['path'], claim['file']['sha256']
        found = latest.get(path, {})
        changed = mutations.get(path)
        if (not found.get('release_matches_review') or found['file']['sha256'] != digest or
                (changed and changed['observed_at'] >= found['observed_at'])):
            claim_problems[output].append(f'{_describe(claim)}: read the submitted SHA256 after the last source write.')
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
                    (changed and receipt['observed_at'] <= changed['observed_at'])):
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
            if unit == 'lines' and any(r.get('page', {}).get('offset') for r in matched):
                if (path, digest) not in numbered_lines:
                    numbered_lines[path, digest] = _read_lines(line_pages[path, digest], matched[0]['file'])
            numbered = numbered_lines.get((path, digest), {})
            if not any(_coverage(r, raw_reads.get(r['call']), numbered, unit, start, end) for r in matched):
                claim_problems[output].append(f'{path}: cite a receipt that actually contains {unit} {start}–{end}.')

    for name, subject in packet['outputs'].items():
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
            claim_problems[name].append('Submit an authenticated source or checkout claim for this output.')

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
                claim_problems=claim_problems, claims=claims,
                local_patches=local_patches, incidents=incidents), list(dict.fromkeys(problems))
