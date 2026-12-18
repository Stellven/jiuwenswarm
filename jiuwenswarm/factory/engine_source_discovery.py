"""Locate candidate implementation excerpts in a pinned engine tree using observed evidence."""

from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import PurePosixPath
import re

from . import engine_source_candidate as source


SCHEMA = 'factory.engine-source-discovery/1'
MAX_CONTEXT_BYTES = 11999
MAX_CANDIDATES = 5
MAX_EXCERPT_BYTES = 2350
_FILE_BATCH = 24
_TRACE_LIMIT = 18
_METRICS = {
    'tok_s': 'tok_s', 'decode_tokens_per_second': 'tok_s',
    'ttft_ms': 'ttft_ms', 'client_ttft_ms': 'ttft_ms',
    'itl_p50_ms': 'itl_p50_ms', 'inter_token_latency_p50_ms': 'itl_p50_ms',
    'itl_p95_ms': 'itl_p95_ms', 'inter_token_latency_p95_ms': 'itl_p95_ms',
    'itl_p99_ms': 'itl_p99_ms', 'inter_token_latency_p99_ms': 'itl_p99_ms',
    'peak_vram_mib': 'peak_vram_mib',
}
_PRIVATE_WORDS = {'authorization', 'bearer', 'credential', 'password', 'secret', 'token_file', 'api_key'}
_DIAGNOSTIC_WORDS = {'debug', 'diagnostic', 'diagnostics', 'log', 'logger', 'logging', 'telemetry',
                     'trace', 'tracing', 'verbose', 'verbosity'}
_SELECTION_KEYS = {'algorithm', 'backend', 'mode', 'variant'}
_GENERIC_SETTING = {'batch', 'exact', 'id', 'lookup', 'mode', 'name', 'type', 'report', 'seed', 'temperature'}
_TRACE_IDENTIFIER = re.compile(r'\b[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)+\b')
_LOG_SYMBOL = re.compile(
    r'(?:^|[\s\]#,])([A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+)(?=:\s|\(|\s*=\s*[-+]?\d)', re.M,
)
_READY_LOG = re.compile(r'(?im)^.*(?:server\s+(?:is\s+)?(?:listening|ready)|listening\s+on\s+(?:https?://|port))[^\n]*\n')
_TRACE_LOCATION = re.compile(r'(?<![\w./-])([A-Za-z0-9_./-]+\.(?:c|cc|cpp|cu|cuh|h|hpp)):(\d{1,7})\b')
_NON_CODE = re.compile(
    r'R"(?P<delimiter>[^\s()\\]{0,16})\([\s\S]*?\)(?P=delimiter)"'
    r'|"(?:\\[\s\S]|[^"\\])*"|(?<![\w])\x27(?:\\[\s\S]|[^\x27\\])*\x27'
    r'|/\*[\s\S]*?\*/|//[^\n]*'
)
_FLAG_REGISTRATION = re.compile(r'"--[a-zA-Z0-9][\w-]*"|\b(?:argc|argv|getenv)\b')
_CALL = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]*)\s*(?=\(|<<<)')
_IDENTIFIER = re.compile(r'\b[A-Za-z_][A-Za-z0-9_]*\b')
_OPERATION = re.compile(r'\b(?:if|for|while|return|switch)\b|(?<![<>=!])=(?!=)|\+\+|--|\w+\s*\([^;]*\)\s*[{;]')
_FLOW = re.compile(r'\b(?:if|for|while|return|switch)\b|(?<![<>=!])=(?!=)|\+\+|--')


def _normal(value):
    return re.sub(r'[^a-z0-9]+', '_', value.lower()).strip('_')


def _public_term(term):
    return bool(term) and not any(f'_{word}_' in f'_{term}_' for word in _PRIVATE_WORDS)


def _runtime_term(term):
    return _public_term(term) and not _DIAGNOSTIC_WORDS.intersection(term.split('_'))


def _aliases(term):
    yield term
    if term.startswith(('llama_', 'ggml_')):
        yield term.split('_', 1)[1]
    if 'attention' in term:
        yield term.replace('attention', 'attn')


def _setting_signals(settings, active, inactive, selected):
    if not isinstance(settings, dict):
        return
    for name, value in settings.items():
        if not isinstance(name, str) or len(name) > 100:
            continue
        key = _normal(name)
        if not _runtime_term(key):
            continue
        if isinstance(value, dict):
            if value.get('enabled') is False:
                _setting_signals(value, inactive, inactive, inactive)
            else:
                _setting_signals(value, active, inactive, selected)
        elif key not in _GENERIC_SETTING and key.count('_') in range(1, 8):
            disabled = value is None or value is False or (type(value) is int and value == 0) or (
                isinstance(value, str) and value.lower() in {'', 'off', 'false', 'none', 'disabled', '0'}
            )
            destination = inactive if disabled else active
            destination.update(term for term in _aliases(key) if _runtime_term(term))
        if isinstance(value, str) and 3 <= len(value) <= 100 and re.fullmatch(r'[A-Za-z][\w.-]*', value):
            term = _normal(value)
            if _runtime_term(term) and term not in {'off', 'false', 'none', 'disabled'}:
                if key in _SELECTION_KEYS:
                    selected.update(_aliases(term))
                elif _TRACE_IDENTIFIER.fullmatch(value):
                    active.update(_aliases(term))


def _observation_rows(evidence):
    rows = {}
    for document in (evidence.get('parent_report'), evidence.get('report'), evidence):
        if not isinstance(document, dict):
            continue
        workloads = document.get('workloads')
        pairs = workloads.items() if isinstance(workloads, dict) else ()
        for name, row in pairs:
            if isinstance(name, str) and name and len(name) <= 64 and isinstance(row, dict):
                metrics = rows.setdefault(name, {})
                for key, field in _METRICS.items():
                    value = row.get(key)
                    if type(value) in (int, float) and 0 < value < 1e12 and math.isfinite(value):
                        metrics[field] = value
        for result in document.get('results', ()) if isinstance(document.get('results'), list) else ():
            if not isinstance(result, dict) or result.get('arm', 'candidate') != 'candidate':
                continue
            name, key, value = result.get('request'), result.get('metric'), result.get('value')
            field = _METRICS.get(key) if isinstance(key, str) else None
            if (isinstance(name, str) and 0 < len(name) <= 64 and field
                    and type(value) in (int, float) and 0 < value < 1e12 and math.isfinite(value)):
                rows.setdefault(name, {})[field] = value
    return {name: metrics for name, metrics in rows.items() if metrics}


def _trace_signals(evidence):
    symbols, locations = Counter(), Counter()
    for name in ('engine_log', 'logs', 'trace', 'trace_events'):
        item = evidence.get(name)
        if isinstance(item, str):
            # Early lines hold engine startup, while the tail often holds active stage names.
            text = item if len(item) <= 65536 else item[:32768] + '\n' + item[-32768:]
            marker = _READY_LOG.search(text) if name in ('engine_log', 'logs') else None
            if marker:
                text = text[marker.end():]
            is_log = name in ('engine_log', 'logs')
            pattern = _LOG_SYMBOL if is_log else _TRACE_IDENTIFIER
            seen = Counter(_normal(match) for match in pattern.findall(text)
                           if len(match) <= 100 and (not is_log or (
                               not match.isupper() and _runtime_term(_normal(match)))))
            limit = 3 if is_log else 8
            symbols.update({term: min(count, limit) for term, count in seen.items()})
            locations.update((path, int(line)) for path, line in _TRACE_LOCATION.findall(text) if len(path) <= 240)
        elif isinstance(item, list):
            for row in item[:1024]:
                if not isinstance(row, dict):
                    continue
                for key in ('symbol', 'function', 'kernel', 'operation', 'name'):
                    value = row.get(key)
                    if isinstance(value, str) and 4 <= len(value) <= 100 and value.isascii():
                        term = _normal(value)
                        if _public_term(term) and term not in _GENERIC_SETTING:
                            symbols[term] += 8
                path, line = row.get('path'), row.get('line')
                if isinstance(path, str) and len(path) <= 240 and type(line) is int and 0 < line < 10_000_000:
                    locations[path, line] += 4
    # Trace paths may be absolute host paths. Only suffix matches to real tracked paths are used.
    return ({term: count for term, count in symbols.most_common(_TRACE_LIMIT) if _public_term(term)},
            dict(locations.most_common(_TRACE_LIMIT)))


def _measured_focus(rows, evidence):
    focus = {}
    if any({'tok_s', 'itl_p50_ms', 'itl_p95_ms', 'itl_p99_ms'} & row.keys() for row in rows.values()):
        focus.update(decode=3, token=1)
    if any('ttft_ms' in row for row in rows.values()):
        focus.update(prefill=3, prompt=1)
    if any('peak_vram_mib' in row for row in rows.values()):
        focus.update(allocation=1, buffer=1)
    for document in (evidence.get('report'), evidence.get('parent_report'), evidence):
        verification = document.get('verification') if isinstance(document, dict) else None
        if isinstance(verification, dict) and verification.get('observed_verification_batches'):
            focus.update(speculative=6, draft=4, accept=2)
            break
    return focus


def _signals(config, evidence):
    active, inactive, selected = set(), set(), set()
    _setting_signals(evidence.get('recipe'), active, inactive, selected)
    for key in ('settings', 'candidate', 'runtime'):
        _setting_signals(evidence.get(key), active, inactive, active)
    parent_report = evidence.get('parent_report')
    if isinstance(parent_report, dict):
        _setting_signals(parent_report.get('recipe'), active, inactive, active)
    _setting_signals(config['switches'], active, inactive, active)
    rows = _observation_rows(evidence)
    focus = _measured_focus(rows, evidence)
    trace, locations = _trace_signals(evidence)
    profile = evidence.get('profile')
    measured = {}
    if profile:
        for key, row in profile['signals'].items():
            if row['max'] <= 0 or row['symbol'] == 'server_timings':
                continue
            for match in (key.rsplit('.', 1)[-1], row['symbol']):
                for term in _aliases(_normal(match)):
                    if _runtime_term(term):
                        measured[term] = 19
    active.difference_update(inactive)
    selected.difference_update(inactive)
    terms = {**focus, **{term: 9 for term in sorted(active)[:32]},
             **{term: 18 for term in sorted(selected)[:12]}}
    for term, count in trace.items():
        if term not in inactive:
            terms[term] = max(terms.get(term, 0), 7 + min(2 * count, 12))
    terms.update({term: max(terms.get(term, 0), weight) for term, weight in measured.items() if term not in inactive})
    summary = {
        'active_settings': list(dict.fromkeys([*sorted(selected), *sorted(active)]))[:12],
        'inactive_settings': sorted(inactive)[:12],
        'trace_identifiers': list(trace)[:8],
        'measurement_focus': list(focus),
        'workloads': dict(sorted(rows.items())[:6]),
    }
    if profile:
        summary['profile'] = profile
    return terms, inactive, locations, summary, set(measured)


def _matcher(terms):
    if not terms:
        return None
    joined = '|'.join(re.escape(term) for term in sorted(terms, key=lambda term: (-len(term), term)))
    return re.compile(rf'(?:^|(?<=_))(?:{joined})(?=_|$)')


def _matches(matcher, value):
    return set(matcher.findall(_normal(value))) if matcher else set()


def _tracked_files(repo, tree):
    entries = source._git(repo, 'ls-tree', '-r', '-l', '-z', tree).split(b'\0')
    for entry in entries:
        if not entry.startswith(b'100644 blob '):
            continue
        meta, name = entry.split(b'\t', 1)
        _, _, blob, size = meta.split()
        path = name.decode('utf-8', errors='replace')
        if len(path) <= 240 and source.SOURCE_PATH.fullmatch(path) and int(size) <= source.MAX_SOURCE_BYTES:
            yield path, blob, int(size)


def _file_contents(repo, files):
    # Git batch mode scans the entire eligible tracked implementation without
    # starting a separate process for each blob. Candidate excerpts are checked
    # again with the exact same file read used by source CC admission.
    for offset in range(0, len(files), _FILE_BATCH):
        batch = files[offset:offset + _FILE_BATCH]
        raw = source._git(repo, 'cat-file', '--batch', data=b'\n'.join(blob for _, blob, _ in batch) + b'\n')
        cursor = 0
        for path, blob, size in batch:
            header = f'{blob.decode()} blob {size}\n'.encode()
            if not raw.startswith(header, cursor):
                raise ValueError('Unexpected Git blob response during source discovery')
            start = cursor + len(header)
            data = raw[start:start + size]
            cursor = start + size + 1
            if raw[cursor - 1:cursor] != b'\n':
                raise ValueError('Truncated Git blob during source discovery')
            if not source.CONTROL_BYTE.search(data):
                try:
                    text = data.decode('utf-8')
                except UnicodeDecodeError:
                    continue
                yield path, text


def _locations(path, locations):
    lines = Counter()
    for (observed, line), count in locations.items():
        seen = observed.replace('\\', '/')
        if seen == path or seen.endswith('/' + path):
            lines[line - 1] += min(count, 8) + 18
        elif seen == PurePosixPath(path).name:
            lines[line - 1] += min(count, 8) + 8
    return lines


def _exclusions(evidence):
    choices = evidence.get('excluded_edits', [])
    if not isinstance(choices, list) or len(choices) > 128:
        raise ValueError('Invalid source discovery exclusions')
    ranges = {}
    for row in choices:
        path = row.get('path') if isinstance(row, dict) else None
        if not isinstance(path, str) or not source.SOURCE_PATH.fullmatch(path):
            raise ValueError('Invalid source discovery exclusion path')
        first, last = row.get('start_line', 1), row.get('end_line', 10_000_000)
        if type(first) is not int or type(last) is not int or not 1 <= first <= last <= 10_000_000:
            raise ValueError('Invalid source discovery exclusion lines')
        ranges.setdefault(path, []).append((first - 1, last))
    return ranges


_COUNTER_OUTPUT = re.compile(
    r'\b[A-Za-z_]\w*\s*\(\s*"(?P<format>[^"\n]{1,1024})"\s*,'
    r'(?P<arguments>[\w.,\s]{1,1024})\)\s*;'
)
_FIELD = re.compile(r'(?:#(?P<counter>[a-z][a-z0-9_]*)\s*=\s*)?%(?:hh|ll|[hljztL])?[diouxXfegcsp]')


def _counter_updates(text, signals, exclusions):
    """Follow a measured printf field to an update when the arguments are unambiguous."""
    if not signals or '#' not in text:
        return None
    observed = {name: row for name, row in signals.items()
                if row['max'] > 0 and row['symbol'] != 'server_timings' and row['symbol'] in text}
    if not observed:
        return None
    code = _NON_CODE.sub(lambda m: ' ' + '\n' * m[0].count('\n'), text).split('\n')
    best = None
    for call in _COUNTER_OUTPUT.finditer(text):
        fmt = call['format']
        fields = list(_FIELD.finditer(fmt))
        args = [value.strip() for value in call['arguments'].split(',')]
        if fmt.count('%') != len(fields) or len(fields) != len(args):
            continue
        end = text.count('\n', 0, call.start())
        if not _CALL.search(code[end]):
            continue
        for field, arg in zip(fields, args):
            name = field['counter']
            row = observed.get(name)
            if not row or not _IDENTIFIER.fullmatch(arg):
                continue
            # Only simple local counters within the emitting function. Neither
            # a label nor the emitted numeric value is a time measurement.
            symbol = re.compile(r'\b' + re.escape(row['symbol']) + r'\s*\(')
            origin = next((n for n in range(end, max(-1, end - 256), -1) if symbol.search(code[n])), None)
            if origin is None:
                continue
            mutation = re.compile(r'(?:\+\+|--)\s*\b' + re.escape(arg) + r'\b|\b' +
                                  re.escape(arg) + r'\s*(?:\+\+|--|\+=|-=)')
            for n in range(origin, end):
                if not mutation.search(code[n]) or any(left <= n < right for left, right in exclusions):
                    continue
                score = 120 + min(20, math.log2(row['max'] + 1))
                if best is None or score > best[0]:
                    best = (score, n, {name}, False)
    return best


def _best_location(path, text, terms, matcher, inactive, locations, exclusions):
    trace_lines = _locations(path, locations)
    if _matches(inactive, PurePosixPath(path).stem) and not trace_lines:
        return None
    filename_hits = _matches(matcher, PurePosixPath(path).stem)
    # Match executable identifiers. Option spelling, help text and log strings
    # can mention a selected mode without implementing or invoking it.
    original = text.split('\n')
    code = _NON_CODE.sub(lambda match: ' ' + '\n' * match[0].count('\n'), text).split('\n')
    registration = [bool(_FLAG_REGISTRATION.search(line)) for line in original]
    flow = [int(bool(_FLOW.search(line)) and not line.lstrip().startswith('#') and not registration[index])
            for index, line in enumerate(code)]
    best = None
    for index, line in enumerate(code):
        if any(left <= index < right for left, right in exclusions):
            continue
        if not line.strip() or line.lstrip().startswith('#') or registration[index]:
            continue
        traced = trace_lines[index]
        if not traced and not _matches(matcher, line):
            continue
        hits = set().union(*(_matches(matcher, identifier) for identifier in _IDENTIFIER.findall(line)))
        if not hits and not traced:
            continue
        if _matches(inactive, line) and not traced and not hits - filename_hits:
            continue
        calls = set().union(*(_matches(matcher, symbol) for symbol in _CALL.findall(line)))
        left, right = max(0, index - 4), index + 7
        near_flow = sum(flow[left:right])
        if not near_flow and not (calls and '{' in line and _OPERATION.search(line)):
            continue
        evidence_score = sum(terms[term] for term in hits)
        call_score = sum(terms[term] for term in calls)
        file_score = sum(terms[term] for term in hits & filename_hits)
        penalty = min(30, 6 * sum(registration[left:right]))
        score = 3 * evidence_score + 2 * call_score + min(22, file_score) + 4 * traced
        # Prefer updates to observed counters over declaration or format arguments.
        if '++' in line or '--' in line or '+=' in line or '-=' in line:
            score += min(20, 2 * evidence_score)
        score += min(12, near_flow * 2) - penalty
        if score > 0 and (best is None or score > best[0]):
            best = (score, index, hits, bool(traced))
    if best and not best[3] and not flow[best[1]]:
        # A summary call can mention several related counters together. Its
        # arguments help rank the file, but the edit belongs near the updates.
        score, index, hits, traced = best
        for nearby in range(max(0, index - 24), index):
            if (flow[nearby] and hits.intersection(_matches(matcher, code[nearby]))
                    and not any(left <= nearby < right for left, right in exclusions)):
                return score, nearby, hits, traced
    return best


def _excerpt(lines, index, exclusions):
    if len(lines[index].encode()) > MAX_EXCERPT_BYTES:
        return None
    start, stop = index, index + 1
    size = len(lines[index].encode()) + 8
    left = max((last for _, last in exclusions if last <= index), default=0)
    right = min((first for first, _ in exclusions if first > index), default=len(lines))
    for distance in range(1, 27):
        advanced = False
        for line, preceding in ((index - distance, True), (index + distance, False)):
            if not left <= line < right or line not in (start - 1, stop):
                continue
            width = len(lines[line].encode()) + 8
            if size + width <= MAX_EXCERPT_BYTES:
                size += width
                start = line if preceding else start
                stop = stop if preceding else line + 1
                advanced = True
        if not advanced:
            break
    return start + 1, stop, ''.join(lines[start:stop])


def _bottleneck_sites(files, targets):
    """Accept a sampled path only when it names one tracked source file."""
    sites = {}
    for index, target in enumerate(targets):
        file, line = target.get('file'), target.get('line')
        if not file or not line:
            continue
        matches = [path for path, _, _ in files
                   if path == file or path.endswith('/' + file) or file.endswith('/' + path)]
        if len(matches) == 1:
            sites[index] = matches[0], line - 1
    return sites


def _sampled_definition(code, target):
    # DWARF is optional. An exact sampled symbol can still be tied to one
    # definition in the pinned tree. Calls, overloads and ambiguity stay unresolved.
    name = target['symbol'].split('(', 1)[0].split('<', 1)[0].split()[-1:]
    if not name:
        return []
    name = name[0].split('::')[-1]
    if not re.fullmatch(r'[A-Za-z_]\w*', name):
        return []
    identifier = re.compile(r'\b' + re.escape(name) + r'\s*\(')
    matches = []
    for match in identifier.finditer(code):
        start = code.rfind('\n', 0, match.start()) + 1
        prefix = code[start:match.start()].lstrip()
        if (re.search(r'\b(?:return|if|while|for|switch|throw|case)\b|[=;{},.]|->', prefix)
                or not _DEFINITION_TAIL.match(code, match.end())):
            continue
        matches.append(code.count('\n', 0, match.start()))
    return matches


_DEFINITION_TAIL = re.compile(
    r'(?:[^(){};]|\([^(){};]*\))*\)\s*(?:(?:const|noexcept|override|final)\s*)*'
    r'(?:->\s*[_\w:<>,*& ]+\s*)?\{'
)


def _observed_candidate(repo, tree, path, line, target, resolution, exclusions):
    row = _candidate(repo, tree, path, (0, line, set(), True), exclusions, set())
    if row:
        row.update(reason='Sampled on-CPU work at a tracked source site',
                   bottleneck={**target, 'resolution': resolution, 'site_line': line + 1})
    return row


def _candidate(repo, tree, path, anchor, exclusions, measured):
    _, index, hits, trace = anchor
    raw = source._read_file(repo, tree, path)
    lines = raw.decode('utf-8').split('\n')
    excerpt = _excerpt([line + '\n' for line in lines[:-1]] + [lines[-1]], index, exclusions)
    if excerpt is None:
        return None
    first, last, text = excerpt
    matched = ', '.join(sorted(hits)[:6])
    reason = 'Implementation hypothesis based on enabled settings and request metrics'
    if trace:
        reason = 'Observed trace location intersects implementation code'
    elif measured.intersection(hits):
        reason = 'Implementation references an active counter or its emitting symbol'
    if matched:
        reason += f' ({matched})'
    return dict(path=path, before_sha256=sha256(raw).hexdigest(), content=text, parent_head_tree=tree,
                reason=reason, start_line=first, end_line=last)


def _cuda_sites(files, probe, exclusions):
    """Prefer a measured sequence of fused ops over incidental name matches."""
    ranked = []
    for path, text in files:
        if not path.endswith(('.cu', '.cuh')):
            continue
        code = _NON_CODE.sub(lambda m: ' ' + '\n' * m[0].count('\n'), text)
        lines = code.split('\n')
        excluded = exclusions.get(path, ())
        ops = [(m[1].lower(), m.start()) for m in re.finditer(r'\bGGML_OP_([A-Z][A-Z_0-9]+)\b', code)]
        for rank, op in enumerate(probe['top_ops']):
            tokens = op['op'].lower().split('+')
            if op['gpu_us_per_token'] <= 0:
                continue
            label = tokens[0]
            for j, (symbol, offset) in enumerate(ops):
                if symbol != label:
                    continue
                length = 1
                while (length < len(tokens) and j + length < len(ops)
                       and ops[j + length][0] == tokens[length]
                       and ops[j + length][1] - offset < 1100):
                    length += 1
                if length < 2:
                    continue
                index = code.count('\n', 0, offset)
                if not any(start <= index < end for start, end in excluded):
                    ranked.append((rank, -length, path, index, label, op))
            # Ignore ubiquitous single names such as ADD, CPY or VIEW.
            if len(label) < 5 or label in ('reshape', 'scale', 'unary'):
                continue
            pattern = re.compile(r'(?:^|_)' + re.escape(label) + r'(?:_|$)')
            for i, line in enumerate(lines):
                if label not in line.lower() or line.lstrip().startswith('#'):
                    continue
                if any(a <= i < b for a, b in excluded):
                    continue
                if not any(pattern.search(symbol.lower()) for symbol in _CALL.findall(line)):
                    continue
                if not any(_FLOW.search(x) for x in lines[i:i+16]):
                    continue
                if re.search(r'\b(?:static|void|bool|__global__|__device__)\b', line):
                    ranked.append((rank, -1, path, i, label, op))
    return sorted(ranked, key=lambda item: item[:4])


def _dispatch_excerpt(row, site_line, tokens):
    """Restrict edits to the braced guard that actually matches the ranked op."""
    content = row['content']
    code = _NON_CODE.sub(lambda m: re.sub(r'[^\n]', ' ', m[0]), content)
    lines = content.splitlines(keepends=True)
    target = r'\b' + r'\s*,\s*'.join('GGML_OP_' + re.escape(token) for token in tokens) + r'\b'

    def matching(start, left, right):
        depth = 0
        for pos in range(start, len(code)):
            depth += (code[pos] == left) - (code[pos] == right)
            if not depth:
                return pos
        return None

    for guard in re.finditer(r'(?m)^[ \t]*if\s*\(', code):
        close = matching(guard.end() - 1, '(', ')')
        if close is None:
            continue
        site = re.search(target, code[guard.end():close])
        if not site or row['start_line'] + code.count('\n', 0, guard.end() + site.start()) != site_line:
            continue
        body = re.match(r'\s*\{', code[close + 1:])
        if not body:
            continue
        end = matching(close + body.end(), '{', '}')
        first = code.count('\n', 0, guard.start())
        # A long body may extend beyond the bounded excerpt. Never extend it
        # to the next dispatch or include a sibling on a shared closing line.
        stop = len(lines)
        if end is not None:
            stop = code.count('\n', 0, end) + 1
            if code[end + 1:].split('\n', 1)[0].strip():
                stop -= 1
        if row['start_line'] + stop <= site_line:
            continue
        return dict(row, start_line=row['start_line'] + first, end_line=row['start_line'] + stop - 1,
                    content=''.join(lines[first:stop]))
    return None


def loop_fusion_sites(text, tokens):
    """Resolve a direct fusion check in a range-for over constant GGML operations.

    Return zero-based loop, predicate, and closing lines. Only the braced body
    can be edited. Do not infer an operation from a helper or a nested loop.
    """
    if len(tokens) < 2 or tokens[0] != tokens[1]:
        return
    clean = _NON_CODE.sub(lambda m: re.sub(r'[^\n]', ' ', m[0]), text)
    lines = clean.splitlines()
    header = re.compile(r'\s*for\s*\(\s*(?:const\s+)?ggml_op\s+(\w+)\s*:\s*\{([^{}]+)\}\s*\)\s*\{\s*')
    for start, line in enumerate(lines):
        match = header.fullmatch(line)
        if not match:
            continue
        alias = match[1]
        values = [v.strip() for v in match[2].split(',')]
        if ('GGML_OP_' + tokens[0] not in values or
                not all(re.fullmatch(r'GGML_OP_[A-Z0-9_]+', v) for v in values)):
            continue
        pattern = [alias if t == tokens[0] else 'GGML_OP_' + t for t in tokens]
        ops = r'\s*,\s*'.join(map(re.escape, pattern))
        guard = re.compile(r'\s*(?:\}\s*else\s+)?if\s*\(\s*ggml_cuda_can_fuse\s*\(\s*cgraph\s*,\s*i\s*,'
                           r'\s*\{\s*' + ops + r'\s*\}\s*,\s*\{\s*\}\s*\)\s*\)\s*\{\s*')
        depth = 1
        for index in range(start + 1, len(lines)):
            row = lines[index]
            if re.search(r'\b' + re.escape(alias) + r'\s*=(?!=)', row):
                break
            outer = depth - int(row.lstrip().startswith('}'))
            if outer == 1 and guard.fullmatch(row):
                level = 1
                for end in range(index + 1, len(lines)):
                    level += lines[end].count('{') - lines[end].count('}')
                    if level <= 0:
                        if level == 0 and lines[end].lstrip().startswith('}'):
                            yield start, index, end
                        break
            depth += row.count('{') - row.count('}')
            if depth <= 0:
                break


def _ranked_dispatch(repo, tree, files, probe, exclusions, result, tested):
    """Use the first remaining operation with an instrumentable host dispatch."""
    from .engine_cuda_branch import dispatch_bounds

    seen = {(row['op'], tuple(row['shape'])) for row in tested}
    ranking = result['ranking'] = dict(target=None, skipped=[])
    dispatchers = {}
    for path, text in _file_contents(repo, [item for item in files if item[0].endswith('.cu')]):
        bounds = dispatch_bounds(text)
        if bounds:
            dispatchers[path] = (text, *(text.count('\n', 0, offset) for offset in bounds))
    for rank, op in enumerate(probe['top_ops'], 1):
        target = dict(op=op['op'], shape=op['shape'])
        if (op['op'], tuple(op['shape'])) in seen:
            ranking['skipped'].append(dict(rank=rank, reason='tested'))
            continue
        tokens = op['op'].split('+')
        if len(tokens) > 1 and op['gpu_us_per_token'] > 0:
            for path, (text, first, last) in dispatchers.items():
                lines = text.splitlines()
                sites = _cuda_sites([(path, text)], {'top_ops': [op]}, exclusions)
                candidates = [(-length, index) for _, length, _, index, _, _ in sites
                              if first < index < last and length <= -2]
                # Some dispatches check only the first op, delegating the
                # remaining match to a helper. Keep this weaker anchor explicit.
                guard = re.compile(r'\bif\s*\(\s*node->op\s*==\s*GGML_OP_' + re.escape(tokens[0]) + r'\s*\)\s*\{')
                excluded = exclusions.get(path, ())
                candidates.extend((1, i) for i in range(first + 1, last) if guard.match(lines[i].strip())
                                  and not any(a <= i < b for a, b in excluded))
                for matches, index in candidates:
                    row = _candidate(repo, tree, path, (0, index, {tokens[0].lower()}, False), excluded, set())
                    if row:
                        row = _dispatch_excerpt(row, index + 1, tokens[:matches])
                    if not row:
                        continue
                    row.update(reason='Instrumentable CUDA fusion dispatch',
                               gpu_operation=dict(target, gpu_us_per_token=op['gpu_us_per_token'],
                                                  matched_symbol=tokens[0].lower(), prefix_length=matches,
                                                  site_line=index + 1))
                    result['candidates'].append(row)
                    ranking.update(target=target, rank=rank)
                    return result
                for loop, site, end in loop_fusion_sites(text, tokens):
                    if not first < loop < site < end < last or end <= site + 1:
                        continue
                    if any(a < end and b > site for a, b in excluded):
                        continue
                    row = _candidate(repo, tree, path, (0, site + 1, set(), False), excluded, set())
                    if not row:
                        continue
                    stop = min(row['end_line'], end)
                    content = ''.join(text.splitlines(keepends=True)[site + 1:stop])
                    if not content.strip():
                        continue
                    row.update(reason='Instrumentable shared CUDA fusion dispatch', content=content,
                               start_line=site + 2, end_line=stop,
                               gpu_operation=dict(target, gpu_us_per_token=op['gpu_us_per_token'],
                                                  matched_symbol=tokens[0].lower(), prefix_length=len(tokens),
                                                  site_line=site + 1, loop_line=loop + 1))
                    result['candidates'].append(row)
                    ranking.update(target=target, rank=rank)
                    return result
        ranking['skipped'].append(dict(rank=rank, reason='no-instrumentable-site'))
    return result


def _cuda_context(repo, tree, files, probe, exclusions, result):
    paths = set()
    sites = _cuda_sites(_file_contents(repo, files), probe, exclusions)
    for _, negative_matches, path, index, symbol, op in sites:
        if op != probe['top_ops'][0]:
            continue
        if path in paths:
            continue
        row = _candidate(repo, tree, path, (0, index, {symbol}, False), exclusions.get(path, ()), set())
        if not row:
            continue
        row.update(reason='CUDA implementation hypothesis from a timed operator group',
                   gpu_operation=dict(op=op['op'], shape=op['shape'], gpu_us_per_token=op['gpu_us_per_token'],
                                      matched_symbol=symbol, prefix_length=-negative_matches, site_line=index + 1))
        result['candidates'].append(row)
        if len(json.dumps(result, ensure_ascii=True).encode()) > 18000:
            result['candidates'].pop()
            continue
        paths.add(path)
        if len(paths) == MAX_CANDIDATES:
            break
    return result


def validate_cuda_source_query(query):
    from .engine_cuda_op_probe import OP

    if (not isinstance(query, dict) or set(query) != {'op', 'shape'}
            or not isinstance(query['op'], str) or len(query['op']) > 512 or not OP.fullmatch(query['op'])
            or not isinstance(query['shape'], list) or len(query['shape']) != 4
            or any(type(dim) is not int or not 0 <= dim < 2**40 for dim in query['shape'])):
        raise ValueError('Expected an exact CUDA operation and four bounded shape dimensions')
    return query


def _static_cuda_sites(files, operation, exclusions):
    # A singleton can have a switch case or explicit guard even when it has
    # no ranked fusion edit point. Every site here is a static candidate.
    tokens = operation['op'].split('+')
    sites = []
    singleton_dispatch = None
    if len(tokens) == 1:
        name = 'GGML_OP_' + re.escape(tokens[0])
        singleton_dispatch = re.compile(r'\b(?:case\s+' + name + r'\s*:|if\s*\([^;{}\n]{0,160}'
                                        + name + r'\b)')
    for path, text in files:
        excluded = exclusions.get(path, ())
        if singleton_dispatch:
            code = _NON_CODE.sub(lambda match: ' ' + '\n' * match[0].count('\n'), text)
            for match in singleton_dispatch.finditer(code):
                line = code.count('\n', 0, match.start())
                if not any(first <= line < last for first, last in excluded):
                    sites.append((0, path, line, 'Static CUDA operator dispatch reference'))
        for _, negative_matches, _, line, _, _ in _cuda_sites(
                [(path, text)], {'top_ops': [operation]}, exclusions):
            rank = 0 if negative_matches < -1 else 1
            label = ('Static CUDA operator sequence' if rank == 0
                     else 'Static CUDA implementation named for the observed operation')
            sites.append((rank, path, line, label))
    return sorted(sites)


def inspect_cuda_source(config, pin, query, profile, evidence):
    """Return only static source hypotheses for an authenticated timer row."""
    tree = config['head_tree']
    result = dict(
        schema='factory.engine-cuda-source-inspection/1', status='unavailable',
        query=query, parent_head_tree=tree, parent_config_sha256=pin,
        report_sha256=evidence['managed']['report_sha256'], candidates=[],
        resolved_dispatch=dict(status='unavailable',
                               reason='The verified timer records operation aggregates and shape. '
                                      'It does not identify the resolved kernel, launch parameters or source lines.'),
    )
    probe = profile.get('cuda_op_probe', {})
    if probe.get('status') != 'measured':
        return dict(result, reason='no_measured_cuda_probe')
    operation = profile.get('queried_cuda_operation')
    result['evidence'] = dict(job_id=profile['job_id'], measurement_sha256=profile['report_sha256'],
                              **{key: probe[key] for key in ('trace_sha256', 'workload_id', 'phase',
                                  'cuda_graphs', 'executable_sha256', 'recipe_sha256', 'model_sha256',
                                  'workloads_sha256', 'gpu_uuid')})
    if operation is None:
        return dict(result, reason='operation_shape_not_observed')
    result['evidence']['operation'] = operation
    exclusions = _exclusions(evidence)
    with source._parent_source(config) as (repo, _, _):
        files = [item for item in _tracked_files(repo, tree) if item[0].endswith(('.cu', '.cuh'))]
        sites = _static_cuda_sites(_file_contents(repo, files), operation, exclusions)
        selected = []
        for _, path, line, reason in sites:
            if any(path == previous['path'] and previous['start_line'] <= line + 1 <= previous['end_line']
                   for previous in selected):
                continue
            row = _candidate(repo, tree, path, (0, line, set(), False), exclusions.get(path, ()), set())
            if row:
                row.update(reason=reason, site_line=line + 1)
                selected.append(row)
            if len(selected) == MAX_CANDIDATES:
                break
    if not selected:
        return dict(result, reason='no_policy_allowed_static_match')
    result.update(status='static_candidates', candidates=selected)
    while result['candidates'] and len(json.dumps(result, ensure_ascii=True).encode()) > MAX_CONTEXT_BYTES:
        result['candidates'].pop()
    if not result['candidates']:
        result.update(status='unavailable', reason='no_bounded_static_excerpt')
    return result


def discover(parent_config_path, *, parent_config_sha256, evidence):
    """Return ranked source excerpts backed by evidence and pinned to the full file bytes."""
    if not isinstance(evidence, dict):
        raise ValueError('Source discovery requires observed evidence')
    config = source._parent_config(parent_config_path, parent_config_sha256)
    tree = config['head_tree']
    terms, inactive, locations, summary, measured = _signals(config, evidence)
    exclusions = _exclusions(evidence)
    result = dict(schema=SCHEMA, parent_head_tree=tree, evidence=summary, candidates=[])
    profile = evidence.get('profile') or {}
    sampled_work = profile.get('bottlenecks', {})
    targets = sampled_work.get('targets', [])
    probe = profile.get('cuda_op_probe', {})
    if not (terms or locations or targets or probe.get('top_ops')):
        return result
    matcher, disabled = _matcher(terms), _matcher(inactive)
    with source._parent_source(config) as (repo, _, _):
        ranked = []
        files = list(_tracked_files(repo, tree))
        if probe.get('status') == 'measured' and probe.get('top_ops'):
            if 'tested' in evidence:
                return _ranked_dispatch(repo, tree, files, probe, exclusions, result, evidence['tested'])
            return _cuda_context(repo, tree, files, probe, exclusions, result)

        signals = profile.get('signals', {})
        sampled_sites = _bottleneck_sites(files, targets)
        definitions = {}
        verified_sites = {}
        for path, text in _file_contents(repo, files):
            excluded = exclusions.get(path, ())
            if targets:
                code = _NON_CODE.sub(lambda match: ' ' + '\n' * match[0].count('\n'), text)
                for index, target in enumerate(targets):
                    location = sampled_sites.get(index)
                    if location and location[0] == path:
                        line = location[1]
                        lines = code.split('\n')
                        if line < len(lines) and lines[line].strip():
                            verified_sites[index] = path, line, 'sampled-line'
                    if index not in sampled_sites:
                        for line in _sampled_definition(code, target):
                            definitions.setdefault(index, []).append((path, line))
            anchor = _best_location(path, text, terms, matcher, disabled, locations, excluded)
            if signals and not _matches(disabled, PurePosixPath(path).stem):
                update = _counter_updates(text, signals, excluded)
                if update and (not anchor or not anchor[3]):
                    anchor = update
                if anchor and not anchor[3] and all(terms[t] < 7 for t in anchor[2]):
                    # A generic term such as "accept" can also name an unrelated socket operation.
                    continue
            if anchor:
                ranked.append((anchor[0], path, anchor))
        # Generic counters may occur in hundreds of unrelated files. Use the
        # frequency across competing anchors to favor distinctive combinations.
        frequency = Counter(term for _, _, anchor in ranked for term in anchor[2])

        def priority(row):
            score, path, (_, _, hits, traced) = row
            if hits and not traced:
                score *= sum(math.log((1 + len(ranked)) / frequency[term]) for term in hits) / len(hits)
            else:
                score *= math.log(1 + len(ranked))
            return -score, path

        sampled_paths = set()
        for index, target in enumerate(targets):
            location = verified_sites.get(index)
            if location is None:
                matches = definitions.get(index, ())
                if len(matches) != 1:
                    continue
                location = (*matches[0], 'symbol-definition')
            path, line, resolution = location
            excluded = exclusions.get(path, ())
            if path in sampled_paths or any(first <= line < last for first, last in excluded):
                continue
            row = _observed_candidate(repo, tree, path, line, target, resolution, excluded)
            if row is None:
                continue
            result['candidates'].append(row)
            if len(json.dumps(result, ensure_ascii=True)) > MAX_CONTEXT_BYTES:
                result['candidates'].pop()
                continue
            sampled_paths.add(path)
            if len(result['candidates']) == MAX_CANDIDATES:
                return result

        for _, path, anchor in sorted(ranked, key=priority):
            if path in sampled_paths:
                continue
            row = _candidate(repo, tree, path, anchor, exclusions.get(path, ()), measured)
            if row is None:
                continue
            if sampled_work and not anchor[3]:
                row['reason'] = 'Implementation hypothesis based on observed stages and active mechanisms'
            result['candidates'].append(row)
            if len(json.dumps(result, ensure_ascii=True)) > MAX_CONTEXT_BYTES:
                result['candidates'].pop()
                continue
            if len(result['candidates']) == MAX_CANDIDATES:
                break
    return result
