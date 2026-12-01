"""Source checks for the candidate overlay. Inspect added operations in their full C++ scope."""
import re

from helpers.verify_gate import TOKEN, added_lines, blank, marker_calls


def scopes(code):
    """Index balanced blocks after masking literals and comments (offsets stay intact)."""
    starts = []
    blocks = {}
    for brace in re.finditer(r"[{}]", code):
        if brace[0] == "{":
            starts.append(brace.start())
        elif starts:
            blocks[starts.pop()] = brace.start()
    return blocks


def recovering_regions(code, blocks):
    """A sibling handler, an empty catch, a rethrow, or noexcept alone cannot recover a caller."""
    for start in re.finditer(r"\btry\s*\{", code):
        opening = start.end() - 1
        end = blocks.get(opening)
        if end is None:
            continue
        handler = re.compile(r"\s*catch\s*\(\s*(?:\.\.\.|(?:const\s+)?std::(?:exception|bad_alloc)\b[^)]*)\)\s*\{")
        match = handler.match(code, end + 1)
        while match:
            body_end = blocks.get(match.end() - 1)
            if body_end is None:
                break
            body = code[match.end():body_end]
            recovery = re.search(
                r"\b(?:return|break|continue)\b|\b(?:reset|inactive|disable|fallback|restore)\w*\s*\(|"
                r"\b\w+\s*=\s*(?:false|nullptr|0|(?:\w+(?:\.|->))*\w*(?:stock|original|requested)\w*)\b", body, re.I)
            if recovery and not re.search(r"\b(?:throw|abort|terminate)\b", body):
                yield opening, end
                break
            match = handler.match(code, body_end + 1)


# Only ascribe ambiguous methods such as resize() to known allocating containers.
CONTAINER = re.compile(
    r"\bstd::(?:vector|deque|list|set|map|unordered_map|unordered_set)\s*<[^;{}]+?>\s*[&*]*\s*(\w+)")
GROWTH = re.compile(
    r"\bnew\s+(?!\()\w|\b(?:make_unique|make_shared)\s*<|"
    r"(?:\.|->)(?:push_back|emplace_back)\s*\(|"
    r"\b(?P<owner>\w+)\s*(?:\.|->)(?:assign|resize|reserve|emplace|insert)\s*\(|"
    r"\bstd::vector\s*<[^;{}]+?>\s+\w+\s*\(\s*[^)\s]"
)


def unchecked_null_allocations(code, blocks):
    """Check nullable acquisition at the integration site, including a non-throwing new."""
    for match in re.finditer(r"\b(?:(?:std::)?(?:malloc|calloc|realloc)|ggml_backend_alloc\w*)\s*\(|\bnew\s*\(\s*std::nothrow\s*\)", code):
        start = max(code.rfind(ch, 0, match.start()) for ch in ";{}") + 1
        prefix = code[start:match.start()]
        if re.search(r"\b(?:return|if)\b", prefix):
            continue  # propagated result or checked by the enclosing condition
        owner = re.search(r"\b(\w+)\s*(?:=\s*(?:\([^;{}()]*\)\s*)?|\.reset\s*\(\s*)$", prefix)
        if owner:
            name = re.escape(owner[1])
            stop = min((b for a, b in blocks.items() if a < match.start() < b), default=len(code))
            statement_end = code.find(";", match.end(), stop)
            tail = code[statement_end + 1:stop]
            if re.match(rf"\s*if\s*\(\s*(?:!\s*)?{name}\b\s*(?:\)|[!=]=\s*(?:nullptr|NULL|0))", tail):
                continue
        yield match


RULES = {
    "stats_lifetime": "Emit aggregate stats at server teardown. Per-request timings can run repeatedly.",
    'allocation_result': 'Check a nullable feature allocation before consuming it; preserve stock on failure.',
    'allocation_boundary': 'Enclose feature allocation in a recovery boundary and resume stock with an inactive reason.',
}


FUNCTION = re.compile(r"\b(\w+)\s*\((?:[^();{}]|\([^();{}]*\))*\)\s*(?:const\s*)?(?:noexcept\s*)?\{")


def functions(code, blocks):
    for match in FUNCTION.finditer(code):
        opening = match.end() - 1
        if opening in blocks and match[1] not in {"if", "while", "for", "switch", "catch"}:
            yield match[1], match.start(), opening, blocks[opening]


def request_summaries(scratch, sources):
    """Follow direct calls to the function emitting the aggregate stats marker."""
    reporters = set()
    request_hooks = []
    for path, (code, lines, blocks, _) in sources.items():
        source = (scratch / path).read_text()
        positions = dict(marker_calls(source, sorted(lines), "speculative_decoder: stats"))
        for name, _, start, end in functions(code, blocks):
            emitting = [line for pos, line in positions.items() if start < pos < end]
            if emitting:
                reporters.add(name)
            if name == "print_timings":
                request_hooks.append((path, code, lines, start, end))
                for line in emitting:
                    yield f"{path}:{line}"
    for path, code, lines, start, end in request_hooks:
        for name in reporters:
            for call in re.compile(rf"\b{re.escape(name)}\s*\(").finditer(code, start, end):
                line = code.count("\n", 0, call.start()) + 1
                if line in lines:
                    yield f"{path}:{line}"


def candidate_sources(scratch, patch):
    """Follow direct calls to added functions when a caller owns their exception boundary."""
    sources = {}
    methods = []
    for path, additions in added_lines(patch).items():
        code = TOKEN.sub(blank, (scratch / path).read_text())
        lines = set(additions)
        blocks = scopes(code)
        regions = list(recovering_regions(code, blocks))
        sources[path] = code, lines, blocks, regions
        # Restrict propagation to newly defined functions. Stock callers can live outside the patch.
        for name, start, opening, end in functions(code, blocks):
            if code.count("\n", 0, start) + 1 in lines:
                methods.append((name, path, start, opening, end))
    # Overloads, templates, function pointers and external callers require source review.
    pending = []
    for name, path, signature, start, end in methods:
        if sum(other[0] == name for other in methods) != 1:
            continue
        calls = []
        for caller, (code, _, _, _) in sources.items():
            for match in re.finditer(rf"\b{re.escape(name)}\s*\(", code):
                if caller == path and match.start() == signature:
                    continue
                prefix = code[code.rfind("\n", 0, match.start()) + 1:match.start()].strip()
                if (caller.endswith((".h", ".hpp")) and prefix not in {"return", "throw", "co_return"}
                        and re.fullmatch(r"(?:(?:static|virtual|inline)\s+)*[\w:]+[ &*]*", prefix)):
                    continue  # header prototype
                calls.append((caller, match.start()))
        if calls:
            pending.append((path, start, end, calls))

    # Resolve a chain of direct calls independently of file or definition order.
    while pending:
        unresolved = []
        for path, start, end, calls in pending:
            if all(any(a < offset < b for a, b in sources[caller][3]) for caller, offset in calls):
                sources[path][3].append((start, end))
            else:
                unresolved.append((path, start, end, calls))
        if len(unresolved) == len(pending):
            break
        pending = unresolved
    return sources


def check_safety(scratch, patch, record):
    findings = {key: [] for key in RULES}
    sources = candidate_sources(scratch, patch)
    findings["stats_lifetime"].extend(request_summaries(scratch, sources))
    containers = {match[1] for code, _, _, _ in sources.values() for match in CONTAINER.finditer(code)}
    for path, (code, lines, blocks, recovery) in sources.items():
        def flag(rule, match):
            line = code.count("\n", 0, match.start()) + 1
            if line in lines:
                findings[rule].append(f"{path}:{line}")

        def protected(offset):
            return any(start < offset < end for start, end in recovery)

        for match in unchecked_null_allocations(code, blocks):
            flag("allocation_result", match)
        for match in GROWTH.finditer(code):
            if (not match["owner"] or match["owner"] in containers) and not protected(match.start()):
                flag("allocation_boundary", match)

    for rule, locations in findings.items():
        detail = ", ".join(dict.fromkeys(locations))
        record(rule, "fail" if locations else "pass", f"{RULES[rule]} {detail}".rstrip())
