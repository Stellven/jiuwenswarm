"""Source checks for the candidate overlay. Inspect added operations in their full C++ scope."""
import re

from helpers.verify_gate import TOKEN, added_lines, blank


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


def backend_budget(code, blocks):
    """Trace the free output into local arithmetic; allow a diagnostic-only query."""
    for query in re.finditer(r"\bggml_backend_dev_memory\s*\([^;]*?,\s*&\s*(\w+)\s*,[^;]+;", code):
        # Find the enclosing function rather than stopping at an if around the query.
        limit, function = len(code), ""
        for start, end in sorted(blocks.items(), reverse=True):
            if start < query.start() < end:
                signature = re.search(r"\b(\w+)\s*\([^;{}]*\)\s*(?:const\s*)?(?:noexcept\s*)?$",
                                      code[max(0, start - 512):start])
                if signature and signature[1] not in {"if", "for", "while", "switch", "catch"}:
                    limit, function = end, signature[1]
                    break
        names = {query[1]}
        admission = re.compile(r"budget|capacity|grant|admi[st]", re.I)
        for stmt in re.compile(r"[^;{}]+;").finditer(code, query.end(), limit):
            value = stmt[0]
            if admission.search(function) and re.search(r"\breturn\b", value):
                if names.intersection(re.findall(r"\w+", value)):
                    yield query
                    break
            assign = re.search(r"\b(\w+)\s*=(?!=)\s*(.+)", value, re.S)
            if assign:
                if names.intersection(re.findall(r"\b\w+\b", assign[2])):
                    names.add(assign[1])
                    if admission.search(value):
                        yield query
                        break
                else:
                    names.discard(assign[1])



def late_budget_guards(code, blocks):
    """A requested size is knowable before acquisition. A post-create actual-size check is valid."""
    allocation = re.compile(
        r"\b(?:malloc|ggml_backend_alloc_buffer)\s*\(\s*(?:\w+\s*,\s*)?(\w+)\s*\)|"
        r"\bnew\s+[\w:]+\s*\[\s*(\w+)\s*\]")
    budget = r"(?:[\w.>\-]*)(?:budget|grant|capacity|remaining|available|limit)\w*"
    for match in allocation.finditer(code):
        size = re.escape(match[1] or match[2])
        comparison = rf"\bif\s*\(\s*(?:{size}\s*>\s*{budget}|{budget}\s*<\s*{size})\s*\)"
        enclosing = [a for a, b in blocks.items() if a < match.start() < b]
        if not enclosing:
            continue
        start = max(enclosing)
        before = code[start:match.start()]
        after = code[match.end():blocks[start]]
        if re.search(comparison, after, re.I) and not re.search(comparison, before, re.I):
            yield match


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
    'allocation_result': 'Check a nullable feature allocation before consuming it; preserve stock on failure.',
    'allocation_boundary': 'Enclose feature allocation in a recovery boundary and resume stock with an inactive reason.',
    'budget_before_allocation': 'Compare the requested bytes to the grant before acquiring storage.',
    'host_capacity': 'Use MemAvailable and cgroup headroom or a net grant from that account.',
    'all_candidates': 'Search every eligible divisor until a measured fit.',
    'measure_result': 'Check each measure-only graph result before consuming the sizes.',
    'reservation_history': 'Record completed allocations across active to inactive transitions.',
}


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
        for definition in re.finditer(r"\b(\w+)\s*\((?:[^();{}]|\([^();{}]*\))*\)\s*(?:const\s*)?(?:noexcept\s*)?\{", code):
            name = definition[1]
            if name in {"if", "while", "for", "switch", "catch"}:
                continue
            if code.count("\n", 0, definition.start()) + 1 in lines:
                opening = definition.end() - 1
                if opening in blocks:
                    methods.append((name, path, definition.start(), opening, blocks[opening]))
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
    containers = {match[1] for code, _, _, _ in sources.values() for match in CONTAINER.finditer(code)}
    for path, (code, lines, blocks, recovery) in sources.items():
        def flag(rule, match):
            line = code.count("\n", 0, match.start()) + 1
            if line in lines:
                findings[rule].append(f"{path}:{line}")

        def protected(offset):
            return any(start < offset < end for start, end in recovery)

        for match in late_budget_guards(code, blocks):
            flag("budget_before_allocation", match)

        for match in backend_budget(code, blocks):
            flag("host_capacity", match)

        for match in unchecked_null_allocations(code, blocks):
            flag("allocation_result", match)
        for match in GROWTH.finditer(code):
            if (not match["owner"] or match["owner"] in containers) and not protected(match.start()):
                flag("allocation_boundary", match)

        for match in re.finditer(r"\bif\s*\(\s*(?:\+\+)?(\w+)(?:\+\+)?\s*(?:==|>=|>)\s*(?:\d+|\w+)\s*\)\s*\{?\s*break\s*;", code):
            enclosing = [a for a, b in blocks.items() if a < match.start() < b]
            if enclosing:
                start = max(enclosing)
                loop = code[start:blocks[start]]
                if re.search(r"\b(?:measure\w*|graph_reserve)\s*\(", loop):
                    flag("all_candidates", match)
        for match in re.finditer(r"\bgraph_reserve\s*\([^;{}]*?,\s*true\s*,[^;{}]*?\)\s*", code):
            statement = max(code.rfind(ch, 0, match.start()) for ch in ";{}") + 1
            prefix = code[statement:match.start()].strip()
            # A conditional consumes the result. A standalone call or a dead binding does not.
            if (re.search(r"\bif\s*\(\s*!?\s*(?:this->)?$", prefix)
                    or re.search(r"\breturn\s+(?:this->)?$", prefix)):
                continue
            binding = re.search(r"\b(\w+)\s*=\s*(?:this->)?$", prefix)
            if binding:
                end = code.find(";", match.end())
                name = re.escape(binding[1])
                if re.match(rf"\s*if\s*\(\s*(?:!\s*)?{name}\b", code[end+1:]):
                    continue
            flag("measure_result", match)
        for match in re.finditer(r"\bif\s*\([^;{}()]*\b\w+->active\s*\)\s*\{", code):
            if re.search(r"->record\s*\(", code[match.end():blocks.get(match.end()-1, match.end())]):
                flag("reservation_history", match)

    for rule, locations in findings.items():
        detail = ", ".join(dict.fromkeys(locations))
        record(rule, "fail" if locations else "pass", f"{RULES[rule]} {detail}".rstrip())
