"""Model-check a planned task graph against the factory's execution model with TLC.

``tla/TaskGraphExec.tla`` states how the factory executes any task graph. For one
graph this module writes the constants (a ``Plan`` module plus TLC configurations),
runs TLC twice and turns any counterexample into one plain sentence:

* safety run (``Cooperative = FALSE``, nodes may fail any attempt): every invariant
  holds in every reachable state and a run halts only delivered or failed
  (``NoStuck``). With ``Termination`` (every step lowers a progress measure, a property
  of the model proven once in tests/factory/test_tla_check.py, not per plan), every
  execution ends delivered or with a reported failure;
* delivery run (``Cooperative = TRUE``, a node's last allowed attempt succeeds):
  additionally every execution halts delivered (``HaltsDelivered``).

Both are safety checks (invariants and one action property), so TLC explores them
with all workers and no liveness tableau.

The execution parameters (how many nodes run at once, attempts per node, which
resources a node holds) are the execution contract handed downstream with the graph;
the proof holds for a scheduler that keeps them.

TLC needs Java 11+ and ``tla2tools.jar`` (FACTORY_TLA2TOOLS, or
third_party/tlaplus/tla2tools.jar in the repository). Without them nothing is proven,
so callers refuse the graph.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import uuid
import threading
import time

SPEC = Path(__file__).with_name('tla') / 'TaskGraphExec.tla'
REPO = Path(__file__).resolve().parents[2]
DEFAULT_JAR = REPO / 'third_party' / 'tlaplus' / 'tla2tools.jar'
MAX_PARALLEL = int(os.environ.get('FACTORY_PLANNER_MAX_PARALLEL', '4'))
ATTEMPTS = int(os.environ.get('FACTORY_PLANNER_ATTEMPTS', '2'))
TIMEOUT_S = int(os.environ.get('FACTORY_TLC_TIMEOUT_S', '300'))

_TLC_SUCCESS = 'Model checking completed. No error has been found.'
_PROBE_TIMEOUT_S = 5

INVARIANTS = ('TypeOK', 'DependencyOrder', 'ExclusiveResources', 'ParallelBound', 'AttemptBound',
              'NoStuck', 'DeliveredMeansAllDone')
RUNS = (('safety', False, INVARIANTS), ('delivery', True, INVARIANTS + ('HaltsDelivered',)))
MEANING = {
    'TypeOK': 'the execution reached a malformed state',
    'DependencyOrder': 'a step ran before one of its predecessors was done',
    'ExclusiveResources': 'two steps held the same resource at once',
    'ParallelBound': 'more steps ran at once than the scheduler allows',
    'AttemptBound': 'a step was attempted more often than its limit',
    'NoStuck': 'the run can get stuck: nothing is delivered, nothing has failed, and no step can start',
    'DeliveredMeansAllDone': 'all deliver steps finished while another step was not done',
    'Termination': 'a step does not make progress, so an execution may never end',
    'HaltsDelivered': 'even when every step\'s last allowed attempt succeeds, the run can end without delivering',
}


class TlaUnavailable(RuntimeError):
    """TLC cannot run here: no Java or no tla2tools.jar."""


def _java(env):
    return env.get('FACTORY_JAVA') or shutil.which('java', path=env.get('PATH', os.defpath))


def _jar(env):
    return Path(env.get('FACTORY_TLA2TOOLS') or DEFAULT_JAR).expanduser()


def tools():
    """(java, jar) or raise TlaUnavailable."""
    jar = _jar(os.environ)
    java = _java(os.environ)
    if not java:
        raise TlaUnavailable('Java 11+ is required to run TLC (set FACTORY_JAVA or put java on PATH)')
    if not jar.is_file():
        raise TlaUnavailable(f'tla2tools.jar not found at {jar} (set FACTORY_TLA2TOOLS)')
    return java, jar


class PlannerRuntimeError(ValueError):
    """A launch rejection with a fixed public remedy. Never forward JVM diagnostics."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _tlc_command(java, jar, directory, cfg_name, module, *, workers, tmpdir=None):
    cmd = [java, '-Xmx4g', '-XX:+UseParallelGC']
    if tmpdir is not None:
        cmd.append(f'-Djava.io.tmpdir={tmpdir}')
    cmd.extend(['-cp', str(jar), 'tlc2.TLC', '-nowarning',
                '-workers', str(workers), '-cleanup',
                '-metadir', str(directory / ('states-' + cfg_name)), '-config', cfg_name + '.cfg', module])
    return cmd


def _tlc_child_env(tmpdir: Path) -> dict[str, str]:
    """Return a child env with isolated temp dir so concurrent TLC JVMs never race extracting TLC.tla."""
    env = os.environ.copy()
    tmp_s = str(tmpdir)
    env['TMPDIR'] = tmp_s
    env['TEMP'] = tmp_s
    env['TMP'] = tmp_s
    jto = env.get('JAVA_TOOL_OPTIONS')
    if jto:
        try:
            kept = [tok for tok in shlex.split(jto) if not tok.startswith('-Djava.io.tmpdir=')]
            if kept:
                env['JAVA_TOOL_OPTIONS'] = ' '.join(shlex.quote(tok) for tok in kept)
            else:
                env.pop('JAVA_TOOL_OPTIONS', None)
        except ValueError:
            # Fallback if JAVA_TOOL_OPTIONS has unbalanced quotes; CLI -Djava.io.tmpdir still overrides.
            pass
    return env


def _check_java(java, **options):
    error = PlannerRuntimeError(
        'planner_java_unavailable', 'Set FACTORY_JAVA to a working Java 11+ executable or put Java 11+ on PATH.')
    if not java:
        raise error
    try:
        version = subprocess.run([java, '-XshowSettings:properties', '-version'], **options)
    except (OSError, subprocess.SubprocessError):
        raise error from None
    major = re.search(rb'(?m)^\s*java\.specification\.version\s*=\s*([0-9]{1,3})\s*$', version.stderr + version.stdout)
    if not major or int(major[1]) < 11:
        raise error


def preflight(env):
    """Qualify the managed worker in a fresh proof directory. Planner still proves each real graph."""
    error = PlannerRuntimeError(
        'planner_tlc_unavailable', 'Set FACTORY_TLA2TOOLS to the full path of a working tla2tools.jar '
        'and check that the worker can write temporary files.')
    try:
        with tempfile.TemporaryDirectory(prefix='factory-tlc-') as scratch:
            directory = Path(scratch)
            options = dict(cwd=directory, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=_PROBE_TIMEOUT_S, check=True)
            java = _java(env)
            _check_java(java, **options)
            jar = _jar(env)
            # Planner changes to the proof directory before starting TLC.
            if not jar.is_absolute() or not jar.is_file():
                raise error
            (directory / 'Probe.tla').write_text(
                "---- MODULE Probe ----\nVARIABLE x\nInit == x = TRUE\nNext == x' = x\n====\n", encoding='utf-8')
            (directory / 'Probe.cfg').write_text('INIT Init\nNEXT Next\n', encoding='utf-8')
            command = _tlc_command(java, jar, directory, 'Probe', 'Probe.tla', workers='1')
            result = subprocess.run(command, **options)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        raise error from None
    if _TLC_SUCCESS.encode() not in result.stdout.splitlines():
        raise error


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def execution_model(document, *, max_parallel=None, attempts=None):
    """The execution contract for one graph: what the scheduler must keep for the proof to hold."""
    max_parallel = MAX_PARALLEL if max_parallel is None else max_parallel
    attempts = ATTEMPTS if attempts is None else attempts
    nodes = document['nodes']
    limits, exclusive = {}, {}
    for node in nodes:
        node_limits = node.get('node_limits') or {}
        # Build attempts are enforced per node by scheduler.charge; other work by this contract.
        limits[node['node_id']] = node_limits['build_attempts'] if node['kind'] == 'build' and 'build_attempts' in node_limits else attempts
        held = set()
        if (node.get('authority_ceiling') or {}).get('workspace') == 'write':
            branch = str(node.get('branch') or '').strip()
            held.add(f'checkout:{branch}' if branch else 'checkout')
        if node['kind'] == 'build':
            held.add('builder')
        exclusive[node['node_id']] = sorted(held)
    delivers = sorted(n['node_id'] for n in nodes if n.get('kind') == 'deliver')
    if not delivers:
        raise ValueError('TaskGraph has no deliver node')
    return dict(max_parallel=max_parallel, default_attempts=attempts, limits=limits, exclusive=exclusive,
                deliver=delivers[0], delivers=delivers,
                preds={n['node_id']: sorted(n.get('predecessors', [])) for n in nodes})


def _tla_str(value):
    from .tla_graph import _tla_escape
    return f'"{_tla_escape(str(value))}"'


def _set(values):
    return '{' + ', '.join(_tla_str(v) for v in values) + '}'


def _function(mapping, render):
    return '(' + ' @@ '.join(f'{_tla_str(key)} :> {render(value)}' for key, value in mapping.items()) + ')'


def _verify_automorphism_group(model, group):
    """Verify every branch transposition B_0 <-> B_i is an exact automorphism of (Init, Next, invariants)."""
    if len(group) < 2:
        return False
    branch_len = len(group[0])
    if branch_len < 1 or any(len(b) != branch_len for b in group):
        return False
    all_nodes = [n for b in group for n in b]
    if len(set(all_nodes)) != len(all_nodes):
        return False
    preds = {n: set(ps) for n, ps in model['preds'].items()}
    if any(n not in preds for n in all_nodes):
        return False
    delivers = set(model.get('delivers') or ([model['deliver']] if model.get('deliver') else []))
    limits = model['limits']
    excl = {n: set(rs) for n, rs in model['exclusive'].items()}
    res_owners = {}
    for n, rs in excl.items():
        for r in rs:
            res_owners.setdefault(r, set()).add(n)

    group_set = set(all_nodes)
    b0 = group[0]
    b0_set = set(b0)
    # No cross-branch predecessor edges between distinct branches in the group.
    for branch in group:
        bset = set(branch)
        for n in branch:
            if preds[n] & (group_set - bset):
                return False

    def _branch_internal_conflicts(branch):
        bset = set(branch)
        pairs = set()
        for i in range(branch_len):
            for j in range(i + 1, branch_len):
                if any(res_owners[r] <= bset for r in (excl[branch[i]] & excl[branch[j]])):
                    pairs.add((i, j))
        return pairs

    b0_int_conflicts = _branch_internal_conflicts(b0)
    b0_ext_res = [
        {r for r in excl[u] if not (res_owners[r] <= b0_set)}
        for u in b0
    ]

    for bi in group[1:]:
        bi_set = set(bi)
        swap = {}
        for j in range(branch_len):
            swap[b0[j]] = bi[j]
            swap[bi[j]] = b0[j]
        for j in range(branch_len):
            u, v = b0[j], bi[j]
            if limits.get(u) != limits.get(v) or (u in delivers) != (v in delivers):
                return False
            mapped_preds = {swap.get(p, p) for p in preds[u]}
            if mapped_preds != preds[v]:
                return False
            vi_ext_res = {r for r in excl[v] if not (res_owners[r] <= bi_set)}
            if vi_ext_res != b0_ext_res[j]:
                return False
        if _branch_internal_conflicts(bi) != b0_int_conflicts:
            return False
        for w, w_preds in preds.items():
            if w in b0_set or w in bi_set:
                continue
            if {swap.get(p, p) for p in w_preds} != w_preds:
                return False
    return True


def _symmetry_groups(model):
    """Discover maximal verified automorphism groups of isomorphic parallel branches in ``model``."""
    preds = {n: set(ps) for n, ps in model['preds'].items()}
    nodes = sorted(preds)
    if len(nodes) < 2:
        return []
    succs = {n: set() for n in nodes}
    for n, ps in preds.items():
        for p in ps:
            if p in succs:
                succs[p].add(n)
    delivers = set(model.get('delivers') or ([model['deliver']] if model.get('deliver') else []))
    limits = model['limits']
    excl = {n: set(rs) for n, rs in model['exclusive'].items()}

    # Boundary/hub nodes (forks, joins, self-loops) stay fixed; connected chains between them are branch candidates.
    hubs = {n for n in nodes if len(preds[n]) >= 2 or len(succs[n]) >= 2 or n in preds[n]}
    non_hubs = [n for n in nodes if n not in hubs]

    visited = set()
    components = []
    for n in non_hubs:
        if n in visited:
            continue
        comp = []
        stack = [n]
        visited.add(n)
        while stack:
            u = stack.pop()
            comp.append(u)
            for nb in preds[u] | succs[u]:
                if nb not in hubs and nb not in visited:
                    visited.add(nb)
                    stack.append(nb)
        comp_set = set(comp)
        starts = [u for u in comp if not (preds[u] & comp_set)]
        if len(starts) == 1:
            ordered = []
            cur = starts[0]
            seen_c = set()
            while cur is not None and cur not in seen_c:
                ordered.append(cur)
                seen_c.add(cur)
                nxt = [v for v in succs[cur] if v in comp_set]
                cur = nxt[0] if len(nxt) == 1 else None
            if len(ordered) == len(comp):
                components.append(ordered)

    res_owners = {}
    for n, rs in excl.items():
        for r in rs:
            res_owners.setdefault(r, set()).add(n)

    buckets = {}
    for comp in components:
        cset = set(comp)
        idx_map = {u: i for i, u in enumerate(comp)}
        node_sigs = []
        int_conflicts = set()
        for i, u in enumerate(comp):
            ext_p = tuple(sorted(preds[u] - cset))
            int_p = tuple(sorted(idx_map[p] for p in (preds[u] & cset)))
            ext_s = tuple(sorted(succs[u] - cset))
            int_s = tuple(sorted(idx_map[s] for s in (succs[u] & cset)))
            ext_r = tuple(sorted(r for r in excl[u] if not (res_owners[r] <= cset)))
            node_sigs.append((limits.get(u), u in delivers, ext_p, int_p, ext_s, int_s, ext_r))
            for j in range(i + 1, len(comp)):
                if any(res_owners[r] <= cset for r in (excl[u] & excl[comp[j]])):
                    int_conflicts.add((i, j))
        sig = (tuple(node_sigs), tuple(sorted(int_conflicts)))
        buckets.setdefault(sig, []).append(tuple(comp))

    groups = []
    for grp in buckets.values():
        if len(grp) >= 2:
            ordered_grp = sorted(grp)
            if _verify_automorphism_group(model, ordered_grp):
                groups.append(ordered_grp)
    groups.sort()
    return groups


_SYM_REDUCTION_STATE_THRESHOLD = 50_000


def _estimate_group_states(model, groups):
    """Conservative structural estimate of unreduced concurrent branch states for symmetry activation."""
    if not groups:
        return 0
    limits = model['limits']
    excl = {n: set(rs) for n, rs in model['exclusive'].items()}
    max_par = max(1, int(model.get('max_parallel') or 1))
    total_est = 1
    for grp in groups:
        k = len(grp)
        branch = grp[0]
        m = len(branch)
        # Estimate single-branch state count in the unreduced model (each done node keeps att in 1..L).
        per_branch = 1
        for u in branch:
            lim = max(1, int(limits.get(u, 1)))
            per_branch = per_branch * max(1, lim) + (2 * lim + 2)
        # Check if all branches in grp serialize on a shared exclusive resource on their first/only step.
        all_share_first = m == 1 and bool(excl[branch[0]]) and all(excl[b[0]] & excl[branch[0]] for b in grp[1:])
        if all_share_first or max_par == 1:
            # At most one branch active at once: roughly (done/waiting/failed states)^k * (k+1).
            inactive_states = max(2, int(limits.get(branch[0], 1)) + 2)
            grp_est = (inactive_states ** k) * (k + 1)
        else:
            grp_est = per_branch ** k
        total_est *= grp_est
    return total_est


def _symmetry_tla_defs(model, groups):
    """Render sound canonical-sorted SymView (with dead-attempt NormAtt) and short-circuit SymBreak."""
    sym_nodes = {n for grp in groups for branch in grp for n in branch}
    fixed_nodes = sorted(n for n in model['preds'] if n not in sym_nodes)
    max_lim = max((int(v) for v in model['limits'].values()), default=1)
    base = max(2, max_lim + 1)
    radix = 3 * base + 2
    lines = [
        f'SymCode(n) == CASE st[n] = "waiting" -> att[n] [] st[n] = "active" -> {base} + att[n] '
        f'[] st[n] = "done" -> {2 * base} [] OTHER -> {2 * base + 1} + att[n]',
        'SymLt(a, b) == a < b',
    ]
    view_parts = []
    if fixed_nodes:
        view_parts.append(f'[n \\in {_set(fixed_nodes)} |-> SymCode(n)]')
    break_conjuncts = []
    for g_idx, grp in enumerate(groups):
        k = len(grp)
        m = len(grp[0])
        pack_int = m == 1 or (radix ** m <= 2_000_000_000)
        b_names = []
        for b_idx, branch in enumerate(grp, 1):
            bname = f'SymB_{g_idx}_{b_idx}'
            b_names.append(bname)
            if m == 1:
                expr = f'SymCode({_tla_str(branch[0])})'
            elif pack_int:
                terms = []
                mul = 1
                for n in branch:
                    terms.append(f'SymCode({_tla_str(n)})' if mul == 1 else f'{mul} * SymCode({_tla_str(n)})')
                    mul *= radix
                expr = ' + '.join(terms)
            else:
                expr = '<<' + ', '.join(f'SymCode({_tla_str(n)})' for n in branch) + '>>'
            lines.append(f'{bname} == {expr}')
        if pack_int:
            view_parts.append('SortSeq(<<' + ', '.join(b_names) + '>>, SymLt)')
        else:
            lines.append(f'SymList_{g_idx} == <<' + ', '.join(b_names) + '>>')
            lines.append(
                f'SymBag_{g_idx} == LET vals == {{SymList_{g_idx}[i] : i \\in 1..{k}}} '
                f'IN [v \\in vals |-> Cardinality({{i \\in 1..{k} : SymList_{g_idx}[i] = v}})]'
            )
            view_parts.append(f'SymBag_{g_idx}')
        # Short-circuit per-branch symmetry breaking: only branch i whose node changed st'[n] # st[n]
        # checks that no lower-indexed peer j < i shares its pre-step branch state.
        for i in range(1, k):
            branch = grp[i]
            changed = ' \\/ '.join(f"st'[{_tla_str(n)}] # st[{_tla_str(n)}]" for n in branch)
            prev_diff = ' /\\ '.join(f'{b_names[j]} # {b_names[i]}' for j in range(i))
            break_conjuncts.append(f'(({changed}) => ({prev_diff}))')
    lines.append('SymView == <<' + ', '.join(view_parts) + '>>')
    lines.append('SymBreak == ' + ' /\\ '.join(break_conjuncts))
    return '\n'.join(lines)


def plan_module(model, *, symmetry_groups=None):
    """The Plan module: TaskGraphExec plus this graph's constants as definitions."""
    delivers = model.get('delivers') or ([model['deliver']] if model.get('deliver') else [])
    lines = [
        '---- MODULE Plan ----',
        'EXTENDS TaskGraphExec, TLC',
        f'PlanNodes == {_set(model["preds"])}',
        f'PlanPreds == {_function(model["preds"], _set)}',
        f'PlanDelivers == {_set(delivers)}',
        f'PlanLimit == {_function(model["limits"], str)}',
        f'PlanExclusive == {_function(model["exclusive"], _set)}',
    ]
    if symmetry_groups:
        lines.append(_symmetry_tla_defs(model, symmetry_groups))
    lines.extend(['====', ''])
    return '\n'.join(lines)


def standalone_config(cooperative, invariants=INVARIANTS, properties=(), *, use_symmetry=False):
    lines = ['SPECIFICATION Spec', 'CONSTANTS',
             f'    Cooperative = {"TRUE" if cooperative else "FALSE"}',
             'INVARIANTS', *('    ' + name for name in invariants),
             *(['PROPERTIES', *('    ' + name for name in properties)] if properties else [])]
    if use_symmetry and not properties:
        lines.extend(['VIEW SymView', 'ACTION_CONSTRAINT SymBreak'])
    lines.append('')
    return '\n'.join(lines)


def config(model, cooperative, invariants=INVARIANTS, properties=(), *, use_symmetry=False):
    lines = ['SPECIFICATION Spec', 'CONSTANTS',
             '    Nodes <- PlanNodes', '    Preds <- PlanPreds', '    Delivers <- PlanDelivers',
             '    Limit <- PlanLimit', '    Exclusive <- PlanExclusive',
             f'    MaxParallel = {model["max_parallel"]}', f'    Cooperative = {"TRUE" if cooperative else "FALSE"}',
             'INVARIANTS', *('    ' + name for name in invariants),
             *(['PROPERTIES', *('    ' + name for name in properties)] if properties else [])]
    if use_symmetry and not properties:
        lines.extend(['VIEW SymView', 'ACTION_CONSTRAINT SymBreak'])
    lines.append('')
    return '\n'.join(lines)


_STATE = re.compile(r'^State (\d+): <([^>]*)>')
_ENTRY = re.compile(r'(\w+) \|-> ("[a-z]+"|\d+)')
_FN_ENTRY = re.compile(r'"((?:[^"\\]|\\.)*)"\s*:>\s*("[a-z]+"|\d+)')


def _variables(block):
    """{'st': {node: phase}, 'att': {node: n}} from one printed TLC state."""
    values = {}
    for name in ('st', 'att'):
        # Identifier-keyed maps print as records: [a |-> "waiting", b |-> 1];
        # hyphenated / non-identifier keys print as functions: ("a-b" :> "waiting" @@ ...).
        match = re.search(r'/\\ ' + name + r' = (\[[^\]]*\])', block)
        if match:
            values[name] = {k: v.strip('"') if v.startswith('"') else int(v) for k, v in _ENTRY.findall(match.group(1))}
            continue
        fn_match = re.search(r'/\\ ' + name + r' = \((.*?)\)(?=\n(?:/\\ |[^ /]|\s*\Z)|\Z)', block, re.S)
        if fn_match:
            from .tla_graph import _decode_str
            values[name] = {
                _decode_str('"' + k + '"'): (v.strip('"') if v.startswith('"') else int(v))
                for k, v in _FN_ENTRY.findall(fn_match.group(1))
            }
    return values


def parse_trace(output):
    """Printed error trace -> [{'state': n, 'action': name, 'st': {...}, 'att': {...}}]."""
    states, current = [], None
    for line in output.splitlines():
        match = _STATE.match(line)
        if match:
            current = dict(state=int(match.group(1)), action=match.group(2).split(' ')[0], text='')
            states.append(current)
        elif 'is violated by the initial state:' in line:
            current = dict(state=1, action='Initial', text='')
            states.append(current)
        elif line.startswith('Back to state') and current is not None:
            states.append(dict(state=-1, action='loop', text=line))
            current = None
        elif current is not None:
            if line.startswith('Finished in ') or re.match(r'^[\d,]+ states generated', line):
                current = None
            else:
                current['text'] += line + '\n'
    for state in states:
        state.update(_variables(state.pop('text', '')))
    return states


def blocked(state, model):
    """Why each waiting node of a final state cannot start, in the model's own terms."""
    st, att = state.get('st', {}), state.get('att', {})
    active = [n for n, p in st.items() if p == 'active']
    held = {r for n in active for r in model['exclusive'].get(n, [])}
    reasons = []
    for node, phase in st.items():
        if phase != 'waiting':
            continue
        unfinished = [p for p in model['preds'].get(node, []) if st.get(p) != 'done']
        if unfinished:
            continue  # waiting on others is a consequence, not a cause
        limit = model['limits'].get(node)
        if limit is not None and att.get(node, 0) >= limit:
            reasons.append(f'{node} cannot start: it has used {att.get(node, 0)} of {limit} allowed attempts'
                           + (' (its attempt limit is 0)' if limit == 0 else ''))
        elif set(model['exclusive'].get(node, [])) & held:
            reasons.append(f'{node} cannot start: {", ".join(sorted(set(model["exclusive"][node]) & held))} is held')
        elif len(active) >= model['max_parallel']:
            reasons.append(f'{node} cannot start: {model["max_parallel"]} steps are already running')
    return reasons


def describe(trace, limit=8):
    """A trace as plain steps: which node moved, from what to what."""
    steps, previous = [], None
    for state in trace:
        if state['action'] == 'loop':
            steps.append('then the same states repeat forever')
            continue
        st = state.get('st', {})
        if previous is not None:
            for node, phase in st.items():
                before = previous.get('st', {}).get(node)
                if before != phase:
                    attempt = state.get('att', {}).get(node)
                    steps.append(f'{node} {before}→{phase}' + (f' (attempt {attempt})' if phase == 'active' else ''))
        previous = state
    if trace and trace[-1].get('st'):
        waiting = sorted(n for n, p in trace[-1]['st'].items() if p == 'waiting')
        done = sorted(n for n, p in trace[-1]['st'].items() if p == 'done')
        tail = f'final: done [{", ".join(done)}], waiting [{", ".join(waiting)}]'
    else:
        tail = ''
    shown = steps if len(steps) <= limit else ['…'] + steps[-limit:]
    return '; '.join(shown + ([tail] if tail else []))


def _stats(output):
    generated = re.search(r'([\d,]+) states generated, ([\d,]+) distinct states found', output)
    depth = re.search(r'depth of the complete state graph search is (\d+)', output)
    return dict(states_generated=int(generated.group(1).replace(',', '')) if generated else None,
                distinct_states=int(generated.group(2).replace(',', '')) if generated else None,
                depth=int(depth.group(1)) if depth else None)


def _violation(output, model):
    invariant = re.search(r'Invariant (\w+) is violated', output)
    if invariant:
        name, kind = invariant.group(1), 'invariant'
    elif 'Action property' in output or 'Temporal properties were violated' in output:
        name, kind = 'Termination', 'property'
    elif 'Deadlock reached' in output:
        name, kind = 'NoStuck', 'deadlock'
    elif re.search(r'The assumption on line|Assumption .* is false|AssumptionFailure', output):
        return dict(property='Assumption', kind='assumption', trace=[],
                    sentence='TLC ASSUME check failed: static graph contract assertion is false.', causes=[])
    else:
        return None
    trace = parse_trace(output)
    sentence = f'TLC {name}: {MEANING.get(name, name)}.'
    causes = blocked(trace[-1], model) if trace and trace[-1].get('st') else []
    if causes:
        sentence += ' ' + '; '.join(causes) + '.'
    sentence += f' Counterexample ({len([s for s in trace if s["state"] > 0])} states): {describe(trace)}'
    return dict(property=name, kind=kind, trace=trace, sentence=sentence, causes=causes)


def run_tlc(directory, cfg_name, *, module='Plan.tla', timeout=None, workers='auto', cancel_event=None):
    java, jar = tools()
    started = time.time()
    effective_timeout = TIMEOUT_S if timeout is None else timeout
    run_dir = Path(directory)
    metadir = run_dir / ('states-' + cfg_name)
    tmpdir = run_dir / f'.tlc-tmp-{cfg_name}-{uuid.uuid4().hex[:8]}'
    tmpdir.mkdir(parents=True, exist_ok=True)
    cmd = _tlc_command(java, jar, run_dir, cfg_name, module, workers=workers, tmpdir=tmpdir)
    child_env = _tlc_child_env(tmpdir)
    if cancel_event is None:
        try:
            result = subprocess.run(
                cmd,
                cwd=directory, env=child_env, capture_output=True, text=True, timeout=effective_timeout, check=False)
            output, timed_out = result.stdout + result.stderr, False
        except subprocess.TimeoutExpired as exc:
            parts = [p.decode('utf-8', 'replace') if isinstance(p, bytes) else (p or '') for p in (exc.stdout, exc.stderr)]
            output, timed_out = ''.join(parts), True
        finally:
            shutil.rmtree(metadir, ignore_errors=True)
            shutil.rmtree(tmpdir, ignore_errors=True)
        (run_dir / (cfg_name + '.out')).write_text(output, encoding='utf-8')
        return output, timed_out, round(time.time() - started, 2)

    proc = subprocess.Popen(cmd, cwd=directory, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + float(effective_timeout) if effective_timeout is not None else None
    output, timed_out = '', False
    try:
        while True:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    out, err = proc.communicate(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, err = proc.communicate()
                output = (out or '') + (err or '')
                break
            step = 0.05
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    proc.kill()
                    out, err = proc.communicate()
                    output, timed_out = (out or '') + (err or ''), True
                    break
                step = min(step, rem)
            try:
                out, err = proc.communicate(timeout=step)
                output = (out or '') + (err or '')
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        shutil.rmtree(metadir, ignore_errors=True)
        shutil.rmtree(tmpdir, ignore_errors=True)
    (run_dir / (cfg_name + '.out')).write_text(output, encoding='utf-8')
    return output, timed_out, round(time.time() - started, 2)


def _format_tlc_entry(name, invariants, output, timed_out, seconds, model, timeout):
    entry = dict(run=name, seconds=seconds, **_stats(output), checked=list(invariants) + ['Termination'])
    problem = None
    if timed_out:
        entry.update(passed=False, error='timeout')
        problem = (f'TLC could not finish the {name} check within {timeout or TIMEOUT_S}s; '
                   'the graph allows too many interleavings: order more steps or split the work')
    elif _TLC_SUCCESS in output:
        entry['passed'] = True
    else:
        violation = _violation(output, model)
        if violation is None:
            tail = '\n'.join(output.strip().splitlines()[-20:])
            raise RuntimeError(f'TLC failed without a verdict on the {name} check:\n{tail}')
        entry.update(passed=False, violation={k: violation[k] for k in ('property', 'kind', 'sentence', 'causes', 'trace')})
        problem = violation['sentence']
    return entry, problem


def _execute_tlc_runs(directory, model, module_name, cfg_builder, *, java, jar, spec_sha, timeout=None):
    for name, cooperative, invariants in RUNS:
        (directory / (name + '.cfg')).write_text(cfg_builder(cooperative, invariants), encoding='utf-8')

    runs, problems = [], []
    if len(RUNS) == 2 and run_tlc is _DEFAULT_RUN_TLC:
        # Execute safety and delivery concurrently (disjoint .cfg, .out, states-* metadirs),
        # cancelling delivery immediately if safety fails to preserve exact sequential semantics.
        half_workers = str(max(1, (os.cpu_count() or 2) // 2))
        cancel_delivery = threading.Event()
        (s_name, _, s_invs), (d_name, _, d_invs) = RUNS
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_safety = pool.submit(run_tlc, directory, s_name, module=module_name, timeout=timeout, workers=half_workers)
            f_delivery = pool.submit(
                run_tlc, directory, d_name, module=module_name, timeout=timeout,
                workers=half_workers, cancel_event=cancel_delivery,
            )
            try:
                s_out, s_to, s_sec = f_safety.result()
                s_entry, s_prob = _format_tlc_entry(s_name, s_invs, s_out, s_to, s_sec, model, timeout)
            except BaseException:
                cancel_delivery.set()
                raise
            runs.append(s_entry)
            if s_prob is not None:
                cancel_delivery.set()
                problems.append(s_prob)
            else:
                d_out, d_to, d_sec = f_delivery.result()
                d_entry, d_prob = _format_tlc_entry(d_name, d_invs, d_out, d_to, d_sec, model, timeout)
                runs.append(d_entry)
                if d_prob is not None:
                    problems.append(d_prob)
    else:
        for name, cooperative, invariants in RUNS:
            output, timed_out, seconds = run_tlc(directory, name, module=module_name, timeout=timeout)
            entry, problem = _format_tlc_entry(name, invariants, output, timed_out, seconds, model, timeout)
            runs.append(entry)
            if problem is not None:
                problems.append(problem)
                break
    return dict(passed=not problems, problems=problems, runs=runs, execution_model=model,
                spec_sha256=spec_sha, tla2tools_sha256=_sha(jar), java=java)


_DEFAULT_RUN_TLC = run_tlc


def check_graph_tla(tla_source_or_path, directory, *, max_parallel=None, attempts=None, timeout=None):
    """Model-check one standalone ``Graph.tla`` (source text or path) with zero external TLA files."""
    from .tla_graph import parse_taskgraph_tla
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    java, jar = tools()
    if isinstance(tla_source_or_path, Path) or (
        isinstance(tla_source_or_path, str) and '\n' not in tla_source_or_path and '---- MODULE' not in tla_source_or_path
    ):
        text = Path(tla_source_or_path).read_text(encoding='utf-8')
    else:
        text = str(tla_source_or_path)
    parsed = parse_taskgraph_tla(text)
    model = dict(parsed['execution_model'])
    if max_parallel is not None or attempts is not None:
        from .tla_graph import render_graph_tla
        orig_limits = dict(parsed['execution_model'].get('limits') or {})
        eff_parallel = model.get('max_parallel') if max_parallel is None else max_parallel
        if attempts is not None:
            model = execution_model(parsed['node_contracts'], max_parallel=eff_parallel, attempts=attempts)
        else:
            # Preserve every node's original Limit from the parsed Graph.tla when only max_parallel is overridden.
            nodes = parsed['node_contracts']['nodes']
            non_build_limits = [orig_limits[n['node_id']] for n in nodes if n.get('kind') != 'build' and n['node_id'] in orig_limits]
            inferred_default = min(non_build_limits) if non_build_limits else model.get('default_attempts', ATTEMPTS)
            model = execution_model(parsed['node_contracts'], max_parallel=eff_parallel, attempts=inferred_default)
            for nid, lim in orig_limits.items():
                if nid in model['limits']:
                    model['limits'][nid] = lim
        if parsed['execution_model'].get('exclusive'):
            model['exclusive'] = {
                nid: sorted(parsed['execution_model']['exclusive'].get(nid, model['exclusive'][nid]))
                for nid in model['exclusive']
            }
        stub_input = {
            'contract': {'id': parsed.get('task_id') or 'task'},
            'objective': {'request': parsed.get('objective') or 'Compiled inference engine task graph'},
            'execution_constraints': {'allowed_effects': list(parsed.get('allowed_effects') or [])},
        }
        text = render_graph_tla(
            parsed['node_contracts'],
            stub_input,
            parsed.get('plan'),
            max_parallel=model['max_parallel'],
            attempts=model['default_attempts'],
            exclusive_override=model['exclusive'],
        )
        if attempts is None and orig_limits:
            from .tla_graph import _fmt_str
            limit_entries = [f'    {_fmt_str(nid)} :> {int(model["limits"][nid])}' for nid in model['limits']]
            limit_block = 'Limit == (\n' + '\n @@\n'.join(limit_entries) + '\n)'
            text = re.sub(r'Limit == \(\n.*?\n\)', lambda _m: limit_block, text, count=1, flags=re.S)
    graph_file = directory / 'Graph.tla'
    graph_file.write_text(text, encoding='utf-8')
    sym_groups = _symmetry_groups(model)
    use_sym = bool(sym_groups) and _estimate_group_states(model, sym_groups) > _SYM_REDUCTION_STATE_THRESHOLD
    module_name = 'Graph.tla'
    if use_sym:
        wrapper = '\n'.join([
            '---- MODULE GraphSym ----',
            'EXTENDS Graph, TLC',
            _symmetry_tla_defs(model, sym_groups),
            '====', '',
        ])
        (directory / 'GraphSym.tla').write_text(wrapper, encoding='utf-8')
        module_name = 'GraphSym.tla'
    return _execute_tlc_runs(
        directory,
        model,
        module_name,
        lambda coop, invs: standalone_config(coop, invs, use_symmetry=use_sym),
        java=java,
        jar=jar,
        spec_sha=_sha(graph_file),
        timeout=timeout,
    )


def check(document, directory, *, max_parallel=None, attempts=None, timeout=None):
    """Model-check one node-contracts document. Returns problems (sentences) and the evidence."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    java, jar = tools()
    model = execution_model(document, max_parallel=max_parallel, attempts=attempts)
    sym_groups = _symmetry_groups(model)
    use_sym = bool(sym_groups) and _estimate_group_states(model, sym_groups) > _SYM_REDUCTION_STATE_THRESHOLD
    shutil.copyfile(SPEC, directory / SPEC.name)
    (directory / 'Plan.tla').write_text(
        plan_module(model, symmetry_groups=sym_groups if use_sym else None),
        encoding='utf-8',
    )
    return _execute_tlc_runs(
        directory,
        model,
        'Plan.tla',
        lambda coop, invs: config(model, coop, invs, use_symmetry=use_sym),
        java=java,
        jar=jar,
        spec_sha=_sha(SPEC),
        timeout=timeout,
    )
