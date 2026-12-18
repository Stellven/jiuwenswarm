"""Factory-owned CUDA host dispatch instrumentation for the native event timer."""

import re

# Support a specific timer ABI. Refuse to instrument unknown implementations.
FUSE = 'static int ggml_cuda_try_fuse(ggml_backend_cuda_context * cuda_ctx, ggml_cgraph * cgraph, int i) {'
CALL = 'int nodes_to_skip = ggml_cuda_try_fuse(cuda_ctx, cgraph, i);'
ROW = 'struct row { double us = 0; uint64_t calls = 0; };'
SPAN = 'struct span { cudaEvent_t begin; cudaEvent_t end; key label; };'
COUNT = '++aggregate.calls;'
FORMAT = r'\"gpu_us\":%.6f}\n"'
VALUES = 'item.calls, item.us);'
ABI = (FUSE, CALL, ROW, SPAN, COUNT, FORMAT, VALUES)


def dispatch_bounds(text):
    if any(text.count(anchor) != 1 for anchor in ABI) or 'rsi_probe_' in text:
        return None
    start = text.index(FUSE) + len(FUSE)
    stop = text.find('\n}', start)
    if not start < stop < text.index(ROW) < text.index(CALL):
        return None
    return start, stop


def instrument(original, changed, cc_sha):
    """Tie the first changed host statement to the exact timed span, never to prefill."""
    bounds = dispatch_bounds(original)
    if not bounds or not dispatch_bounds(changed) or not re.fullmatch('[0-9a-f]{64}', cc_sha):
        raise ValueError('Unsupported native CUDA branch probe ABI')
    start, stop = bounds
    if not changed.startswith(original[:start]) or not changed.endswith(original[stop:]):
        raise ValueError('Ranked edits must stay inside the CUDA fusion dispatcher')
    before, after = original.splitlines(True), changed.splitlines(True)
    first = next((i for i, pair in enumerate(zip(before, after)) if pair[0] != pair[1]), len(after))
    # Exclude whitespace-only changes and locate the first actual modified line.
    while first < min(len(before), len(after)) and before[first].strip() == after[first].strip():
        first += 1
    if first >= len(after) or not start <= len(''.join(after[:first])) < dispatch_bounds(changed)[1]:
        raise ValueError('Missing executable CUDA change')
    # Place the witness at the start of a complete statement. Never insert an
    # unconditional statement between an unbraced guard and its body.
    line = first
    while line > 0:
        prior = after[line - 1].strip()
        if prior.endswith((';', '{', '}')) or prior.startswith(('#if', '#else', '#endif')):
            break
        if not prior or prior.startswith('//'):
            line -= 1
            continue
        if prior.startswith('#') or line <= first - 16:
            raise ValueError('Cannot verify this CUDA statement boundary')
        line -= 1
    while line < first and (not after[line].strip() or after[line].strip().startswith('//')):
        line += 1
    statement = after[line].strip()
    if (not statement or statement.startswith(('#', '}', '/', 'else', 'case ', 'default:'))
            or len(''.join(after[:line])) < start
            or any(x in ''.join(after[line:first+1]) for x in ('//', '/*', '*/'))):
        raise ValueError('CUDA branch probe needs an ordinary host statement')
    # A changed predicate only proves entry if it succeeded. A failing or
    # short-circuited guard must never be counted as a hit on that branch.
    if re.match(r'(?:if|for|while|switch)\b', statement):
        opening = next((i for i in range(line, min(line + 32, len(after)))
                        if after[i].rstrip().endswith(('{', ';'))), None)
        if opening is None or opening < first or not after[opening].rstrip().endswith('{'):
            raise ValueError('CUDA predicate instrumentation requires a braced body')
        line = opening + 1
    after.insert(line, '    if constexpr (rsi_probe_active) { rsi_probe_hit = true; }\n')
    source = ''.join(after)
    # The unprofiled specialization contains no probe stores. During profiling
    # carry the hit with its span until the CUDA end event is synchronized.
    replacements = (
        (FUSE, 'template<bool rsi_probe_active>\n' + FUSE[:-3] + ', bool & rsi_probe_hit) {'),
        (CALL, 'bool rsi_probe_seen = false;\n'
               '                int nodes_to_skip = ggml_cuda_try_fuse<profile>(cuda_ctx, cgraph, i, rsi_probe_seen);\n'
               '                if constexpr (profile) { timing.rsi_probe_hit = rsi_probe_seen; }'),
        (ROW, ROW[:-2] + 'uint64_t rsi_probe_hits = 0; };'),
        (SPAN, SPAN[:-2] + 'bool rsi_probe_hit = false; };'),
        (COUNT, COUNT + '\n            aggregate.rsi_probe_hits += sample.rsi_probe_hit;'),
        (FORMAT, r'\"gpu_us\":%.6f,\"site\":\"' + cc_sha + r'\",\"hits\":%" PRIu64 "}\n"'),
        (VALUES, 'item.calls, item.us, item.rsi_probe_hits);'),
    )
    for anchor, replacement in replacements:
        source = source.replace(anchor, replacement, 1)
    return source
