"""Host-side evidence projection for the standard Source Workbench checker."""
from collections import Counter, defaultdict
import json
import re

CC = 'factory.source_workbench'
FORMAT = 'factory.source-check-evidence/1'
MAX_TRACE_BYTES = 32 * 1024
MAX_PROMPT_BYTES = 128 * 1024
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
    return (row.get('capability') or '').removeprefix('source_workbench.')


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


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for child in value.values() if isinstance(value, dict) else value:
            yield from _strings(child)


def _claims(packet, known_ids):
    """Actor claims identify evidence to verify. They never supply receipt facts."""
    files, checkouts, citations = {}, [], defaultdict(list)
    submitted = [packet['outputs'], packet['artifact_sources'], packet['step_claim']]
    for value in _strings(submitted):
        if value in known_ids:
            citations[value]  # A citation can also be a bare receipt ID.
    for value in re.findall(r'[A-Za-z0-9_.:-]+', packet['step_claim']):
        if value in known_ids:
            citations[value]
    for row in _objects(packet['outputs']):
        if isinstance(root := row.get('checkout') or row.get('root'), str):
            head = row.get('head') or row.get('commit')
            if isinstance(head, str) or isinstance(row.get('tree'), str):
                checkouts.append(dict(root=root, **({'head': head} if isinstance(head, str) else {}),
                                      **_fields(row, 'tree')))
        # Source maps can cite exact calls, observed pages, or the complete file digest.
        for key in ('source_files', 'receipt_mapping'):
            if not isinstance(row.get(key), list):
                continue
            for item in row[key]:
                if not isinstance(item, dict) or not isinstance(path := item.get('path'), str):
                    continue
                digest = item.get('complete_file_sha256') or item.get('sha256')
                if not _sha(digest):
                    continue
                files.setdefault(path, set()).add(digest)
                for ids in _objects(item):
                    refs = ids.get('bounded_read_call_ids') or []
                    if not isinstance(refs, list):
                        refs = [refs]
                    refs = [*refs, ids.get('receipt_id'), ids.get('call_id')]
                    for ref in refs:
                        if isinstance(ref, str):
                            citations[ref].append((path, digest))
    return files, checkouts, citations


def _incident(row):
    return _fields(row, 'call_id', 'call', 'turn', 'seq', 'time', 'ts', 'capability', 'outcome', 'status',
                   'state', 'error_code', 'tool_error', 'local_patch', 'source_inputs', 'result_sha256',
                   'telemetry_sha256', 'reason')


def _negative(row):
    return (row.get('tool_error') is True or bool(row.get('error_code')) or bool(row.get('reason')) or
            any(key in row and row[key] not in allowed for key, allowed in (
                ('status', {'success', 'ok'}), ('outcome', {'ok'}), ('state', {'succeeded'}))) or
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
            out['page'] = dict(offset=inputs.get('offset', 0), limit=inputs.get('limit', 65536),
                               next_offset=result['next_offset'])
    return out


def project(packet, traces, archived_call):
    """Inspect every scoped row. Resolve positive evidence from retained, host-authenticated calls."""
    calls, results = traces['calls'], traces['tool_results']
    by_alias = {row['call_id']: row for row in calls if 'time' in row}
    by_native = defaultdict(list)
    aliases = defaultdict(list)
    problems, incidents, local_patches = [], [], []
    seen_results, finds = set(), {}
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
    for alias, row in by_alias.items():
        if _cap(row) in SOURCE_TOOLS and alias not in seen_results:
            incidents.append(dict(_incident(row), reason='no source tool result recorded'))
            problems.append('a scoped source call has no recorded result')

    files, checkouts, citations = _claims(packet, set(by_native) | set(finds) | {
        alias for alias, row in by_alias.items() if _cap(row) in SOURCE_TOOLS})
    relevant = set(files)
    for subject in packet['outputs'].values():
        relevant.update(subject.get('file_versions', {}))
    alias_to_native = {alias: native for native, ids in aliases.items() for alias in ids}
    cited_native = {alias_to_native.get(ref, ref) for ref in citations}
    relevant.update(finds[ref]['file']['path'] for ref in citations if ref in finds)
    authenticated, read_versions, inspect_versions, latest = {}, {}, {}, {}
    selected = set(cited_native)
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
            receipt = _source_receipt(row, archived_call(call), packet['reviewing_release'])
        except (KeyError, OSError, TypeError, ValueError):
            incidents.append(dict(_incident(row), reason='the scoped source receipt could not be authenticated'))
            problems.append('a relevant source receipt could not be authenticated')
            continue
        authenticated[call] = receipt
        receipt['observed_at'] = row.get('ts', row.get('time'))
        if 'seq' in row:
            receipt['telemetry_seq'] = row['seq']
        if call in aliases:
            receipt['transcript_call_ids'] = sorted(set(aliases[call]))
        if cap == 'read':
            file = receipt['file']
            if file['path'] not in relevant and call not in selected:
                continue
            identity = (file['path'], file['sha256'], file['bytes'], receipt['release'])
            group = read_versions.setdefault(identity, dict(file=file, observations=0))
            group['observations'] += 1
            group['latest'] = receipt
            latest[file['path']] = receipt
        elif cap == 'inspect':
            identity = tuple(receipt['checkout'].values()) + (receipt['release'],)
            group = inspect_versions.setdefault(identity, dict(checkout=receipt['checkout'], observations=0))
            group['observations'] += 1
            group['latest'] = receipt
        else:
            selected.add(call)  # Keep every genuine mutation, including superseded postimages.

    for path, digests in sorted(files.items()):
        found = latest.get(path, {})
        if digests != {found.get('file', {}).get('sha256')} or not found.get('release_matches_review'):
            problems.append(f'no current, authenticated read matches the submitted identity for {path}')
    for checkout in checkouts:
        if not any(row['latest']['release_matches_review'] and all(
                row['checkout'].get(k) == v for k, v in checkout.items()) for row in inspect_versions.values()):
            problems.append('no authenticated inspection matches a submitted checkout and revision')
    cited_finds = {}
    for ref, receipt in finds.items():
        if ref not in citations:
            continue
        supporters = [group['latest'] for group in read_versions.values() if group['latest']['release_matches_review']
                      and all(group['file'][k] == v for k, v in receipt['file'].items())]
        if supporters:
            cited_finds[ref] = dict(receipt, corroborating_read=supporters[-1]['call'])
    for ref, assertions in sorted(citations.items()):
        receipt = cited_finds.get(ref) or authenticated.get(alias_to_native.get(ref, ref))
        if not receipt or not receipt.get('release_matches_review', ref in cited_finds) or any(
                (receipt.get('file', {}).get('path'), receipt.get('file', {}).get('sha256')) != identity
                for identity in assertions):
            problems.append(f'a cited source receipt could not be matched to the submission: {ref}')

    return dict(format=FORMAT, scope=_fields(traces, 'node_id', 'since'),
                history_counts=dict(calls=len(calls), tool_results=len(results),
                                    backend_calls=sum('ts' in row for row in calls),
                                    successful_reads=sum(1 for row in calls if _cap(row) == 'read'
                                                         and row.get('outcome') == 'ok'),
                                    incidents=len(incidents)),
                read_versions=list(read_versions.values()), inspections=list(inspect_versions.values()),
                receipts=[authenticated[call] for call in ordered if call in selected and call in authenticated],
                source_finds=list(cited_finds.values()),
                local_patches=local_patches, incidents=incidents), list(dict.fromkeys(problems))
