"""Check added integration code against the capsule's failure and admission rules."""
from bisect import bisect_right
from functools import cached_property
import re

from helpers.verify_gate import TOKEN, added_lines, blank


# Keep offsets into the postimage. Comments and string contents cannot satisfy a rule.
class Source:
    def __init__(self, path, text, changed):
        self.path = path
        self.code = TOKEN.sub(blank, text)
        self.starts = [0, *(m.end() for m in re.finditer("\n", text))]
        self.changed = set(changed)
        self.blocks = {}
        stack = []
        for m in re.finditer(r"[{}]", self.code):
            if m[0] == "{":
                stack.append(m.start())
            elif stack:
                self.blocks[stack.pop()] = m.start()

    def number(self, pos):
        return bisect_right(self.starts, pos)

    def matches(self, pattern):
        for m in re.finditer(pattern, self.code):
            if any(n in self.changed for n in range(self.number(m.start()), self.number(m.end()) + 1)):
                yield m

    def regions(self, opening):
        for m in re.finditer(opening + r"\s*\{", self.code):
            start = m.end() - 1
            if start in self.blocks:
                yield start, self.blocks[start]

    @cached_property
    def functions(self):
        # Locate ordinary function bodies on this lineage. Exclude control blocks.
        functions = []
        declaration = r"\b(~?\w+)\s*\([^;{}()]*\)\s*(?:(?:const|override|noexcept|final)\s*)*\{"
        for match in re.finditer(declaration, self.code):
            if match[1] in {"if", "while", "for", "switch", "catch"}:
                continue
            begin = match.end() - 1
            if begin in self.blocks:
                functions.append((begin, self.blocks[begin], match[1]))
        return functions

    def function_at(self, pos):
        return next((name for begin, end, name in reversed(self.functions)
                     if begin < pos < end), None)

    def protected(self, pos):
        for start, end in self.regions(r"\btry"):
            if not start < pos < end:
                continue
            if self.has_recovery_handler(end):
                return True
        return False

    def has_recovery_handler(self, end):
        while m := re.match(r"\s*catch\s*\(([^)]*)\)\s*\{", self.code[end + 1:]):
            begin = end + m.end()
            end = self.blocks.get(begin)
            if end is None:
                return False
            body = self.code[begin + 1:end]
            if re.search(r"\.\.\.|\b(?:bad_alloc|exception)\b", m[1]) and (
                re.search(r"\b(?:return|continue|break|reset|clear|failed|inactive|disable\w*)\b|\b\w+_LOG_\w+|\bLOG_\w+", body)
                and not re.search(r"\b(?:throw|abort|terminate)\b", body)
            ):
                return True
        return False


GROWTH = (r"\bnew\s+(?!\()\w+|\b(?:std::)?make_(?:unique|shared)\s*<|"
          r"\.(?:clone|resize|reserve|push_back|emplace(?:_back)?|insert)\s*\(|"
          r"\bstd::vector\s*<[^;{}]+?>\s+\w+\s*\([^;{}]+\)")


def protected_by_caller(src, pos, sources, visited):
    """Follow direct calls in the diff. A sibling catch or an unrelated helper is insufficient."""
    if src.protected(pos):
        return True
    name = src.function_at(pos)
    if not name or name in visited:
        return False
    call = rf"(?<![\w~]){re.escape(name)}\s*\("
    callers = [(caller, match.start()) for caller in sources for match in caller.matches(call)
               if caller.function_at(match.start())]
    return bool(callers) and all(protected_by_caller(caller, offset, sources, visited | {name})
                                 for caller, offset in callers)


NULL_ALLOCATION = (
    r"\b(?:malloc|calloc|realloc|ggml_backend_(?:buft_)?alloc_buffer(?:_n)?|"
    r"ggml_backend_alloc_ctx_tensors(?:_from_buft)?)\s*\(|\bnew\s*\(\s*std::nothrow\s*\)"
)


def handles_null(src, pos):
    """Check a stored allocation result up to its first use, within its lexical scope."""
    prefix = src.code[src.code.rfind(";", 0, pos) + 1:pos]
    cast = r"(?:(?:static_cast|reinterpret_cast)\s*<[^;<>]+>\s*\(|\([^()]+\))?"
    dest = re.search(rf"\b(\w+)\s*=\s*{cast}\s*$", prefix)
    if not dest:
        return False
    var = re.escape(dest[1])
    end = min((b for a, b in src.blocks.items() if a < pos < b), default=len(src.code))
    tail = src.code[src.code.find(";", pos) + 1:end]
    first_use = re.search(rf"\b{var}\b", tail)
    if not first_use:
        return False
    condition = re.search(rf"\bif\s*\(\s*(!\s*{var}|{var}\s*==\s*(?:nullptr|NULL|0)|"
                          rf"(?:nullptr|NULL|0)\s*==\s*{var}|{var}(?:\s*!=\s*(?:nullptr|NULL|0))?)\s*\)", tail)
    if not condition or not condition.start() <= first_use.start() < condition.end():
        return False
    branch = tail[condition.end():].lstrip()
    if branch.startswith("{"):
        start = end - len(branch)
        close = src.blocks.get(start)
        if close is None:
            return False
        body, after = src.code[start + 1:close], src.code[close + 1:end]
    else:
        body, _, after = branch.partition(";")
    # A logged warning followed by unconditional access still dereferences null.
    unsafe_use = rf"(?:\b{var}\s*(?:->|\[)|\*\s*{var}\b)"
    if re.search(unsafe_use, after):
        null_branch = condition[1].startswith("!") or "==" in condition[1]
        return null_branch and bool(re.search(r"\b(?:return|continue|break)\b", body))
    return True


def inspect_patch(scratch, checkout, patch, new_paths, record):
    findings = {key: [] for key in RULES}
    sources = [Source(path, (scratch / path).read_text(encoding="utf-8"), changed)
               for path, changed in added_lines(patch).items()]
    # Associate teardown calls with the functions that actually log this
    # component's stats. Accept a snapshot gated by the final owner's retirement.
    reporters = set()
    for src in sources:
        text = (scratch / src.path).read_text(encoding="utf-8")
        for token in TOKEN.finditer(text):
            if token[0].startswith('"quantized_matmul_kernel: stats'):
                reporters.add(src.function_at(token.start()))
    per_backend_report = False
    for src in sources:
        for begin, end, name in src.functions:
            if "backend" not in name or not name.endswith("_free"):
                continue
            body = src.code[begin + 1:end]
            # An unconditional direct call before any guard is unambiguous.
            call = re.match(r"\s*(?:[\w:]+::)?(\w+)\s*\(\s*\)\s*;", body)
            if call and call[1] in reporters:
                per_backend_report = True
    for src in sources:
        path = src.path

        def fault(rule, pos):
            findings[rule].append(f"{path}:{src.number(pos)} — {RULES[rule]}")

        for m in src.matches(GROWTH):
            if not protected_by_caller(src, m.start(), sources, set()):
                fault("allocation_fallback", m.start())
        for m in src.matches(NULL_ALLOCATION):
            if not handles_null(src, m.start()):
                fault("allocation_fallback", m.start())
        domain_checks(src, fault, per_backend_report)
    for key, hits in findings.items():
        record(key, "fail" if hits else "pass", sorted(set(hits)) or f"No added instance detected. {RULES[key]}")


RULES = {
    "allocation_fallback": "Guard throwing allocations with a recovery handler and handle null allocation results before use.",
    "counter_lifetime": "Process-wide counters require one final report after all backend users retire.",
}


def domain_checks(src, fault, per_backend_report):
    # A process singleton snapshot printed by a per-backend destructor is cumulative.
    for m in src.matches(r"\bstatic\s+(\w+)\s+\w+\s*;"):
        definitions = src.regions(rf"\bstruct\s+{re.escape(m[1])}")
        if per_backend_report and any("std::atomic" in src.code[a:b] for a, b in definitions):
            fault("counter_lifetime", m.start())
