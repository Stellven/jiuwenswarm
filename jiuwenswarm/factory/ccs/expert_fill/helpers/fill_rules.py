"""Static gate rules for an expert fill change to llama.cpp. Standard library only.

Input: the parsed patch (patchlib.parse_patch). The rules read the added lines (comments and string contents
kept where a rule needs a literal, e.g. the gate's env name or the router node name). They are heuristics over
source text: each says what it recognized, and a rule that recognizes nothing returns `inconclusive` (runtime
acceptance then decides) instead of guessing a pass.

  allowed_paths         every touched path is in SOURCE-MAP's allowed set
  protected_paths       no kernel (ggml-cpu, ggml-cuda), graph builder (llama-graph), model graph (src/models)
                        or converter edit
  plain_text_edits      no binary, mode or delete patches
  gate_env              the change reads LLAMA_EXPERT_FILL
  gate_default_off      the gate's unset value is off (fails on a recognized default-on form)
  fill_before_matmul    the fill trigger is the router output, not an expert matmul output (an eval callback
                        fires after its node computed, so keying on ffn_moe_{up,gate,down} or MUL_MAT_ID there
                        fills after the matmul already faulted the pages in)
  no_tensor_writes      no write into tensor data or the mapping (tensor_set, memcpy to ->data, PROT_WRITE,
                        MAP_PRIVATE remap, mprotect)
  no_graph_change       no new ggml graph op in the added code (the fill must not change what is computed)
  moe_cache_read_only   src/llama-moe-cache.{h,cpp} only gain const member functions (the is-cached query): no
                        removed or changed line, no new data member or other declaration, and the new bodies
                        make no store, increment, const_cast, bulk write or mutating call
  skip_cached_knob      the change reads LLAMA_EXPERT_FILL_SKIP_CACHED and calls a GPU-cache query (is_cached)
  budget_knob           the change reads LLAMA_EXPERT_FILL_MAX_MIB (the per-ubatch read budget)
  stats_counters        the added code names every stats counter of the contract (STATS_KEYS) as key=
"""
import re

STAGE = "native CC execution"
GATE = "LLAMA_EXPERT_FILL"
ALLOWED = (
    "src/llama-context.cpp", "src/llama-context.h", "src/llama-expert-fill.h", "src/llama-expert-fill.cpp",
    "src/CMakeLists.txt", "src/llama-cparams.h", "src/llama-mmap.cpp", "src/llama-mmap.h",
    "src/llama-model.cpp", "src/llama-model.h", "src/llama-model-loader.cpp", "src/llama-model-loader.h",
    "ggml/include/ggml-backend.h", "ggml/src/ggml-backend.cpp",
    "src/llama-moe-cache.h", "src/llama-moe-cache.cpp",  # an additive const query only (moe_cache_read_only)
)
MOE_CACHE = ("src/llama-moe-cache.h", "src/llama-moe-cache.cpp")
SKIP_CACHED, BUDGET = "LLAMA_EXPERT_FILL_SKIP_CACHED", "LLAMA_EXPERT_FILL_MAX_MIB"
STATS_KEYS = ("calls", "selected", "gpu_cached", "unmapped", "host_resident_bytes", "bytes_read",
              "budget_skipped_bytes", "reads", "read_errors", "fill_us")
CACHE_QUERY = re.compile(r"(?:->|\.)\s*\w*cached\w*\s*\(")
# header of a const member function declaration or definition: ... name(params) const [noexcept] [override]
CONST_FN = re.compile(r"^[\w:<>,*&\s]*?\b[~\w:]+\s*\((?:[^()]|\([^()]*\))*\)\s*const\s*(?:noexcept\s*)?"
                      r"(?:override\s*)?$", re.S)
CACHE_WRITES = [
    (re.compile(r"(?:\]|->\s*\w+|\.\s*\w+|\bthis\b)\s*(?:[-+*/%|&^]|<<|>>)?=(?!=)"), "store to a member or element"),
    (re.compile(r"(?:\+\+|--)\s*\w+\s*(?:\.|->|\[)|(?:\]|->\s*\w+|\.\s*\w+)\s*(?:\+\+|--)"),
     "increment of a member or element"),
    (re.compile(r"\bconst_cast\b|\bmutable\b"), "const_cast or mutable"),
    (re.compile(r"\bstd::(?:fill|copy|swap)\w*\s*\(|\bmem(?:cpy|move|set)\s*\(|\bggml_backend_tensor_(?:set|copy|memset)"),
     "bulk write"),
    (re.compile(r"(?:\.|->)\s*(?:plan|use|move|init|push_back|pop_back|clear|assign|resize|erase|emplace\w*|insert|"
                r"copy\w*|build_\w+)\s*\("), "mutating call"),
]
PROTECTED = ("ggml/src/ggml-cpu/", "ggml/src/ggml-cuda/", "src/models/", "src/llama-graph.cpp", "src/llama-graph.h",
             "gguf-py/", "conversion/", "convert_hf_to_gguf.py", "include/llama.h")
ROUTER_NAMES = ("ffn_moe_topk", "ffn_moe_argsort", "ffn_moe_probs", "ffn_moe_logits", "ffn_moe_weights")
MATMUL_NAME = re.compile(r'"ffn_moe_(?:gate_up|gate|up|down)(?:_scaled|_b)?-?"')
EVAL_HOOK = re.compile(r"\bcb_eval\b|set_eval_callback|ggml_backend_sched_eval_callback")
BEFORE_HOOK = re.compile(r"set_cpu_callback|before[_ ]node|pre[_-]?compute")
WRITES = [
    (re.compile(r"\bggml_backend_tensor_(?:set|memset|copy)\w*\s*\("), "ggml_backend_tensor_set/memset/copy"),
    (re.compile(r"\b(?:memcpy|memmove|memset|pread|read)\s*\(\s*\(?[^,;]*->data\b"), "copy into ->data"),
    (re.compile(r"->data\s*\)?\s*(?:\[[^\]]*\])?\s*(?:\+\s*[^;=]+)?\)?\s*\[[^\]]*\]\s*=[^=]"), "store through ->data"),
    (re.compile(r"\bPROT_WRITE\b"), "PROT_WRITE"),
    (re.compile(r"\bMAP_PRIVATE\b"), "MAP_PRIVATE remap"),
    (re.compile(r"\bmprotect\s*\("), "mprotect"),
]
GRAPH_OPS = re.compile(r"\bggml_(?:mul_mat\w*|mul|add\w*|sub|div|scale\w*|cpy|set_\w+|get_rows\w*|cont\w*|"
                       r"reshape\w*|view_\d+d|permute|transpose|map_custom\w*|custom_\w+|soft_max\w*|argsort\w*|"
                       r"top_k|concat|repeat\w*|build_forward_expand)\s*\(")


def check(name, status, detail, stage=STAGE):
    return {"name": name, "status": status, "stage": stage, "detail": detail}


def strip_comments(text):
    """Blank // and /* */ comments; keep string literals (rules read env and node names)."""
    pattern = r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|/\*.*?\*/|//[^\n]*'''
    return re.sub(pattern, lambda m: m.group(0) if m.group(0)[0] in "\"'" else re.sub(r"[^\n]", " ", m.group(0)),
                  text, flags=re.DOTALL)


def added_code(patch_files):
    """{path: comment-stripped text of the added lines}."""
    out = {}
    for fp in patch_files:
        lines = [body for h in fp["hunks"] for tag, body in h["lines"] if tag == "+"]
        if fp["new"]:
            out[fp["new"]] = strip_comments("\n".join(lines))
    return out


def gate_default(code):
    """('off'|'on'|None, evidence) for the LLAMA_EXPERT_FILL gate in the added code."""
    on, off = [], []
    lit = re.escape(f'"{GATE}"')
    # The fallback of an environment parser is distinct from the expected value of a comparison.
    for m in re.finditer(rf"\b(?:env_long|env_uint|env_number|env_flag)\s*\(\s*{lit}\s*,\s*"
                         r"(0[lLuU]*|1[lLuU]*|false|true)\s*[,)]", code):
        (off if m.group(1).lower().rstrip("lu") in ("0", "false") else on).append(m.group(0))

    # Require the comparator's definition to prove that an absent variable compares false.
    for m in re.finditer(
            r"\bbool\s+(\w+)\s*\(\s*const\s+char\s*\*\s*(\w+)\s*,\s*const\s+char\s*\*\s*(\w+)\s*\)\s*\{"
            r"\s*const\s+char\s*\*\s*(\w+)\s*=\s*(?:std::)?getenv\s*\(\s*\2\s*\)\s*;"
            r"\s*return\s+\4\s*&&\s*(?:std::)?strcmp\s*\(\s*\4\s*,\s*\3\s*\)\s*==\s*0\s*;\s*\}", code):
        call = rf"\b{re.escape(m.group(1))}\s*\(\s*{lit}\s*,\s*\"1\"\s*\)"
        guard = rf"if\s*\(\s*!\s*{call}\s*\)\s*\{{?\s*return\s+(?:nullptr|false|0)\s*;"
        guarded_init = (rf"if\s*\(\s*{call}\s*\)\s*\{{(?:[^{{}}]|\{{[^{{}}]*\}})*\}}"
                        r"\s*(?:#endif[^\n]*\n\s*)?return\s+(?:nullptr|false|0)\s*;")
        off += [hit.group(0) for hit in re.finditer(rf"{guard}|{guarded_init}", code)]
    # const char * X = getenv("LLAMA_EXPERT_FILL") and how X's absence is read
    for m in re.finditer(rf"(\w+)\s*=\s*(?:std::)?getenv\s*\(\s*{lit}\s*\)", code):
        x = re.escape(m.group(1))
        absent = rf"(?:!\s*{x}\b|\b{x}\s*==\s*(?:nullptr|NULL|0)\b)"
        reject = (rf"if\s*\(\s*{absent}(?:\s*\|\|[^\n;{{]+)?\s*\)\s*\{{?\s*"
                  r"return\s+(?:nullptr|false|0)\s*;")
        off += [n.group(0) for n in re.finditer(reject, code)]
        other = re.sub(reject, "", code)
        for p in (rf"!\s*{x}\s*\|\|", rf"\b{x}\s*==\s*(?:nullptr|NULL|0)\s*\|\|", rf"\b{x}\s*\?[^:;]*:\s*(?:true|1)\b"):
            on += [n.group(0) for n in re.finditer(p, other)]
        for p in (rf"\b{x}\s*&&", rf"\b{x}\s*!=\s*(?:nullptr|NULL|0)\s*&&", rf"\b{x}\s*\?[^:;]*:\s*(?:false|0)\b",
                  rf"if\s*\(\s*{x}\s*\)", rf"if\s*\(\s*!\s*{x}\s*\)\s*(?:\{{\s*)?return\b"):
            off += [n.group(0) for n in re.finditer(p, code)]
    # inline getenv("LLAMA_EXPERT_FILL") in an expression
    on += [m.group(0) for m in re.finditer(rf"!\s*(?:std::)?getenv\s*\(\s*{lit}\s*\)\s*\|\|", code)]
    off += [m.group(0) for m in re.finditer(rf"(?:std::)?getenv\s*\(\s*{lit}\s*\)\s*&&", code)]
    if on:
        return "on", on[:3]
    if off:
        return "off", off[:3]
    return None, []


def _items(text):
    """Top-level items of a code block: (header, body) for a definition, (header, None) for a declaration."""
    items, i, n = [], 0, len(text)
    while i < n:
        while i < n and (text[i].isspace() or text[i] == ";"):
            i += 1
        if i >= n:
            break
        j, depth = i, 0
        while j < n and not (depth == 0 and text[j] in "{;"):
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            j += 1
        header = text[i:j].strip()
        if j >= n or text[j] == ";":
            items.append((header, None))
            i = j + 1
            continue
        k, depth = j, 0
        while k < n:
            depth += {"{": 1, "}": -1}.get(text[k], 0)
            k += 1
            if depth == 0:
                break
        items.append((header, text[j:k]))
        i = k
    return items


def cache_query_problems(patch_files):
    """Why an edit of llama_moe_cache is not an additive read-only query ([] when it is, or when untouched)."""
    problems = []
    for fp in patch_files:
        path = fp["new"] or fp["old"]
        if path not in MOE_CACHE:
            continue
        if fp["deleted"] or fp["new_file"]:
            problems.append(f"{path}: created or deleted (only additions to the stock file are allowed)")
            continue
        for h in fp["hunks"]:
            removed = [body.strip() for tag, body in h["lines"] if tag == "-"]
            if removed:
                problems.append(f"{path}: changes existing lines {removed[:2]}")
            blocks, cur = [], []
            for tag, body in h["lines"]:
                if tag == "+":
                    cur.append(body)
                elif cur:
                    blocks.append(cur)
                    cur = []
            if cur:
                blocks.append(cur)
            for block in blocks:
                code = strip_comments("\n".join(ln for ln in block if not ln.lstrip().startswith("#include")))
                code = re.sub(r'"(?:\\.|[^"\\])*"', '""', code)
                for header, body in _items(code):
                    name = " ".join(header.split())[:90]
                    if not CONST_FN.match(header):
                        problems.append(f"{path}: adds {name!r}, not a const member function")
                        continue
                    hits = sorted({label for rx, label in CACHE_WRITES if body and rx.search(body)})
                    if hits:
                        problems.append(f"{path}: {name!r} writes: {hits}")
    return problems


def default_on_opt_out(code):
    """Recognize an absent value enabling fill and an exact "0" disabling it."""
    for read in re.finditer(rf'\b(\w+)\s*=\s*(?:std::)?getenv\s*\(\s*"{GATE}"\s*\)\s*;', code):
        value = re.escape(read[1])
        absent = rf"(?:!\s*{value}\b|{value}\s*==\s*nullptr)"
        compare = rf'(?:std::)?strcmp\s*\(\s*{value}\s*,\s*"0"\s*\)\s*!=\s*0'
        match = re.match(rf"\s*(?:(?:static\s+)?(?:const\s+)?bool\s+\w+\s*=|return)\s*"
                         rf"{absent}\s*\|\|\s*{compare}\s*;", code[read.end():])
        if match:
            return match[0].strip()
    return None


def fill_checks(patch_files, stage=STAGE, *, activation_policy="default_off"):
    out = []
    paths = sorted({p for fp in patch_files for p in (fp["old"], fp["new"]) if p})
    outside = [p for p in paths if p not in ALLOWED]
    out.append(check("allowed_paths", "fail" if outside else "pass",
                     f"outside the SOURCE-MAP allowed set: {outside}" if outside else f"touches {paths}", stage))
    protected = [p for p in paths if p.startswith(PROTECTED)]
    out.append(check("protected_paths", "fail" if protected else "pass",
                     f"edits protected files: {protected}" if protected else
                     "no kernel, graph builder, model graph or converter edits", stage))
    odd = [fp["new"] or fp["old"] for fp in patch_files if fp["binary"] or fp["mode_change"] or fp["deleted"]]
    out.append(check("plain_text_edits", "fail" if odd else "pass", odd or "text edits only", stage))

    code = added_code(patch_files)
    allcode = "\n".join(code.values())
    out.append(check("gate_env", "pass" if f'"{GATE}"' in allcode else "fail",
                     f'reads "{GATE}"' if f'"{GATE}"' in allcode else f'the change never reads "{GATE}": no off switch',
                     stage))
    if activation_policy == "default_on":
        opt_out = default_on_opt_out(allcode)
        out.append(check("gate_default_on", "pass" if opt_out else "fail",
                         opt_out or f'expected unset {GATE} to enable fill and literal "0" to disable it', stage))
    else:
        state, evidence = gate_default(allcode)
        out.append(check("gate_default_off", {"off": "pass", "on": "fail", None: "inconclusive"}[state],
                         {"off": f"unset reads as off: {evidence}",
                          "on": f"unset (or absent) {GATE} turns the fill on: {evidence}",
                          None: f"no recognized {GATE} parse; runtime acceptance (no marker without the gate) decides"}[state],
                         stage))

    after = sorted({m.group(0) for m in MATMUL_NAME.finditer(allcode)})
    eval_hook = bool(EVAL_HOOK.search(allcode))
    if eval_hook and "GGML_OP_MUL_MAT_ID" in allcode and not BEFORE_HOOK.search(allcode):
        after.append("GGML_OP_MUL_MAT_ID in an eval callback")
    router = sorted({n for n in ROUTER_NAMES if f'"{n}' in allcode})
    if after:
        out.append(check("fill_before_matmul", "fail", f"the fill is keyed on an expert matmul node {after}: an eval "
                         "callback runs after its node computed, so the matmul has already faulted the pages in",
                         stage))
    elif router or BEFORE_HOOK.search(allcode):
        out.append(check("fill_before_matmul", "pass", f"keyed on the router output {router}" if router else
                         "a before-node scheduler hook", stage))
    else:
        out.append(check("fill_before_matmul", "inconclusive", "no recognized trigger (router node name or "
                         "before-node hook); runtime acceptance decides", stage))

    writes = sorted({f"{p}: {label}" for p, text in code.items() for rx, label in WRITES if rx.search(text)})
    out.append(check("no_tensor_writes", "fail" if writes else "pass",
                     f"writes tensor data or the mapping: {writes}" if writes else
                     "no tensor_set, no store through ->data, no writable or private remap", stage))
    ops = sorted({f"{p}: {m.group(0).rstrip('( ')}" for p, text in code.items() for m in GRAPH_OPS.finditer(text)})
    out.append(check("no_graph_change", "fail" if ops else "pass",
                     f"adds graph ops (changes what is computed): {ops}" if ops else "no new ggml graph op", stage))

    touched = [p for p in paths if p in MOE_CACHE]
    problems = cache_query_problems(patch_files)
    out.append(check("moe_cache_read_only", "fail" if problems else "pass", problems or
                     (f"{touched}: only const member functions added (a read-only query)" if touched else
                      "llama_moe_cache not touched"), stage))

    knob = f'"{SKIP_CACHED}"' in allcode
    callers = "\n".join(text for p, text in code.items() if p not in MOE_CACHE)  # the fill side, not the cache
    query = sorted({re.sub(r"\s+", "", m.group(0)) for m in CACHE_QUERY.finditer(callers)})
    if not knob:
        out.append(check("skip_cached_knob", "fail", f'the change never reads "{SKIP_CACHED}": GPU MoE cache hits are '
                         "read from the mapping again (the v1 result)", stage))
    elif query:
        out.append(check("skip_cached_knob", "pass", f'reads "{SKIP_CACHED}" and queries the cache: {query[:3]}', stage))
    else:
        out.append(check("skip_cached_knob", "inconclusive", f'reads "{SKIP_CACHED}" but no recognized cache query '
                         "(->is_cached(...)); the runtime stage decides", stage))
    budget = f'"{BUDGET}"' in allcode
    out.append(check("budget_knob", "pass" if budget else "fail", f'reads "{BUDGET}"' if budget else
                     f'the change never reads "{BUDGET}": no per-ubatch read budget', stage))
    missing = [k for k in STATS_KEYS if not re.search(rf"\b{k}=", allcode)]
    out.append(check("stats_counters", "fail" if missing else "pass",
                     f"the stats line does not name {missing}" if missing else f"names {list(STATS_KEYS)}", stage))
    return out
