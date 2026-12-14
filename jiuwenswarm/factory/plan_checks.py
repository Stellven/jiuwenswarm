"""Static checks a planned TaskGraph must pass before TLC and downstream hand-off.

The structural rules enforced at ``jiuwenswarm-factory init`` run first
(``node_contract.problems``, ``planner.check_plan``). The checks here add semantic
safety: every acceptance criterion and target is covered, every capsule and verifier
exists, authority stays within TaskInput grants, concurrent code changes are merged
before building, port types match, and no step serves nothing.
"""
from __future__ import annotations

WORKSPACE_EFFECTS = {'none': set(), 'read': {'workspace.read'}, 'write': {'workspace.read', 'workspace.write'}}
SHIPPED_KINDS = {'source_bundle', 'image'}
LAB_OWNED_KINDS = frozenset({'measure', 'accept', 'report', 'decide'})


def _descendants(nodes):
    children = {key: [] for key in nodes}
    for key, node in nodes.items():
        for parent in node.get('predecessors', []):
            if parent in children:
                children[parent].append(key)
    result = {}
    for key in nodes:
        seen, pending = set(), list(children[key])
        while pending:
            child = pending.pop()
            if child not in seen:
                seen.add(child)
                pending.extend(children[child])
        result[key] = seen
    return result


def _tool_rows(node):
    if 'ccs' in node:
        from .node_contract import checker_tools
        yield from checker_tools(node)
    else:
        for row in node.get('verifiers', []):
            if name := row.get('verifier'):
                yield row['output'], dict(tool=name)


def _has_real_artifact(owners, *, allow_image: bool = False):
    """True when at least one step produces a required code diff, capsule-verified evidence, or (for pure build) image."""
    for node in owners:
        verified = {output for output, _ in _tool_rows(node)}
        for output in node['outputs']:
            if not output.get('required', True):
                continue
            if output['kind'] == 'diff' or (output['kind'] == 'evidence' and output['name'] in verified):
                return True
            if allow_image and output['kind'] == 'image':
                return True
    return False


def _deliver_has_shippable_input(dnode, nodes):
    """True when ``dnode`` consumes at least one required shippable artifact from upstream.

    Accepts ``source_bundle``, ``image``, ``diff``, or a capsule-verified non-inspect ``evidence``
    artifact (such as ``converted_pack`` or ``compiled_pack``).
    """
    for item in dnode.get('inputs', []):
        source = str(item.get('from') or '')
        if '.' not in source or source.startswith(('task:', 'contract:')):
            continue
        producer, _, port = source.partition('.')
        upstream = nodes.get(producer)
        if not upstream:
            continue
        output = next((o for o in upstream.get('outputs', []) if o['name'] == port), None)
        if not output or not output.get('required', True):
            continue
        kind = output.get('kind')
        if kind in SHIPPED_KINDS or kind == 'diff':
            return True
        if kind == 'evidence' and upstream.get('kind') != 'inspect':
            verified = {out_name for out_name, _ in _tool_rows(upstream)}
            if port in verified:
                return True
    return False


def coverage(nodes, known):
    """Every acceptance criterion / metric is owned; the solution produces artifacts and ships each terminal delivery."""
    found = []
    delivers = [n for n in nodes.values() if n['kind'] == 'deliver']
    deliver_ids = {rid for d in delivers for rid in d.get('requirement_ids', [])}
    all_owned = {rid for n in nodes.values() for rid in n.get('requirement_ids', [])}

    if 'all_criteria' in known:
        # Single-solution TaskInput mode
        for cid in known['all_criteria']:
            if cid not in deliver_ids:
                found.append(f'criterion {cid}: the deliver node must list it, so the lab verifies it')
        for cid in known['checks']:
            non_deliver = [n for n in nodes.values() if n['kind'] != 'deliver' and cid in n.get('requirement_ids', [])]
            if not non_deliver and cid not in deliver_ids:
                found.append(f'criterion {cid}: an execution step or deliver node must own it')
        producers = [n for n in nodes.values() if n['kind'] != 'deliver']
        if not _has_real_artifact(producers, allow_image=bool(known.get('no_code_change'))):
            found.append('no step produces a required code change (diff) or verified artifact')
        if not delivers:
            found.append('no deliver node ships a source_bundle, image, diff, or verified pack artifact for delivery')
        else:
            for dnode in delivers:
                if not _deliver_has_shippable_input(dnode, nodes):
                    found.append(
                        f'{dnode["node_id"]}: deliver node must consume at least one required source_bundle, '
                        f'image, diff, or verified pack artifact from an upstream step'
                    )
        return found

    # Legacy multi-arm contract mode (used by verify-plan CLI on format-2 contracts)
    for requirement in [*known['arms'], *known['metrics']]:
        if requirement not in deliver_ids:
            found.append(f'requirement {requirement}: the deliver node must list it, so the lab runs it')
    for check in known['checks']:
        if check not in all_owned:
            found.append(f'requirement {check}: the deliver node or a factory check step must list it')
    for arm in known.get('realizable_arms', known['built_arms']):
        owners = [n for n in nodes.values() if arm in n.get('requirement_ids', [])]
        if not _has_real_artifact(owners):
            found.append(f'arm {arm}: no step that lists it produces a required code change or verified artifact')
        if not any(o['kind'] in SHIPPED_KINDS for n in owners for o in n['outputs']):
            found.append(f'arm {arm}: no step that lists it ships a source_bundle or image for the lab')
    return found


def hints(nodes, task_input):
    """Deprecated: CC selection is driven purely by Task semantics, not TaskInput hints."""
    del nodes, task_input
    return []


def catalog_closure(nodes, catalog):
    from .plan_catalog import capability
    found = []
    for key, node in nodes.items():
        work = node.get('work') or {}
        if work.get('capability') and capability(catalog, work['capability']) is None:
            found.append(f'{key}/work/capability: {work["capability"]} is not a capability in the capsule catalog')
        for field in ('helpful_ccs', 'eligible_ccs'):
            for capsule in work.get(field, []):
                entry = catalog['capsules'].get(capsule)
                if entry is None:
                    found.append(f'{key}/work/{field}: no capsule {capsule} in the catalog')
                elif field == 'eligible_ccs' and entry['checker'] is None:
                    found.append(f'{key}/work/eligible_ccs: {capsule} has no usable checker kit')
        for output, row in _tool_rows(node):
            cc, _, cap = row['tool'].rpartition('.')
            entry = catalog['capsules'].get(cc) or {}
            if cap not in (entry.get('checker') or []):
                found.append(f'{key}/ccs/{output}: {row["tool"]} is not a checker-only tool in the catalog')
    return found


def authority(nodes, task_input, catalog):
    from .plan_catalog import capability
    from .requirements import constraints_info
    found = []
    allowed = set(constraints_info(task_input)['allowed_effects'])
    for key, node in nodes.items():
        ceiling = node.get('authority_ceiling')
        if not ceiling or 'effects' not in ceiling or 'workspace' not in ceiling:
            found.append(f'{key}/authority_ceiling: state both effects and workspace, the least the step needs')
            continue
        effects = set(ceiling['effects'])
        if effects - allowed:
            found.append(f'{key}/authority_ceiling: {sorted(effects - allowed)} exceed the task\'s allowed effects {sorted(allowed)}')
        workspace_effects = {e for e in effects if e.startswith('workspace.')}
        if workspace_effects - WORKSPACE_EFFECTS[ceiling['workspace']]:
            found.append(f'{key}/authority_ceiling: effects {sorted(workspace_effects)} contradict workspace {ceiling["workspace"]}')
        if any(o['kind'] == 'diff' for o in node['outputs']) and ceiling['workspace'] != 'write':
            found.append(f'{key}/authority_ceiling: a step that produces a diff needs workspace write')
        work_cap = (node.get('work') or {}).get('capability')
        tools = {row['tool'] for _, row in _tool_rows(node)}
        for cap in sorted(tools | ({work_cap} if work_cap else set())):
            needed = set((capability(catalog, cap) or {}).get('changes', []))
            if needed - effects:
                found.append(f'{key}: {cap} changes {sorted(needed - effects)}, beyond the step\'s ceiling')
    return found


def _diff_lineage(nodes):
    kinds = {k: {o['name']: o['kind'] for o in n['outputs']} for k, n in nodes.items()}
    memo = {}

    def lineage(key):
        if key not in memo:
            memo[key] = set()
            for item in nodes[key].get('inputs', []):
                producer, _, port = item['from'].partition('.')
                if producer in nodes and kinds[producer].get(port) == 'diff':
                    memo[key] |= {producer} | lineage(producer)
        return memo[key]
    return {key: lineage(key) for key in nodes}


def join_before_build(nodes):
    """Concurrent code changes are merged, directly or in stages, before any shared build or deliver."""
    found = []
    below = _descendants(nodes)
    lineage = _diff_lineage(nodes)
    diffs = sorted(k for k, n in nodes.items() if any(o['kind'] == 'diff' for o in n['outputs']))
    build_sinks = {
        k for k, n in nodes.items()
        if n['kind'] == 'build' and any(o['kind'] in SHIPPED_KINDS for o in n['outputs'])
    }
    deliver_sinks = {k for k, n in nodes.items() if n['kind'] == 'deliver'}
    for index, u in enumerate(diffs):
        for v in diffs[index + 1:]:
            if v in below[u] or u in below[v]:
                continue
            shared_below = below[u] & below[v]
            shared_builds = sorted(shared_below & build_sinks)
            covered_delivers = {d for b in shared_builds for d in (below[b] & deliver_sinks)}
            shared_delivers = sorted((shared_below & deliver_sinks) - covered_delivers)
            shared_sinks = shared_builds + shared_delivers
            if not shared_sinks:
                continue
            unjoined_sinks = [
                sink for sink in shared_sinks
                if not any(
                    n['kind'] == 'integrate' and {u, v} <= lineage[k] and sink in below[k]
                    for k, n in nodes.items()
                )
            ]
            if unjoined_sinks:
                found.append(
                    f'{u} and {v} change code independently before shared sink(s) {", ".join(unjoined_sinks)}; '
                    f'add an integrate step that takes both changes as inputs and precedes {", ".join(unjoined_sinks)}'
                )
    return found


ACCEPTS = {'inspect': {'evidence'}, 'investigate': {'evidence', 'diff'}, 'decide': {'evidence'},
           'integrate': {'evidence', 'diff', 'source_bundle'}, 'build': {'diff', 'evidence', 'source_bundle'},
           'measure': {'image', 'source_bundle', 'evidence'}, 'tune': {'evidence', 'diff'},
           'accept': {'evidence'}, 'report': {'evidence'}, 'deliver': {'diff', 'source_bundle', 'image', 'evidence'}}


def port_types(nodes):
    """An input carries the kind of the output it comes from; the consuming step must accept it."""
    found = []
    for key, node in nodes.items():
        for item in node.get('inputs', []):
            producer, _, port = item['from'].partition('.')
            if producer not in nodes:
                continue
            kind = next((o['kind'] for o in nodes[producer]['outputs'] if o['name'] == port), None)
            accepted = ACCEPTS.get(node['kind'])
            if kind and accepted is not None and kind not in accepted:
                found.append(f'{key}/inputs/{item["name"]}: a {node["kind"]} step does not consume {kind} '
                             f'(it takes {", ".join(sorted(accepted))})')
    return found


def build_deliver_boundary(nodes):
    """Factory TaskGraph stops at building and delivery; leave benchmarking & verification to lab_manager/lab_agent/verifier."""
    found = []
    below = _descendants(nodes)
    for key, node in nodes.items():
        if node.get('kind') in LAB_OWNED_KINDS:
            found.append(
                f'{key}: kind {node["kind"]!r} belongs to lab_manager / lab_agent / verifier after delivery; '
                f'graph.json must stop at build and deliver'
            )
    shipped_builds = [
        k for k, n in nodes.items()
        if n.get('kind') == 'build' and any(o['kind'] in SHIPPED_KINDS and o.get('required', True) for o in n.get('outputs', []))
    ]
    for bkey in shipped_builds:
        for desc in sorted(below.get(bkey, ())):
            dkind = nodes[desc].get('kind')
            if dkind not in {'build', 'deliver'}:
                found.append(
                    f'{desc}: step ({dkind!r}) runs after build step {bkey!r}; '
                    f'graph.json must stop at build and deliver — leave post-build benchmarking and verification '
                    f'to lab_manager, lab_agent, and verifier'
                )
    return found


def purpose(nodes):
    found = []
    consumed = {i['from'].partition('.')[0] for n in nodes.values() for i in n.get('inputs', [])}
    for key, node in nodes.items():
        if node['kind'] != 'deliver' and not node.get('requirement_ids') and key not in consumed:
            found.append(f'{key}: serves no requirement and no later step uses its outputs; remove it or connect it')
    return found


def budget(nodes, task_input):
    """Warnings only: limits are advice to the scheduler, the task budget enforces totals."""
    from .requirements import constraints_info
    warnings = []
    budget_cfg = constraints_info(task_input)['budget']
    max_turns = budget_cfg['max_turns']
    missing = [k for k, n in nodes.items() if 'turns' not in (n.get('node_limits') or {})]
    if missing:
        warnings.append(f'no turn limit on {", ".join(sorted(missing))}')
    total = sum((n.get('node_limits') or {}).get('turns', 0) for n in nodes.values())
    if total > max_turns:
        warnings.append(f'node turn limits add up to {total}, above the task budget of {max_turns} turns')
    if all('time_s' in (n.get('node_limits') or {}) for n in nodes.values()):
        longest = {}
        from .node_contract import order
        for key in order(list(nodes.values())):
            node = nodes[key]
            longest[key] = node['node_limits']['time_s'] + max((longest[p] for p in node.get('predecessors', [])), default=0)
        if max(longest.values(), default=0) > budget_cfg['wall_clock_s']:
            warnings.append('the longest chain of node time limits exceeds the task wall clock budget')
    return warnings


def _plan_topology_problems(plan) -> list[str]:
    """Guard malformed or cyclic ``plan.nodes[*].depends_on`` before calling ``planner.check_plan``."""
    if not isinstance(plan, dict) or not isinstance(plan.get('nodes'), list):
        return []
    found: list[str] = []
    deps_by_node: dict[str, set[str]] = {}
    seen = {item['node_id'] for item in plan['nodes'] if isinstance(item, dict) and isinstance(item.get('node_id'), str)}
    for item in plan['nodes']:
        if not isinstance(item, dict):
            continue
        nid = item.get('node_id')
        nc = item.get('node_contract', nid)
        if not isinstance(nid, str) or not isinstance(nc, str):
            found.append(f'{nid!r}: node_id and node_contract must be strings')
            continue
        depends = item.get('depends_on', [])
        if not isinstance(depends, list) or any(not isinstance(d, str) or d not in seen for d in depends):
            found.append(f'{nid}/depends_on: every entry must be a planned node string')
            continue
        if nid in depends:
            found.append(f'{nid}/depends_on: node cannot depend on itself')
            continue
        deps_by_node[nid] = set(depends)
    if not found and deps_by_node:
        pending = {nid: set(deps) for nid, deps in deps_by_node.items()}
        done: set[str] = set()
        while pending:
            ready = [nid for nid, deps in pending.items() if deps <= done]
            if not ready:
                found.append(f'plan depends_on contains a cycle: {", ".join(sorted(pending))}')
                break
            for nid in ready:
                done.add(nid)
                del pending[nid]
    return found


def seam_warnings(task_input):
    """Non-silent warnings for ``intent.contract/2`` withheld verdicts, unmet needs, target defects, and stale descriptions."""
    if not isinstance(task_input, dict) or task_input.get('schema') != 'intent.contract/2':
        return []
    from .requirements import (
        engine_info,
        is_stale_description_status,
        open_info,
        withheld_verdicts,
    )
    warnings = []
    withheld = withheld_verdicts(task_input)
    if withheld:
        ob_ids = [w['id'] for w in withheld]
        u_ids = sorted({u for w in withheld for u in w['withheld']})
        modes = sorted({w['until_then'] for w in withheld})
        warnings.append(
            f"withheld_verdict: obligations {', '.join(ob_ids)} have withheld pass/fail verdicts pending "
            f"{', '.join(u_ids)} (until_then={', '.join(modes)})"
        )
    op = open_info(task_input)
    unmet_needs = [str(n.get('id') or '?') for n in op['needs'] if n.get('met') is not True]
    if unmet_needs:
        warnings.append(
            f"open_needs: prerequisite calibration/evidence needs {', '.join(unmet_needs)} are not yet marked met=true"
        )
    if op['target_defects']:
        defects_about = [str(d.get('about') or 'target') for d in op['target_defects']]
        warnings.append(
            f"target_defects: {len(op['target_defects'])} baseline/target defect(s) flagged ({', '.join(defects_about[:5])})"
        )
    eng_status = engine_info(task_input).get('description_status', '')
    if is_stale_description_status(eng_status):
        warnings.append(f"engine_description_status: {eng_status}; inspect_engine must verify source anchors against pinned commit")
    return warnings


def run_detailed(document, plan, task_input, catalog, contract=None):
    """Run legacy M1 ``binding.plan_checks`` (bridged) + M2 8-rule checks, returning full audit details."""
    from .m1_verifier_bridge import run_m1_plan_checks
    from .node_contract import obligation_problems, problems as structure
    from .node_finalize import preliminary_problems
    from .planner import check_plan
    from .requirements import contract_ids, contract_of, ids
    check_contract = contract or contract_of(task_input)
    found = structure(document, check_contract, roots=catalog.get('roots'))
    if found:
        return dict(problems=found, warnings=[], m1_bridge=None)
    for n in document['nodes']:
        found += preliminary_problems(n)
        if contract is None or n.get('stage') == 'preliminary':
            found += obligation_problems(n)
    topo_probs = _plan_topology_problems(plan)
    if topo_probs:
        return dict(problems=found + topo_probs, warnings=[], m1_bridge=None)
    found += check_plan(plan, document)
    m1_bridge = run_m1_plan_checks(document, plan, task_input, catalog, contract=check_contract)
    found += m1_bridge['problems']
    nodes = {n['node_id']: n for n in document['nodes']}
    known = contract_ids(contract) if contract is not None else ids(task_input)
    found += coverage(nodes, known)
    found += hints(nodes, task_input)
    found += catalog_closure(nodes, catalog)
    found += authority(nodes, task_input, catalog)
    found += join_before_build(nodes)
    found += port_types(nodes)
    if contract is None:
        found += build_deliver_boundary(nodes)
    found += purpose(nodes)
    warns = budget(nodes, task_input) + seam_warnings(task_input)
    return dict(problems=found, warnings=warns, m1_bridge=m1_bridge)


def run(document, plan, task_input, catalog, contract=None):
    """(problems, warnings). Runs bridged M1 ``binding.plan_checks`` plus M2 checks before TLC."""
    result = run_detailed(document, plan, task_input, catalog, contract=contract)
    return result['problems'], result['warnings']


def _signature(node):
    return (node['kind'], frozenset(row['tool'] for _, row in _tool_rows(node)))


def _verification_shape(node):
    if 'ccs' in node:
        from .node_contract import node_review
        review = node_review(node)
    else:
        review = any(row.get('review') for row in node.get('verifiers', []))
    return dict(review=review, tools=sorted((output, row['tool']) for output, row in _tool_rows(node)))


def compare(reference, planned):
    """How a planned graph differs from a reference graph, node by node."""
    ref = {n['node_id']: n for n in reference['nodes']}
    new = {n['node_id']: n for n in planned['nodes']}
    mapping = {key: key for key in new if key in ref and _signature(new[key]) == _signature(ref[key])}
    for key, node in new.items():
        if key in mapping:
            continue
        free = [r for r in ref if r not in mapping.values() and _signature(ref[r]) == _signature(node)]
        if free:
            best = max(free, key=lambda r: len(set(ref[r].get('requirement_ids', [])) & set(node.get('requirement_ids', []))))
            mapping[key] = best
    rows = []
    for key, rkey in sorted(mapping.items(), key=lambda item: list(ref).index(item[1])):
        a, b = ref[rkey], new[key]
        differences = []
        mapped = sorted(mapping.get(p, '?' + p) for p in b.get('predecessors', []))
        if mapped != sorted(a.get('predecessors', [])):
            differences.append(dict(field='predecessors', reference=sorted(a.get('predecessors', [])), planned=mapped))
        for field, value in (('outputs', lambda n: sorted(f"{o['name']}:{o['kind']}" for o in n['outputs'])),
                             ('requirement_ids', lambda n: sorted(n.get('requirement_ids', []))),
                             ('verifiers', _verification_shape),
                             ('node_limits', lambda n: n.get('node_limits', {})),
                             ('authority_ceiling', lambda n: {k: sorted(v) if isinstance(v, list) else v
                                                              for k, v in (n.get('authority_ceiling') or {}).items()})):
            if value(a) != value(b):
                differences.append(dict(field=field, reference=value(a), planned=value(b)))
        rows.append(dict(reference=rkey, planned=key, kind=b['kind'], differences=differences))
    missing = [k for k in ref if k not in mapping.values()]
    extra = [k for k in new if k not in mapping]
    structural = {'predecessors', 'outputs', 'verifiers', 'requirement_ids'}
    return dict(rows=rows, missing=missing, extra=extra,
                structurally_equivalent=not missing and not extra and not any(
                    d['field'] in structural for r in rows for d in r['differences']))
