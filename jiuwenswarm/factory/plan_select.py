"""Ranked recommendations for a single TaskInput: eligible capsules, features,
interference, hardware risks, and merge options.

Everything here is computed deterministically by the host from the TaskInput and the
capsule catalog. The model designs its own step DAG directly in Plan IR (``plan_ir``)
with full visibility into the CC Library, and ``plan_compile`` compiles and verifies it.
"""
from __future__ import annotations

import glob
import re
from pathlib import Path

import yaml

from . import plan_catalog
from . import requirements as req

CLUSTER_WEIGHT = 6          # M2 merges units joined by at least this much interference first
STOP = {
    'build', 'builds', 'the', 'and', 'with', 'for', 'stock', 'llama', 'cpp',
    'single', 'only', 'using', 'into', 'from', 'add', 'adds', 'behind', 'own',
    'switch', 'feature', 'off', 'default', 'path', 'keep', 'each', 'one', 'when',
    'all', 'enable', 'enabled', 'optional', 'candidate', 'engine', 'model',
    'module', 'policy', 'system', 'support', 'supports', 'run', 'runs',
}
GENERIC_PART_WORDS = {'policy', 'engine', 'layer', 'module', 'manager', 'service', 'config', 'configuration'}
ARCH_ALIAS = {'aarch64': 'arm64', 'x86_64': 'amd64'}
# Recognized model-family identifiers for structural CC scope matching (deliberately excludes generic
# engine/architecture tokens such as 'llama' or 'mamba' that span multiple model families).
_KNOWN_MODEL_FAMILIES: frozenset[str] = frozenset({
    'granite', 'mimo', 'muse', 'qwen', 'deepseek', 'lfm', 'gemma', 'mistral',
    'mixtral', 'phi', 'yi', 'falcon', 'internlm', 'baichuan', 'chatglm', 'glm',
    'cohere', 'jamba', 'olmo', 'nemotron', 'starcoder',
})
_RUST_OPT_IN_TOKENS: tuple[str, ...] = ('rust', 'cargo', 'ai4r_rust_engine', 'rust_custom_engine_workbench')

# Domain terminology equivalence (purely task semantics -> capability domain concepts, never pinning CC IDs)
_PART_DOMAIN_SYNONYMS: dict[str, set[str]] = {
    'residency-policy': {'residency', 'preload', 'preloader', 'preloaded', 'cache', 'ranking'},
    'expert-cache': {'expert', 'weight', 'cache', 'expert_weight_cache'},
    'expert-fetch': {'fetch', 'predictor', 'predict', 'prediction', 'prefetch', 'warming', 'ahead'},
    'storage-reader': {'fill', 'demand_fill', 'pread', 'streaming'},
    'expert-source': {'host', 'store', 'expert_store'},
    'telemetry': {'telemetry', 'recorder', 'event', 'observability', 'metrics', 'logging'},
    'placement': {'placement', 'tier', 'budget', 'tensor_buft_overrides'},
    'batch-layout': {'batch', 'layout', 'mapper'},
    'nvfp4-reader': {'nvfp4', 'muse', 'safetensors', 'scale_inventory'},
    'model-loading': {'checkpoint', 'checkpoint_reader'},
    'expert-scale-wiring': {'scale', 'scales', 'wiring', 'dequantization'},
    'weight-pack-compiler': {'pack', 'compiler', 'requantize', 'q2_k', 'quantize'},
    'prefix-reuse': {'prefix', 'prefix_state_cache', 'prefix_state_residency'},
    'positional-state-store': {'sequence', 'kv_cache', 'sequence_kv_cache'},
    'memory-planning': {'workspace', 'allocator', 'workspace_allocator'},
    'draft-proposal': {'speculative', 'decoder', 'speculative_decoder'},
    'draft-verification': {'speculative', 'decoder', 'speculative_decoder'},
    'layer-compute': {'matmul', 'kernel', 'repack', 'quantized_matmul_kernel', 'cpu_weight_repack', 'rust_custom_engine_workbench', 'between_kernel_fuser', 'rust', 'mamba2'},
    'cuda-decode': {'quantized', 'matmul', 'kernel', 'quantized_matmul_kernel', 'iq2_xs', 'cuda'},
}


def _tokens(text):
    return {t for t in re.findall(r'[a-z0-9_]+', (text or '').lower()) if len(t) > 2 and t not in STOP}


def _alpha_tokens(text: str) -> set[str]:
    return set(re.findall(r'[a-z]+', (text or '').lower()))


def _capsule_dir(capsule: dict) -> Path:
    if capsule.get('path'):
        return Path(capsule['path'])
    return plan_catalog.CCS / capsule['folder']


def _component_spec(capsule):
    cdir = _capsule_dir(capsule)
    paths = glob.glob(str(cdir / 'components' / '*' / 'component.yaml'))
    for path in sorted(paths):
        spec = yaml.safe_load(Path(path).read_text(encoding='utf-8')) or {}
        if spec.get('kind') == 'builder_spec':
            return spec
    return {}


def _ontology_regions(capsule):
    path = _capsule_dir(capsule) / 'ONTOLOGY.yaml'
    if not path.is_file():
        return []
    regions = (yaml.safe_load(path.read_text(encoding='utf-8')) or {}).get('regions') or {}
    return sorted(regions.keys()) if isinstance(regions, dict) else []


def _read_snippet(path: Path, limit: int = 3000) -> str:
    try:
        return path.read_text(encoding='utf-8', errors='replace')[:limit]
    except OSError:
        return ''


def _capsule_profile(capsule: dict, spec: dict) -> dict:
    """Inspect a capsule's actual declared semantics from manifest, component.yaml, GUIDE/METHOD, ONTOLOGY."""
    cdir = _capsule_dir(capsule)
    comp = capsule.get('component') or {}
    cap_texts = [f"{k} {v.get('does', '')}" for k, v in (capsule.get('capabilities') or {}).items()]
    spec_texts = [
        str(spec.get('component') or ''),
        str(spec.get('title') or ''),
        str((spec.get('configuration') or {}).get('source') or ''),
        str((spec.get('supported') or {}).get('models') or ''),
        ' '.join(str(x) for x in (spec.get('correctness_obligations') or [])),
        ' '.join(str(x) for x in (spec.get('engagement_checks') or [])),
    ]
    guide_text = _read_snippet(cdir / 'GUIDE.md', 8000)
    method_text = _read_snippet(cdir / 'METHOD.md', 4000)
    ontology_text = _read_snippet(cdir / 'ONTOLOGY.yaml', 4000)
    comp_json_text = _read_snippet(cdir / 'COMPONENT.json', 1200)

    leaf_id = capsule['id'].rsplit('.', 1)[-1].removeprefix('build_')
    comp_name = str(comp.get('name') or '')
    slices_list = [str(s) for s in (capsule.get('slices') or [])]
    identity_text = ' '.join([
        capsule['id'].replace('.', ' '),
        leaf_id,
        leaf_id.replace('_', ' '),
        comp_name,
        comp_name.replace('_', ' '),
        *slices_list,
        *(s.replace('_', ' ') for s in slices_list),
    ])
    id_and_summary = ' '.join([
        capsule['id'].replace('.', ' ').replace('_', ' '),
        comp_name.replace('_', ' '),
        capsule.get('summary') or '',
        ' '.join(slices_list),
        ' '.join(cap_texts),
    ])
    full_text = '\n'.join([id_and_summary, *spec_texts, guide_text, method_text, ontology_text, comp_json_text])
    low = full_text.lower()
    identity_tokens = _tokens(identity_text)
    head_tokens = _tokens(id_and_summary)
    all_tokens = _tokens(full_text)

    demand_only = (
        'demand-only' in low
        or 'demand_only' in low
        or 'demand-staged' in low
        or 'not eager preloading' in low
    )
    has_preload_word = bool({'preload', 'preloaded', 'preloading', 'preloader'} & all_tokens)
    has_ranking_context = bool(
        {'ranking', 'ranked', 'n_ranking', 'offline', 'pre_generation'} & all_tokens
        or 'n-ranking' in low
        or 'pre-generation' in low
    )
    offline_preload = bool(capsule.get('realizable')) and has_preload_word and (has_ranking_context or 'residency' in low) and not demand_only
    placement_override = ('placement' in capsule['id'].lower() and ('placement-plan' in low or 'tensor_buft_overrides' in low or 'overrides' in low))

    comp_dirs = [Path(p).parent.name for p in sorted(glob.glob(str(cdir / 'components' / '*' / 'component.yaml')))]
    combined_touches = list(dict.fromkeys([
        *(str(t) for t in (comp.get('touches') or [])),
        *(str(t) for t in ((spec.get('change') or {}).get('touches') or [])),
    ]))
    rust_touches = [
        t for t in combined_touches
        if t.lower().startswith('rust/') or t.lower().endswith('.rs') or t.lower().endswith('cargo.toml')
    ]
    is_rust_workbench = bool(rust_touches) or ('rust' in _alpha_tokens(capsule['id']) and 'workbench' in _alpha_tokens(capsule['id']))

    declared_families = (
        (_alpha_tokens(capsule['id']) & _KNOWN_MODEL_FAMILIES)
        | (_alpha_tokens(comp_name) & _KNOWN_MODEL_FAMILIES)
    )
    for dname in comp_dirs:
        declared_families |= (_alpha_tokens(dname) & _KNOWN_MODEL_FAMILIES)
    raw_sup_families = (spec.get('supported') or {}).get('model_families')
    if isinstance(raw_sup_families, str):
        raw_sup_families = [raw_sup_families]
    if isinstance(raw_sup_families, (list, tuple, set)):
        for fam in raw_sup_families:
            fam_str = str(fam or '').strip().lower()
            if fam_str:
                declared_families.add(fam_str)
    touch_fam_sets = [_alpha_tokens(t) & _KNOWN_MODEL_FAMILIES for t in combined_touches]
    if combined_touches and all(touch_fam_sets):
        declared_families |= set().union(*touch_fam_sets)
    if rust_touches:
        declared_families |= set().union(*(_alpha_tokens(t) & _KNOWN_MODEL_FAMILIES for t in rust_touches))

    return {
        'identity_tokens': identity_tokens,
        'head_tokens': head_tokens,
        'all_tokens': all_tokens,
        'full_low': low,
        'demand_only': demand_only,
        'offline_preload': offline_preload,
        'placement_override': placement_override,
        'declared_model_families': tuple(sorted(declared_families)),
        'is_rust_workbench': is_rust_workbench,
        'scope_label': comp_name or ', '.join(combined_touches[:2]) or capsule['id'],
    }


_UNIT_OVERRIDES = {
    'memory.build_prefix_state_cache': 'prefix_cache',
    'memory.build_sequence_kv_cache': 'kv_cache',
    'weights.build_checkpoint_reader': 'ckpt_reader',
}


def unit_name(capsule_id):
    """Short unique step name of a capsule (e.g. engine.build_expert_weight_cache -> cache)."""
    if capsule_id in _UNIT_OVERRIDES:
        return _UNIT_OVERRIDES[capsule_id]
    leaf = capsule_id.rsplit('.', 1)[-1].removeprefix('build_')
    tail = leaf.rsplit('_', 1)[-1]
    cleaned = re.sub(r'[^a-z0-9_]', '_', tail.lower()).strip('_')
    if not cleaned or not cleaned[0].isalpha():
        cleaned = re.sub(r'[^a-z0-9_]', '_', leaf.lower()).strip('_')
    if not cleaned or not cleaned[0].isalpha():
        cleaned = 'u_' + (cleaned or 'cap')
    return cleaned[:20]


def _hardware(spec, target):
    host = (spec.get('supported') or {}).get('host') or {}
    wanted = target if isinstance(target, dict) else {}
    declared = host.get('cuda_arch')
    if wanted.get('sm') and declared:
        match = declared == 'sm_' + str(wanted['sm'])
        return dict(match=match, declared=f"{host.get('name')} {declared}",
                    target=f"{wanted.get('profile')} sm_{wanted['sm']}",
                    detail='declared for the target' if match else
                    f"declared for {host.get('name')} {declared}; the task targets {wanted.get('profile')} sm_{wanted['sm']}")
    host_arch = ARCH_ALIAS.get(host.get('arch'), host.get('arch'))
    target_arch = ARCH_ALIAS.get(wanted.get('arch'), wanted.get('arch'))
    if host_arch and target_arch:
        match = host_arch == target_arch
        return dict(match=match, declared=f"{host.get('name')} {host.get('arch')}",
                    target=f"{wanted.get('profile')} {wanted.get('arch')}",
                    detail='declared for the target architecture' if match else
                    f"declared for {host.get('name')} {host.get('arch')}; the task targets {wanted.get('arch')}")
    return dict(match=None, declared=host.get('name'), target=wanted.get('profile'),
                detail='hardware compatibility not declared')


def _primary_cap(capsule):
    if capsule['builder']:
        return 'verify'
    if 'verify_pack' in capsule['verifiers']:
        return 'verify_pack'
    return capsule['verifiers'][0] if capsule['verifiers'] else ''


def _candidate(capsule, spec, query_text, target, must_include=False):
    component = capsule.get('component')
    comp_name = component['name'] if component else capsule['folder']
    id_words = _tokens(' '.join([capsule['id'].replace('_', ' ').replace('.', ' '), comp_name.replace('_', ' ')]))
    summary_words = _tokens(capsule['summary'][:300])
    wanted = _tokens(query_text)
    score = (2 * len(wanted & id_words) + len(wanted & (summary_words - id_words))) / (2 * len(wanted)) if wanted else 0.0
    regions = component['modifies_region'] if component else _ontology_regions(capsule)
    touches = list(component['touches']) if component else []
    primary_cap = _primary_cap(capsule)
    acceptance = (spec.get('acceptance') or {}).get('type') if spec else ('correctness' if primary_cap != 'verify' else 'observability')
    return dict(
        capsule=capsule['id'], version=capsule['version'], unit=unit_name(capsule['id']),
        kind='builder' if capsule['builder'] else 'tool',
        change_kind=(component or {}).get('change_kind') or capsule.get('atlas_kind') or 'tool',
        verify=f"{capsule['id']}.{primary_cap}" if primary_cap else '',
        verifiers=[f"{capsule['id']}.{v}" for v in capsule['verifiers']],
        component=comp_name, must_include=must_include,
        features=dict(
            hardware=_hardware(spec, target) if spec else dict(match=None, declared=None, target=None,
                                                               detail='tool capsule (host-independent)'),
            name_match=round(score, 2),
            acceptance=acceptance,
            slices=capsule['slices'],
            regions=regions, files=len(touches), touches=touches))


def unit_components(units, catalog=None):
    """{unit: component-like {touches, modifies_region}}: a two-capsule unit changes the union."""
    capsules = (catalog or plan_catalog.load())['capsules']
    result = {}
    for unit, spec in units.items():
        cap_ids = spec['capsules'].values() if isinstance(spec.get('capsules'), dict) else spec.get('capsules', [])
        parts = [capsules[c]['component'] for c in cap_ids if c in capsules and capsules[c]['component']]
        result[unit] = dict(touches=sorted({f for p in parts for f in p['touches']}),
                            modifies_region=sorted({r for p in parts for r in p['modifies_region']}))
    return result


def interference(units):
    """Pairwise shared files and regions of the units' components; weight = files + regions."""
    rows, names = [], sorted(units)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            files = sorted(set(units[a]['touches']) & set(units[b]['touches']))
            regions = sorted(set(units[a]['modifies_region']) & set(units[b]['modifies_region']))
            if files or regions:
                rows.append(dict(a=a, b=b, files=files, regions=regions, weight=len(files) + len(regions)))
    return sorted(rows, key=lambda r: (-r['weight'], r['a'], r['b']))


def merge_options(unit_ids, pairs):
    """Merge structures over the diff units: each is a list of stages, the last one final."""
    units = sorted(unit_ids)
    if len(units) < 2:
        return {}
    weight = {frozenset((p['a'], p['b'])): p['weight'] for p in pairs}
    options = {'M1': dict(summary='One merge of every change.', stages=[dict(id='combine', members=units)])}
    parent = {u: u for u in units}

    def root(u):
        while parent[u] != u:
            u = parent[u]
        return u

    for pair in pairs:
        if pair['weight'] >= CLUSTER_WEIGHT and pair['a'] in parent and pair['b'] in parent:
            parent[root(pair['a'])] = root(pair['b'])
    clusters = {}
    for unit in units:
        clusters.setdefault(root(unit), []).append(unit)
    heavy = sorted((sorted(c) for c in clusters.values() if len(c) > 1), key=lambda c: (-len(c), c))
    if heavy and not (len(heavy) == 1 and len(heavy[0]) == len(units)):
        stages = [dict(id=f'merge_{i + 1}', members=cluster) for i, cluster in enumerate(heavy)]
        rest = [u for u in units if not any(u in c for c in heavy)]
        stages.append(dict(id='combine', members=[s['id'] for s in stages] + rest))
        options['M2'] = dict(summary=f'Merge the heavily interfering clusters first (weight >= {CLUSTER_WEIGHT}), '
                                     'then the rest.', stages=stages)
    if len(units) > 2:
        first = max(((a, b) for i, a in enumerate(units) for b in units[i + 1:]),
                    key=lambda p: (weight.get(frozenset(p), 0), p))
        merged, stages = list(first), [dict(id='merge_1', members=list(first))]
        while len(merged) < len(units):
            nxt = max((u for u in units if u not in merged),
                      key=lambda u: (sum(weight.get(frozenset((u, m)), 0) for m in merged), u))
            merged.append(nxt)
            stages.append(dict(id=f'merge_{len(stages) + 1}', members=[stages[-1]['id'], nxt]))
        stages[-1]['id'] = 'combine'
        options['M3'] = dict(summary='Add one change at a time, most interfering first; each merge reviewed.', stages=stages)
    return options


def _revision_matches(base, engine):
    if not engine or engine == 'HEAD' or not base:
        return True
    return base == engine or engine.startswith(base) or base.startswith(engine)


def _strip_negative_clauses(text: str) -> str:
    """Remove 'without enabling ...' / 'remain inactive' negative clauses before feature detection."""
    cleaned = re.sub(r'\bwithout\s+(?:enabling\s+)?[^,.;\n]+', ' ', text or '', flags=re.IGNORECASE)
    cleaned = re.sub(r'\bwhile\s+[^,.;\n]*\bremain(?:s)?\s+inactive\b[^,.;\n]*', ' ', cleaned, flags=re.IGNORECASE)
    return cleaned


def _linked_obligations(part_spec: dict, change_term: dict, obligations: list[dict], all_part_names: set[str] | None = None) -> list[dict]:
    """Identify task obligations specifically tied to one ``changed`` scope part."""
    part = str(part_spec.get('node_type') or '')
    part_low = part.lower()
    other_parts = {p.lower() for p in (all_part_names or set()) if p and p.lower() != part_low}
    pchange = part_spec.get('change') if isinstance(part_spec.get('change'), dict) else {}
    form_added = str(pchange.get('form_added') or change_term.get('form_added') or '').lower()
    takes_need = str(pchange.get('takes_from_need') or '').lower()
    key_terms = _tokens(' '.join([
        part_low.replace('-', ' '),
        form_added,
        str(pchange.get('takes') or ''),
        takes_need.replace('-', ' '),
        str(part_spec.get('why') or ''),
    ])) - {'list', 'absent', 'blocks', 'requests', 'existing', 'cache', 'memory', 'timing', 'counts'}

    matched: list[dict] = []
    for ob in obligations:
        if not isinstance(ob, dict):
            continue
        oid = str(ob.get('id') or '')
        stmt = str(ob.get('statement') or '')
        stmt_low = stmt.lower()
        pos_low = _strip_negative_clauses(stmt_low)
        ob_from = ob.get('from') if isinstance(ob.get('from'), dict) else {}
        from_part = str(ob_from.get('part') or '').lower()
        from_item = str(ob_from.get('item') or '')
        vb = str(ob.get('verifiable_by') or '').lower()

        is_hit = False
        if from_part and from_part == part_low:
            is_hit = True
        elif part_low and part_low in stmt_low:
            is_hit = True
        elif takes_need and takes_need in stmt_low and part_low == 'residency-policy':
            is_hit = True
        elif vb and any(t in vb for t in _PART_DOMAIN_SYNONYMS.get(part_low, _tokens(part_low.replace('-', ' ')))):
            is_hit = True
        elif ob.get('form') in {'provide', 'bound', 'invariant'} and from_item in {'SOURCE', 'OPT-ON', ''} and key_terms:
            stmt_toks = _tokens(pos_low.replace('-', ' '))
            overlap = key_terms & stmt_toks
            min_hits = 1 if from_item == 'OPT-ON' and ('preload' in ' '.join(overlap) or part_low.split('-')[0] in overlap) else 2
            if len(overlap) >= min_hits or (takes_need and takes_need.replace('-', ' ') in pos_low):
                is_hit = True
        if is_hit:
            other_arm_markers = [
                m for m in ('on-preload', 'on-prefetch', 'on-telemetry')
                if not part_low.startswith(m.removeprefix('on-')) and not m.endswith(part_low.split('-')[0])
            ]
            mentions_other = any(op in stmt_low for op in other_parts) or any(m in stmt_low for m in other_arm_markers)
            single_part = (from_part == part_low) or (part_low in stmt_low and not mentions_other and from_item != 'OPT-ON')
            matched.append({
                'id': oid,
                'form': str(ob.get('form') or 'provide'),
                'statement': stmt,
                'single_part': single_part,
            })
    return matched


def _requires_offline_preload(part_spec: dict, change_term: dict, obs: list[dict]) -> bool:
    pchange = part_spec.get('change') if isinstance(part_spec.get('change'), dict) else {}
    own_chunks = [
        str(part_spec.get('why') or ''),
        str(pchange.get('form_added') or ''),
        str(pchange.get('takes') or ''),
        str(pchange.get('takes_from_need') or ''),
        str(change_term.get('form_added') or ''),
    ]
    single_ob_chunks = [
        _strip_negative_clauses(str(o.get('statement') or ''))
        for o in obs if o.get('single_part')
    ]
    combined = ' '.join(own_chunks + single_ob_chunks).lower()
    has_preload = any(w in combined for w in ('preload', 'preloading', 'preloaded', 'preloader'))
    has_offline_rank = any(w in combined for w in ('offline', 'ranking', 'n-ranking', 'pre-generation', 'top-k'))
    return has_preload or has_offline_rank


def _nearest_insufficiency(
    capsule: dict,
    prof: dict,
    part_name: str,
    *,
    need_preload: bool,
    rejected_reason: str | None,
) -> str:
    if rejected_reason:
        return rejected_reason
    if not capsule.get('realizable'):
        caps = sorted(capsule.get('capabilities') or {})
        detail = f"Not realizable as a builder/verifier CC (realizable=False, capabilities={caps}, lacks '.verify' builder capability)"
        if 'not eager preloading' in prof['full_low'] or 'cpu fixture scope only' in prof['full_low']:
            detail += "; CPU fixture static warm-set planner only ('not eager preloading', no GPU/runtime execution)."
        return detail
    if need_preload:
        if prof['demand_only']:
            return (
                "Implements demand-only staged slice cache ('Demand-only; least recently used unleased entry'); "
                "lacks offline N-ranking ingestion and pre-generation expert preloading into the cache."
            )
        if prof['placement_override']:
            return (
                "Implements static offline tensor-buffer placement overrides (--placement-plan), "
                "not runtime expert cache preloading or residency-policy preload switches."
            )
        return f"Does not implement offline-ranked pre-generation expert preloading required by {part_name}."
    return f"Domain/capability does not cover requested {part_name} behavior."


def _capsule_scope_incompatibility(
    capsule_id: str,
    profile: dict,
    task_input: dict,
    query_text: str = '',
) -> str | None:
    """Reject model-family- or toolchain-specific builder CCs that do not match the task's model/request."""
    model = req.model_info(task_input)
    model_fields = ' '.join(
        part for part in (model['name'], model['checkpoint'], model['description']) if part
    ).strip()
    # Check model-family affinity strictly against subject.model; only fall back to objective_text
    # when subject.model carries no identifying fields, so cross-model prose ("beat Granite/MiMo")
    # cannot bypass H6 on an LFM2.5 or Qwen contract.
    model_identity_blob = (model_fields or req.objective_text(task_input)).lower()
    model_alpha = _alpha_tokens(model_identity_blob)

    declared_families = tuple(profile.get('declared_model_families') or ())
    if declared_families:
        matched_family = any(
            (fam in model_alpha)
            or bool(re.search(rf'(?<![a-z0-9]){re.escape(fam)}(?![a-z0-9])', model_identity_blob))
            for fam in declared_families
        )
        if not matched_family:
            fams_text = '/'.join(declared_families)
            label = profile.get('scope_label') or capsule_id
            return (
                f"{capsule_id} is scoped to {fams_text} ({label}); "
                f"task model is {model['name'] or 'unspecified'}"
            )

    if profile.get('is_rust_workbench'):
        task_blob = ' '.join([model_identity_blob, req.objective_text(task_input), query_text or '']).lower()
        task_words = set(re.findall(r'[a-z0-9_]+', task_blob))
        if not any(tok in task_words or tok in task_blob for tok in _RUST_OPT_IN_TOKENS):
            return (
                f"{capsule_id} builds a Rust ggml-cpu staticlib (AI4R_RUST_ENGINE) "
                "and requires an explicit Rust request"
            )
    return None


def _rank_open_means_candidates(
    task_input: dict,
    candidates: list[dict],
    profiles: dict[str, dict],
) -> list[dict]:
    """Rank eligible implementation means for an ``open-means`` (``improve`` / ``enable``) contract."""
    obj_info = req.objective_info(task_input)
    obj_kind = str(obj_info.get('kind') or '').strip().lower()
    obj_text = req.objective_text(task_input).lower()
    model = req.model_info(task_input)
    meas = req.measurement_info(task_input)
    _, relied_on_parts, _ = req.scope_parts(task_input)
    relied_locked = {str(p.get('node_type') or '').lower() for p in relied_on_parts if p.get('node_type')}
    misfits = req.misfit_info(task_input)
    has_mem_misfit = bool(misfits)
    has_moe_misfit = any('expert' in str(m.get('summary') or '').lower() for m in misfits) or 'moe' in obj_text or 'mimo' in obj_text

    model_blob = ' '.join([
        model['name'], model['description'], model['checkpoint'], model['format'], obj_text,
    ]).lower()
    workload_def = str((meas.get('workload') or {}).get('definition') or '').lower()
    prompt_cache_off = 'prompt cache off' in workload_def and 'prefix' not in obj_text
    req_toks = _tokens(obj_text)
    source_only = req.delivery_info(task_input)['source_only']

    ranked: list[tuple[float, dict]] = []
    for cand in candidates:
        cid = cand['capsule']
        if cid.startswith('factory.') or cid.startswith('analysis.'):
            continue
        # A launcher or conversion tool cannot author an open-ended source delivery.
        if source_only and cand['kind'] != 'builder':
            continue
        acc = cand['features'].get('acceptance')
        prof = profiles.get(cid) or {}
        head_toks = prof.get('head_tokens') or set()

        # Observability-only capsules cannot satisfy an improve objective on their own.
        if obj_kind == 'improve' and (acc == 'observability' or cid.startswith('observability.')):
            continue
        # Format-enablement converters/readers/scale-wiring belong to enable/change unless conversion/reader is explicitly requested.
        if obj_kind == 'improve' and cid in {'weights.build_muse_nvfp4_reader', 'weights.build_expert_scale_wiring'} and not any(
            k in obj_text for k in ('safetensors', 'convert', 'reader', 'ingest', 'scale wiring')
        ):
            continue
        if cid == 'weights.build_muse_nvfp4_reader' and not ('muse' in model_blob and 'nvfp4' in model_blob):
            continue
        if cid == 'weights.build_expert_scale_wiring' and not any(
            k in model_blob for k in ('nvfp4', '.scale', 'scale wiring', 'expert scale')
        ):
            continue
        if cid == 'backend.build_cpu_weight_repack' and not any(k in model_blob for k in ('iq2_xxs', 'mxfp4', 'repack')):
            continue
        if cid == 'decode.build_speculative_decoder' and not any(
            k in model_blob for k in ('speculative', 'drafter', 'draft')
        ):
            continue
        if cid == 'weights.build_expert_precision_bank' and not any(
            k in model_blob for k in ('precision_bank', 'expert_precision', 'hot bank', 'mixed precision')
        ):
            continue
        if obj_kind == 'improve' and cid == 'weights.build_weight_pack_compiler' and not any(
            k in obj_text for k in ('quantiz', 'requantiz', 'q2_k', 'weight pack', 'pack compiler')
        ):
            continue
        if cid == 'backend.build_cpu_weight_repack' and not any(
            k in model_blob for k in ('iq2_xxs', 'iq2')
        ):
            continue
        if prompt_cache_off and cid == 'memory.build_prefix_state_cache':
            continue
        if _capsule_scope_incompatibility(cid, prof, task_input):
            continue

        id_toks = prof.get('identity_tokens') or head_toks
        matching_node_types = sorted(
            nt for nt, syns in _PART_DOMAIN_SYNONYMS.items()
            if syns & id_toks
        )
        non_locked_nts = [nt for nt in matching_node_types if nt not in relied_locked]
        if matching_node_types and not non_locked_nts:
            continue

        comp_toks = _tokens(cid.rsplit('.', 1)[-1].removeprefix('build_').replace('_', ' '))
        score = float(cand['features'].get('name_match') or 0.0) * 3.0
        score += 3.0 * len(req_toks & comp_toks) + 1.0 * len(req_toks & head_toks)
        if 'placement' in obj_text and 'placement' in comp_toks:
            score += 5.0
        if any(w in obj_text for w in ('cach', 'residen')) and ('cache' in comp_toks or 'residency' in comp_toks):
            score += 5.0
        if any(w in obj_text for w in ('schedul', 'batch', 'prefill', 'ttft', 'infer')) and (
            {'batch', 'layout', 'mapper', 'predictor', 'placement', 'cache', 'workspace'} & comp_toks
        ):
            score += 3.5
        if (has_moe_misfit or has_mem_misfit) and ({'expert', 'placement', 'workspace', 'cache', 'host'} & comp_toks):
            score += 2.5
        if acc == 'performance':
            score += 1.5
        elif acc == 'prerequisite':
            score += 1.0
        if cand['features']['hardware']['match'] is True:
            score += 0.5

        ranked.append((
            score,
            {
                'capsule': cid,
                'unit': cand['unit'],
                'kind': cand['kind'],
                'acceptance': acc,
                'node_types': non_locked_nts or matching_node_types,
                'score': round(score, 2),
                'hardware_risk': (
                    None if cand['features']['hardware']['match'] is not False
                    else cand['features']['hardware']['detail']
                ),
            },
        ))

    ranked.sort(key=lambda pair: (-pair[0], pair[1]['capsule']))
    return [row for _, row in ranked]


def resolve_task_ccs(task_input: dict, catalog: dict, candidates: list[dict], rejected_by_cap: dict[str, dict]) -> dict:
    """Resolve required task capabilities purely from ``intent.contract/2`` against the live catalog."""
    pure_build = req.is_pure_build_or_delivery_task(task_input)
    open_means = req.is_open_means_task(task_input)
    obj_kind = str(req.objective_info(task_input).get('kind') or '').strip().lower()
    changed_parts, _, _ = req.scope_parts(task_input)
    terms = req.objective_terms(task_input)
    term_by_part = {str(t.get('part') or ''): t for t in terms}
    obligations = req.obligations_list(task_input)
    by_cap_cand = {c['capsule']: c for c in candidates}
    all_capsules = sorted(catalog['capsules'].values(), key=lambda c: c['id'])
    specs = {c['id']: (_component_spec(c) if c['builder'] else {}) for c in all_capsules}
    profiles = {c['id']: _capsule_profile(c, specs[c['id']]) for c in all_capsules}

    req_parts: list[dict] = list(changed_parts)
    seen_p = {str(p.get('node_type')) for p in req_parts if p.get('node_type')}
    for t in terms:
        pname = str(t.get('part') or '')
        if pname and pname not in seen_p:
            seen_p.add(pname)
            entry = {'node_type': pname, 'role': 'changed', 'change': {'form_added': t.get('form_added', '')}}
            if isinstance(t.get('optional'), bool):
                entry['optional'] = t['optional']
            if isinstance(t.get('required'), bool):
                entry['required'] = t['required']
            req_parts.append(entry)

    resolved: list[dict] = []
    gaps: list[dict] = []
    optional_gaps: list[dict] = []
    part_to_capsule: dict[str, str] = {}
    used_caps: set[str] = set()
    open_means_candidates = _rank_open_means_candidates(task_input, candidates, profiles) if open_means else []
    if open_means and not open_means_candidates:
        gaps.append({
            'part': 'open-means',
            'requested_feature': obj_kind or 'open-means',
            'change': {},
            'required_behavior': req.objective_text(task_input),
            'obligations': [str(o.get('id') or '') for o in obligations if o.get('id')],
            'obligation_details': [],
            'nearest_existing_ccs': [],
        })

    for pspec in req_parts:
        pname = str(pspec.get('node_type') or 'task')
        pname_low = pname.lower()
        cterm = term_by_part.get(pname, {})
        is_optional = req.is_part_optional(pspec, cterm)
        linked_obs = _linked_obligations(pspec, cterm, obligations, all_part_names=seen_p)
        need_preload = _requires_offline_preload(pspec, cterm, linked_obs)
        pchange = pspec.get('change') if isinstance(pspec.get('change'), dict) else {}

        core_part_toks = _tokens(pname_low.replace('-', ' ')) - GENERIC_PART_WORDS
        domain_syns = set(_PART_DOMAIN_SYNONYMS.get(pname_low, set()))
        if pname_low == 'residency-policy' and not need_preload:
            domain_syns -= {'preload', 'preloader', 'preloaded', 'ranking'}
        feature_toks = _tokens(' '.join([
            str(pchange.get('form_added') or cterm.get('form_added') or ''),
            str(pspec.get('why') or ''),
            str(pchange.get('takes') or ''),
        ]))
        is_known_part = pname_low in _PART_DOMAIN_SYNONYMS or pname_low == 'task-objective'

        best_score = -1.0
        best_cand = None
        nearest_rows: list[tuple[float, dict]] = []

        for cap in all_capsules:
            cid = cap['id']
            prof = profiles[cid]
            rej = rejected_by_cap.get(cid)
            rej_reason = f"Rejected by hard filter {rej['rule']}: {rej['reason']}" if rej else None

            head_hits = prof['head_tokens'] & (core_part_toks | domain_syns | feature_toks)
            body_hits = prof['all_tokens'] & (core_part_toks | domain_syns | feature_toks)
            syn_head_hits = prof['head_tokens'] & (domain_syns if domain_syns else core_part_toks)
            raw_affinity = (3.0 * len(syn_head_hits)) + (1.5 * len(head_hits)) + (0.5 * len(body_hits))

            eligible = cid in by_cap_cand
            capable = eligible and (cap['builder'] or bool(cap.get('verifiers')))
            insufficient_reason = None

            if rej_reason:
                capable = False
                insufficient_reason = rej_reason
            elif not cap.get('realizable'):
                capable = False
                insufficient_reason = _nearest_insufficiency(cap, prof, pname, need_preload=need_preload, rejected_reason=None)
            elif need_preload and not prof['offline_preload']:
                capable = False
                insufficient_reason = _nearest_insufficiency(cap, prof, pname, need_preload=need_preload, rejected_reason=None)
            elif pname_low == 'residency-policy' and not need_preload and prof['offline_preload']:
                capable = False
                insufficient_reason = 'Implements offline N-ranking pre-generation preloading; task requests demand-only residency cache without N-ranking.'
            elif not is_known_part and not (core_part_toks & prof['identity_tokens']):
                capable = False
                insufficient_reason = _nearest_insufficiency(cap, prof, pname, need_preload=need_preload, rejected_reason=None)
            elif is_known_part and pname_low != 'task-objective' and not syn_head_hits:
                capable = False
                insufficient_reason = _nearest_insufficiency(cap, prof, pname, need_preload=need_preload, rejected_reason=None)
            elif cid.startswith('factory.') or cid.startswith('analysis.'):
                capable = False
                insufficient_reason = 'Helper/analysis capsule, not an autonomous feature builder.'

            if capable:
                score = raw_affinity
                if cid not in used_caps:
                    score += 0.5
                if need_preload and prof['offline_preload']:
                    score += 5.0
                elif not need_preload and prof['offline_preload']:
                    score -= 4.0
                if by_cap_cand[cid]['features']['hardware']['match'] is True:
                    score += 0.25
                if score > best_score:
                    best_score = score
                    best_cand = by_cap_cand[cid]
            else:
                if raw_affinity > 0 or (pname_low == 'residency-policy' and (
                    'residen' in cid or 'expert_weight_cache' in cid or 'placement' in cid
                )):
                    diag_score = raw_affinity
                    if cid.endswith('build_expert_weight_cache') or cid == 'engine.expert_weight_residency_builder' or cid == 'placement.build_weight_placement_planner':
                        diag_score += 5.0
                    elif cap.get('builder'):
                        diag_score += 2.5
                    elif 'residen' in cid or 'cache' in cid or 'placement' in cid:
                        diag_score += 1.0
                    nearest_rows.append((diag_score, {
                        'capsule': cid,
                        'realizable': bool(cap.get('realizable')),
                        'reason_insufficient': insufficient_reason or f'Insufficient for {pname}',
                    }))

        if best_cand is not None and best_score >= 1.5:
            cid = best_cand['capsule']
            used_caps.add(cid)
            part_to_capsule[pname] = cid
            resolved_entry = {
                'part': pname,
                'status': 'resolved',
                'capsule': cid,
                'unit': best_cand['unit'],
                'kind': best_cand['kind'],
                'change_kind': best_cand['change_kind'],
                'score': round(best_score, 2),
                'obligations': [o['id'] for o in linked_obs],
                'hardware_risk': None if best_cand['features']['hardware']['match'] is not False else best_cand['features']['hardware']['detail'],
                'why': f"Selected {cid} for {pname} from task requirements ({pspec.get('why') or pchange.get('form_added') or req.objective_text(task_input)[:120]}).",
            }
            if is_optional:
                resolved_entry['optional'] = True
            resolved.append(resolved_entry)
        else:
            nearest_rows.sort(key=lambda pair: (-pair[0], pair[1]['capsule']))
            nearest = [row for _, row in nearest_rows[:5]]
            gap_entry = {
                'part': pname,
                'requested_feature': str(pchange.get('form_added') or cterm.get('form_added') or pname),
                'change': dict(pchange) if pchange else {},
                'required_behavior': str(pspec.get('why') or pspec.get('meaning') or req.objective_text(task_input)),
                'obligations': [o['id'] for o in linked_obs],
                'obligation_details': linked_obs,
                'nearest_existing_ccs': nearest,
            }
            if is_optional:
                optional_gaps.append({
                    **gap_entry,
                    'optional': True,
                    'status': 'skipped_optional',
                })
            else:
                gaps.append(gap_entry)

    if pure_build:
        helper_ccs = {
            'inspect': [c for c in ('factory.engine_inspector', 'factory.source_workbench') if c in catalog['capsules']],
            'build': [c for c in ('factory.builder', 'factory.lab_manager') if c in catalog['capsules']],
            'deliver': [c for c in ('factory.lab_manager',) if c in catalog['capsules']],
        }
    else:
        helper_ccs = {
            'inspect': [c for c in ('factory.engine_inspector', 'factory.source_workbench') if c in catalog['capsules']],
            'integrate': [c for c in ('factory.integration_skill', 'factory.source_workbench') if c in catalog['capsules']],
            'merge': [c for c in ('factory.integration_skill', 'factory.source_workbench') if c in catalog['capsules']],
            'build_tool': [c for c in ('engine.precision_lab',) if c in catalog['capsules']],
            'build': [c for c in ('factory.builder', 'factory.lab_manager') if c in catalog['capsules']],
            'deliver': [c for c in ('factory.lab_manager',) if c in catalog['capsules']],
        }

    return {
        'format': 'factory.cc-resolution/1',
        'task_id': req.input_id(task_input),
        'catalog_sha256': catalog['sha256'],
        'selection_mode': 'open_means' if open_means else 'task_driven',
        'no_code_change': pure_build,
        'open_means': open_means,
        'hints_ignored': True,
        'resolved': resolved,
        'resolved_capsules': list(dict.fromkeys(r['capsule'] for r in resolved)),
        'part_to_capsule': part_to_capsule,
        'part_to_unit': {r['part']: r['unit'] for r in resolved},
        'open_means_candidates': open_means_candidates,
        'gaps': gaps,
        'optional_gaps': optional_gaps,
        'skipped_optional_parts': [g['part'] for g in optional_gaps],
        'helper_ccs_by_kind': helper_ccs,
    }


def _policy_contradictions(task_input: dict, allowed: set[str], changed_parts: list[dict], obligations: list[dict]) -> list[str]:
    """Identify true physical/policy contradictions in TaskInput itself (NOT missing CCs)."""
    problems: list[str] = []
    needs_source_change = bool(changed_parts) or any(
        isinstance(o.get('deliverable'), dict) and o['deliverable'].get('kind') == 'source_change'
        for o in obligations
    )
    needs_build_only = (not needs_source_change) and any(
        isinstance(o.get('deliverable'), dict) and o['deliverable'].get('kind') in {'build', 'container'}
        for o in obligations
    )
    if needs_source_change:
        missing_effects = {'workspace.write', 'process.exec'} - allowed
        if missing_effects:
            problems.append(
                f"contradictory execution_constraints: task requires code/build deliverables but allowed_effects {sorted(allowed)} "
                f"forbids {sorted(missing_effects)}"
            )
    elif needs_build_only:
        missing_effects = {'workspace.read', 'process.exec'} - allowed
        if missing_effects:
            problems.append(
                f"contradictory execution_constraints: task requires build deliverables but allowed_effects {sorted(allowed)} "
                f"forbids {sorted(missing_effects)}"
            )
    return problems


def context(task_input, catalog=None, *, cc_lifecycle=None):
    """Task-derived matching and ranking. Advisory CC hints use the full installed catalog."""
    catalog = catalog or plan_catalog.load()
    engine = req.engine_info(task_input)
    model = req.model_info(task_input)
    target = req.target_info(task_input)
    ec = req.constraints_info(task_input)
    changed_parts, relied_on_parts, all_parts = req.scope_parts(task_input)
    stays = req.stays_info(task_input)
    acted_through = req.acted_through_info(task_input)
    withheld = req.withheld_verdicts(task_input)
    misfit = req.misfit_info(task_input)
    ws_resources = req.workspace_resources_info(task_input)
    obligations = req.obligations_list(task_input)
    meas = req.measurement_info(task_input)
    open_data = req.open_info(task_input)
    dinfo = req.delivery_info(task_input)
    pinfo = req.pack_info(task_input)
    prov = req.provenance_info(task_input)
    digests = req.contract_digest(task_input)
    rev = engine['revision']
    stock_rev = prov.get('stock_revision') or ''
    has_parent_lineage = bool(prov.get('parent') and stock_rev)
    allowed = set(ec['allowed_effects'])

    query_parts = [
        req.objective_text(task_input),
        *[f"{c.get('part', '')} {c.get('form_added', '')}" for c in req.objective_terms(task_input)],
        model['name'],
        model['format'],
        model['checkpoint'],
        *[f"{p.get('node_type', '')} {p.get('why', '')} {p.get('meaning', '')}" for p in all_parts],
        *[str(o.get('statement') or '') for o in obligations],
        *ec['operational_notes'],
    ]
    query_text = ' '.join(part for part in query_parts if part)

    candidates, rejected = [], []
    rejected_by_cap: dict[str, dict] = {}
    all_capsules = sorted(catalog['capsules'].values(), key=lambda c: c['id'])
    specs = {c['id']: (_component_spec(c) if c['builder'] else {}) for c in all_capsules}
    profiles = {c['id']: _capsule_profile(c, specs[c['id']]) for c in all_capsules}
    need_ids = {str(n.get('id') or '').lower() for n in open_data.get('needs', [])}
    task_mentions_preload = (
        'n-ranking' in need_ids
        or any(
            w in query_text.lower()
            for w in ('preload', 'preloading', 'preloaded', 'preloader', 'n-ranking', 'offline ranking', 'offline-ranked')
        )
    )

    pure_build = req.is_pure_build_or_delivery_task(task_input)
    for capsule in all_capsules:
        cid = capsule['id']
        if not capsule['realizable']:
            continue
        if pure_build and not cid.startswith('factory.'):
            rej = dict(
                capsule=cid,
                rule='H1',
                reason='scope.parts has no changed engine parts; pure build/delivery task binds only factory build/delivery helpers',
            )
            rejected.append(rej)
            rejected_by_cap[cid] = rej
            continue
        spec = specs[cid]
        if profiles[cid]['offline_preload'] and not task_mentions_preload:
            rej = dict(capsule=cid, rule='H5',
                       reason='requires offline N-ranking calibration input not present in task')
            rejected.append(rej)
            rejected_by_cap[cid] = rej
            continue
        scope_mismatch = _capsule_scope_incompatibility(cid, profiles[cid], task_input, query_text)
        if scope_mismatch:
            rej = dict(capsule=cid, rule='H6', reason=scope_mismatch)
            rejected.append(rej)
            rejected_by_cap[cid] = rej
            continue
        base = (spec.get('base') or {}).get('commit')
        rev_ok = _revision_matches(base, rev) or (has_parent_lineage and _revision_matches(base, stock_rev))
        if not rev_ok:
            rej = dict(capsule=cid, rule='H2',
                       reason=f'built against {base[:9]}, the task pins {rev[:9]}')
            rejected.append(rej)
            rejected_by_cap[cid] = rej
            continue
        cap_name = _primary_cap(capsule)
        needs = set(capsule['capabilities'][cap_name]['changes']) if cap_name else set()
        if needs - allowed:
            rej = dict(capsule=cid, rule='H3',
                       reason=f'{cap_name} needs {sorted(needs - allowed)} beyond the allowed effects')
            rejected.append(rej)
            rejected_by_cap[cid] = rej
            continue
        if cap_name not in (capsule['checker'] or []):
            rej = dict(capsule=cid, rule='checker',
                       reason=f'{cap_name} has no checker-only declaration and usable checker kit')
            rejected.append(rej)
            rejected_by_cap[cid] = rej
            continue
        candidates.append(_candidate(capsule, spec, query_text, target, must_include=False))

    lifecycle_blockers, lifecycle_offers = [], {}
    if cc_lifecycle is not None and req.is_open_means_task(task_input) and not changed_parts:
        from .cc_scorecard import DEFAULT_CAP
        from .final_binding import release_digest
        from .plan_catalog import bound_active_lanes

        if cc_lifecycle['target_profile'] != target.get('profile'):
            raise ValueError('CC lifecycle scorecard targets a different Planner profile')
        eligible = resolve_task_ccs(task_input, catalog, candidates, rejected_by_cap)['open_means_candidates']
        releases = {c['capsule']: release_digest(catalog['capsules'][c['capsule']]['path']) for c in eligible}
        active = set(bound_active_lanes(releases, cc_lifecycle, cap=DEFAULT_CAP))
        candidates = [c for c in candidates if c['capsule'] in active]
        lifecycle_offers = {cc: releases[cc] for cc in sorted(active)}
        if releases and not active:
            lifecycle_blockers = [dict(cc=cc, release=release, state=cc_lifecycle['capsules'][release]['state'])
                                  for cc, release in sorted(releases.items())]

    candidates.sort(key=lambda c: (-c['features']['name_match'], c['capsule']))
    used_units: set[str] = set()
    for cand in sorted(candidates, key=lambda c: c['capsule']):
        base = cand['unit']
        uid = base
        if uid in used_units:
            leaf = re.sub(r'[^a-z0-9_]', '_', cand['capsule'].rsplit('.', 1)[-1].removeprefix('build_').lower()).strip('_')
            if leaf and leaf[0].isalpha() and leaf[:20] not in used_units:
                uid = leaf[:20]
            else:
                idx = 2
                while uid in used_units:
                    suffix = f'_{idx}'
                    uid = base[:20 - len(suffix)] + suffix
                    idx += 1
        used_units.add(uid)
        cand['unit'] = uid
    unrealizable = _policy_contradictions(task_input, allowed, changed_parts, obligations)
    cc_resolution = resolve_task_ccs(task_input, catalog, candidates, rejected_by_cap)
    if lifecycle_blockers:
        cc_resolution['gaps'] = [gap for gap in cc_resolution['gaps'] if gap.get('part') != 'open-means']

    diff_units = {c['unit']: catalog['capsules'][c['capsule']]['component']
                  for c in candidates if c['kind'] == 'builder' and catalog['capsules'][c['capsule']]['component']}
    pairs = interference(diff_units)
    risks = [dict(unit=c['unit'], capsule=c['capsule'], kind='hardware', detail=c['features']['hardware']['detail'])
             for c in candidates if c['features']['hardware']['match'] is False]

    return dict(
        format='factory.plan-selection/1',
        task_id=req.input_id(task_input),
        contract_digest=digests['digest'],
        objective_kind=str(req.objective_info(task_input).get('kind') or '').strip().lower(),
        no_code_change=pure_build,
        open_means=req.is_open_means_task(task_input),
        engine_revision=rev,
        stock_revision=stock_rev,
        engine_description_status=engine['description_status'],
        engine_description_stale=req.is_stale_description_status(engine['description_status']),
        target=target,
        delivery=dinfo,
        model_pack=pinfo,
        provenance=prov,
        comparison_policy=prov['comparison_policy'],
        stock_report_ref=prov['stock_report_ref'],
        shared_stock_policy=prov['shared_stock_policy'],
        defaults_applied=list(dinfo['defaults_applied']),
        subject=dict(engine=engine, model=model, machine=target),
        changed_parts=[p.get('node_type') for p in changed_parts if p.get('node_type')],
        relied_on_parts=[p.get('node_type') for p in relied_on_parts if p.get('node_type')],
        acted_through_parts=acted_through['part_names'],
        acted_through=acted_through,
        stays=stays,
        withheld_verdicts=withheld,
        misfit=misfit,
        workspace_resources=ws_resources,
        obligations=[
            dict(
                id=o['id'],
                form=o['form'],
                judged_by=o.get('judged_by'),
                deliverable_kind=(o.get('deliverable') or {}).get('kind') if isinstance(o.get('deliverable'), dict) else None,
                arms=[str(a) for a in (o.get('arms') or [])],
                depends_on=[str(d) for d in (o.get('depends_on') or [])],
                part=(o.get('from') or {}).get('part') if isinstance(o.get('from'), dict) else None,
                withheld=(o.get('verdict') or {}).get('withheld') if isinstance(o.get('verdict'), dict) else None,
                description=o['statement'],
            )
            for o in obligations
        ],
        arms=[a.get('id') for a in meas['arms'] if a.get('id')],
        observed=list(meas['observed'].keys()),
        open=open_data,
        must_include=[],
        candidates=candidates,
        rejected=rejected,
        unrealizable=unrealizable,
        lifecycle_blockers=lifecycle_blockers, lifecycle_offers=lifecycle_offers,
        missing_capabilities=list(cc_resolution['gaps']),
        optional_missing_capabilities=list(cc_resolution['optional_gaps']),
        cc_resolution=cc_resolution,
        risks=risks,
        interference=pairs,
        merge_options=merge_options(list(diff_units), pairs),
    )
