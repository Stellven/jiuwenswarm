"""Thin deterministic CLI for the `compile-intent` Skill (v5.2).

    python -B intent_compile.py doctor [--ontology DIR] [--target SPEC_ID]
    python -B intent_compile.py ground (--task-dir DIR | --input FILE | --text TEXT) --out-dir DIR [--id ID] [--ontology DIR] [--target SPEC_ID] [--repo URL] [--revision REV] [--doc SPEC ...] [--dataset SPEC ...] [--code-dir SPEC]
    python -B intent_compile.py type <node_type_id> [<id> ...] [--ontology DIR]
    python -B intent_compile.py read-doc --work-dir DIR <doc_id> [--chunk C1[,C2] | --offset N --limit N]
    python -B intent_compile.py check-digest --work-dir DIR --digest FILE [FILE ...] [--strict]
    python -B intent_compile.py verify --work-dir DIR [--ontology DIR] [--target SPEC_ID] [--strict-docs] [--allow-undigested-docs]
    python -B intent_compile.py review-brief --work-dir DIR

Stateless, zero LLM SDK dependency. One <work-dir> holds:
  request.json -> ground.yaml (+ extracted_docs/<doc_id>.chunks.json for long documents,
  with <doc_id>.receipt.json from check-digest and <doc_id>.read.json from read-doc)
  -> decision.yaml (agent-written) -> contract.yaml + check.txt + sheet.txt
"""
import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time

SKILL_ROOT = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = SKILL_ROOT / 'scripts'
REFS_DIR = SKILL_ROOT / 'references'
sys.path.insert(0, str(SCRIPTS_DIR))

DEFAULT_TARGET = 'spec/muse-spark-open-on-dgx-spark/target'
MAX_DELIVERIES = 4096
READ_DOC_DEFAULT_LIMIT = 4000
READ_DOC_MAX_LIMIT = 12000
LOCK_STALE_SECONDS = 10
_REPLACE_ATTEMPTS = 150


def find_default_ontology():
    # Prefer parent directory when living at `system-ontology/compiler/`
    if (SKILL_ROOT.parent / 'ontology' / 'schema.yaml').exists():
        return SKILL_ROOT.parent.resolve()
    # Walk upwards from cwd or skill root to find `system-ontology/`
    for base in [pathlib.Path.cwd(), *SKILL_ROOT.parents]:
        if (base / 'ontology' / 'schema.yaml').exists():
            return base.resolve()
        cand = base / 'system-ontology'
        if (cand / 'ontology' / 'node-types.draft.yaml').exists():
            return cand.resolve()
    return SKILL_ROOT.parent.resolve()


def cmd_doctor(args):
    ok = True
    print(f'Python: {sys.version.split()[0]}')
    for pkg in ('yaml', 'jsonschema'):
        try:
            __import__(pkg)
            print(f'Package {pkg}: ok')
        except ImportError:
            print(f'Package {pkg}: MISSING')
            ok = False

    try:
        __import__('pypdf')
        print('Package pypdf (optional, for .pdf inputs): ok')
    except ImportError:
        print('Package pypdf (optional, for .pdf inputs): MISSING (non-blocking; install pypdf if passing .pdf docs)')

    onto = pathlib.Path(args.ontology).resolve()
    nt_file = onto / 'ontology' / 'node-types.draft.yaml'
    print(f'Ontology dir: {onto} ({"ok" if nt_file.exists() else "MISSING node-types.draft.yaml"})')
    if not nt_file.exists():
        ok = False

    for ref in ('checks.yaml', 'decision.schema.json', 'contract.schema.json', 'task-input.schema.json', 'resource-digest.schema.json'):
        p = REFS_DIR / ref
        print(f'Reference {ref}: {"ok" if p.exists() else "MISSING"}')
        if not p.exists():
            ok = False

    if ok:
        import ground_core as ground
        so_check = ground.load_so_check(onto)
        ws = so_check.Workspace(onto)
        if args.target in ws.objects:
            concl, findings, _ = ground.parse_so_check(ground.run_so_check(onto, args.target, ws=ws))
            schema_findings = [f for f in findings if f['kind'] == 'schema']
            if schema_findings:
                print(f'Target {args.target}: INVALID ({len(schema_findings)} ontology schema findings)')
                for f in schema_findings:
                    print(f"  [schema] {f['path']}: {f['says']}")
                ok = False
            else:
                print(f'Target {args.target}: ok ({concl})')
        else:
            print(f'Target {args.target}: NOT FOUND in workspace')
            ok = False

    print('READY' if ok else 'NOT READY')
    return 0 if ok else 2


def _collect_cli_resources(args, ground):
    cwd = pathlib.Path.cwd().resolve()
    docs = []
    for spec in (args.doc or []):
        d = ground.parse_doc_spec(spec)
        d['_base_dir'] = cwd
        docs.append(d)
    datasets = []
    for spec in (args.dataset or []):
        ds = ground.parse_dataset_spec(spec)
        ds['_base_dir'] = cwd
        datasets.append(ds)
    code_dir = None
    if args.code_dir:
        code_dir = ground.parse_code_dir_spec(args.code_dir)
        code_dir['_base_dir'] = cwd
    return docs, datasets, code_dir


_SO_BINDING_CACHE = {}
_SO_PACKS_CACHE = {}
_SO_SECURITY_CACHE = {}


def _load_sibling_tool(filename, cache, err_msg):
    import importlib.util
    path = (SKILL_ROOT.parent / 'tools' / filename).resolve()
    if not path.is_file():
        raise RuntimeError(err_msg)
    cached = cache.get(path)
    if cached is not None:
        return cached
    stem = filename.removesuffix('.py')
    mod_name = f'_intent_compile_{stem}_{hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]}'
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'Unable to initialize tools/{filename} module spec')
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    cache[path] = mod
    return mod


def _load_so_binding():
    return _load_sibling_tool('so_binding.py', _SO_BINDING_CACHE, 'Unable to load sibling tools/so_binding.py for target binding validation')


def _load_so_packs():
    return _load_sibling_tool('so_packs.py', _SO_PACKS_CACHE, 'Unable to load sibling tools/so_packs.py for pack grounding')


def _parse_cli_json_or_str(raw_val, *, as_policy=False, cli_json=True):
    if raw_val is None or isinstance(raw_val, dict):
        return dict(raw_val) if isinstance(raw_val, dict) else raw_val
    from ground_core import PreflightError
    if not isinstance(raw_val, str):
        raise PreflightError('Compile option must be a string or JSON object')
    s = raw_val.strip()
    if not s:
        return None
    if s.startswith(('{', '[')):
        if not cli_json:
            raise PreflightError('Pass structured options as JSON objects, not encoded strings')
        parsed = json.loads(s)
        if not isinstance(parsed, dict):
            raise PreflightError('Structured compile options require a JSON object')
        return parsed
    return {'mode': s} if as_policy else s


def _validate_delivery_int(val, name, ground):
    if type(val) is not int or not (1 <= val <= MAX_DELIVERIES):
        raise ground.PreflightError(f'{name} must be an integer in 1..{MAX_DELIVERIES}, got {val!r}')
    return val


def _parse_dimension_shape(raw_val, ground, *, from_cli=False):
    if raw_val is None:
        return None
    from grounding_checks import dimension_shape_error
    val = raw_val
    if from_cli:
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise ground.PreflightError('--dimension-shape must be a non-empty CxDxR string or JSON object')
        s = raw_val.strip()
        if s.startswith(('{', '[')):
            try:
                val = json.loads(s)
            except json.JSONDecodeError as exc:
                raise ground.PreflightError(f'invalid JSON for --dimension-shape: {exc.msg}') from exc
        else:
            val = s
    if err := dimension_shape_error(val):
        raise ground.PreflightError(err)
    return dict(val) if isinstance(val, dict) else val


def _parse_parent_winner(raw_val, ground, *, from_cli=False):
    if raw_val is None:
        return None
    from grounding_checks import parent_winner_error
    val = raw_val
    if from_cli:
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise ground.PreflightError('--parent-winner must be a JSON object')
        try:
            val = json.loads(raw_val.strip())
        except json.JSONDecodeError as exc:
            raise ground.PreflightError(f'invalid JSON for --parent-winner: {exc.msg}') from exc
    if err := parent_winner_error(val):
        raise ground.PreflightError(err)
    return dict(val)


def _prepare_pack_grounding(args, raw, so_packs, catalog, ground):
    d = raw if isinstance(raw, dict) else {}
    subj_m = (d.get('subject') or {}).get('model') if isinstance((d.get('subject') or {}).get('model'), dict) else {}
    anchors = d.get('anchors') if isinstance(d.get('anchors'), dict) else {}
    raw_packs = args.pack if args.pack else (d.get('packs') or subj_m.get('packs') or anchors.get('packs'))
    raw_ref = args.reference_pack if args.reference_pack is not None else (d.get('reference_pack') or subj_m.get('reference_pack') or anchors.get('reference_pack'))

    route_res = None
    if raw_packs is not None or raw_ref is not None:
        if args.pack:
            raw_packs = [_parse_cli_json_or_str(item) for item in args.pack]
        if args.reference_pack is not None:
            raw_ref = _parse_cli_json_or_str(args.reference_pack)
        route_res = so_packs.resolve_pack_routes(raw_packs, reference_label=raw_ref, catalog=catalog)
        if not route_res.get('ok'):
            return None, route_res['clarification']

    single_pack_rec = None
    if route_res is None and isinstance((sh := d.get('pack') or d.get('pack_id') or subj_m.get('pack_id')), str) and sh.strip():
        single_pack_rec = so_packs.resolve_pack(sh.strip(), catalog)
        if single_pack_rec is None:
            return None, {'disposition': 'clarification', 'kind': 'unknown_pack', 'ambiguous_fields': ['subject.model.pack_id'],
                          'requested_packs': [sh.strip()], 'available_packs': [p['pack_id'] for p in so_packs.list_packs(catalog)],
                          'detail': f'Requested pack {sh!r} is not in the verified Spark pack catalog.'}

    from grounding_checks import delivery_problems
    deliv_in = dict(d.get('delivery')) if isinstance(d.get('delivery'), dict) else {}
    d_mode = args.delivery_mode or d.get('delivery_mode') or deliv_in.get('mode')
    cli_count = args.delivery_count
    cli_min = args.min_deliveries
    cli_max = args.max_deliveries
    if cli_count is not None:
        _validate_delivery_int(cli_count, '--delivery-count', ground)
        if cli_min is not None:
            _validate_delivery_int(cli_min, '--min-deliveries', ground)
            if cli_min != cli_count:
                raise ground.PreflightError(f'--delivery-count ({cli_count}) conflicts with --min-deliveries ({cli_min})')
        if cli_max is not None:
            _validate_delivery_int(cli_max, '--max-deliveries', ground)
            if cli_max != cli_count:
                raise ground.PreflightError(f'--delivery-count ({cli_count}) conflicts with --max-deliveries ({cli_max})')
    d_count = cli_count if cli_count is not None else (None if (cli_min is not None or cli_max is not None) else d.get('delivery_count'))
    d_min = cli_min if cli_min is not None else d.get('min_deliveries')
    d_max = cli_max if cli_max is not None else d.get('max_deliveries')
    if d_count is not None:
        _validate_delivery_int(d_count, '--delivery-count', ground)
        if d_min is not None:
            _validate_delivery_int(d_min, '--min-deliveries', ground)
            if d_min != d_count:
                raise ground.PreflightError(f'delivery_count ({d_count}) conflicts with min_deliveries ({d_min})')
        if d_max is not None:
            _validate_delivery_int(d_max, '--max-deliveries', ground)
            if d_max != d_count:
                raise ground.PreflightError(f'delivery_count ({d_count}) conflicts with max_deliveries ({d_max})')
        deliv_in.update({'min_deliveries': d_count, 'max_deliveries': d_count})
        deliv_in.setdefault('distinct', True)
    else:
        if d_min is not None:
            deliv_in['min_deliveries'] = _validate_delivery_int(d_min, '--min-deliveries', ground)
        if d_max is not None:
            deliv_in['max_deliveries'] = _validate_delivery_int(d_max, '--max-deliveries', ground)
    if d_mode:
        deliv_in['mode'] = d_mode
    if deliv_in:
        if d_errs := delivery_problems(deliv_in):
            raise ground.PreflightError(f'{d_errs[0][0]}: {d_errs[0][1]}')
    if route_res:
        n_packs = len(route_res['packs'])
        if d_count is not None and d_count != n_packs:
            return None, {'disposition': 'clarification', 'kind': 'delivery_pack_count_mismatch', 'ambiguous_fields': ['delivery', 'subject.model.packs'],
                          'requested_packs': [p['pack_id'] for p in route_res['packs']], 'delivery_count': d_count,
                          'detail': f'Requested delivery count {d_count} disagrees with {n_packs} resolved pack route(s).'}
        if deliv_in and (
            (deliv_in.get('min_deliveries') is not None and n_packs < deliv_in['min_deliveries'])
            or (deliv_in.get('max_deliveries') is not None and n_packs > deliv_in['max_deliveries'])
        ):
            return None, {'disposition': 'clarification', 'kind': 'delivery_pack_count_mismatch', 'ambiguous_fields': ['delivery', 'subject.model.packs'],
                          'requested_packs': [p['pack_id'] for p in route_res['packs']], 'delivery': dict(deliv_in),
                          'detail': f'Resolved pack route count {n_packs} falls outside requested delivery range {deliv_in.get("min_deliveries", 1)}..{deliv_in.get("max_deliveries", n_packs)}.'}
    return {'route_res': route_res, 'single_pack_rec': single_pack_rec, 'delivery': deliv_in or None}, None


def _extract_request_intent_text(raw):
    if isinstance(raw, str):
        return raw.strip()
    if not isinstance(raw, dict):
        return ''
    parts = []

    def append_field(val, keys=('name', 'id')):
        if isinstance(val, str):
            parts.append(val)
        elif isinstance(val, dict):
            for k in keys:
                if isinstance(val.get(k), str):
                    parts.append(val[k])

    intent = raw.get('intent')
    if isinstance(intent, dict):
        if isinstance(intent.get('goal'), str):
            parts.append(intent['goal'])
        outcomes = intent.get('desired_outcomes')
        if isinstance(outcomes, list):
            parts.extend(o for o in outcomes if isinstance(o, str))
    for key in ('description', 'objective'):
        if isinstance(raw.get(key), str):
            parts.append(raw[key])
    for parent_key in ('subject', 'target'):
        parent = raw.get(parent_key)
        if isinstance(parent, dict):
            append_field(parent.get('model'), ('name', 'checkpoint', 'pack', 'id'))
            append_field(parent.get('machine'))
            append_field(parent.get('hardware'))
    return '; '.join(p.strip() for p in parts if p and p.strip())


def _extract_structured_model_hint(raw):
    if not isinstance(raw, dict):
        return ''
    for parent_key in ('subject', 'target'):
        parent = raw.get(parent_key)
        if not isinstance(parent, dict):
            continue
        model = parent.get('model')
        if isinstance(model, str) and model.strip():
            return model.strip()
        if isinstance(model, dict):
            for key in ('name', 'id'):
                val = model.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ''


def _resolve_target_binding(args, raw, ws, ground, *, pack_ctx=None, so_packs=None, catalog=None):
    """Resolve target spec and fail closed with a typed clarification dict on any model/pack mismatch."""
    explicit_tid = args.target
    if not explicit_tid and isinstance(raw, dict) and raw.get('schema') == 'intent.task-input/1':
        explicit_tid = (raw.get('anchors') or {}).get('target_spec')
    route_res = (pack_ctx or {}).get('route_res')
    single_rec = (pack_ctx or {}).get('single_pack_rec')
    if not explicit_tid and route_res and route_res.get('reference_pack'):
        rp_id = route_res['reference_pack']['pack_id']
        rp_cat = (catalog or {}).get('packs', {}).get(rp_id, {})
        if rp_cat.get('target_id') in ws.objects:
            explicit_tid = rp_cat['target_id']
    elif not explicit_tid and single_rec:
        sp_cat = (catalog or {}).get('packs', {}).get(single_rec['pack_id'], {})
        if sp_cat.get('target_id') in ws.objects:
            explicit_tid = sp_cat['target_id']

    if explicit_tid and explicit_tid not in ws.objects:
        raise ground.PreflightError(f'unknown target {explicit_tid}')

    so_binding = _load_so_binding()
    b_catalog = so_binding.build_binding_catalog(ws)
    if explicit_tid and explicit_tid not in b_catalog['targets_by_id']:
        return explicit_tid, None

    req_text = _extract_request_intent_text(raw)
    if route_res and catalog:
        req_text = so_packs.mask_pack_aliases_in_text(req_text, route_res['packs'], catalog, ref_pack=route_res.get('reference_pack'))
    hints = {}
    if explicit_tid:
        hints['target'] = explicit_tid
    model_hint = _extract_structured_model_hint(raw)
    if model_hint:
        hints['model'] = model_hint
    res = so_binding.resolve_target_binding(
        req_text,
        hints,
        {},
        b_catalog,
        default_target_id=None if explicit_tid else DEFAULT_TARGET,
    )
    clarification = res.to_clarification()
    if clarification is not None:
        return None, clarification
    assert res.target is not None
    # Verify every explicit Run 3 / single catalog pack belongs to the resolved target model family.
    packs_to_check = [
        *(route_res['packs'] if route_res else []),
        *([route_res['reference_pack']] if route_res and route_res.get('reference_pack') else []),
        *([single_rec] if single_rec else []),
    ]
    for rec in packs_to_check:
        catalog_entry = (catalog or {}).get('packs', {}).get(rec['pack_id']) or {}
        cat_tid = catalog_entry.get('target_id')
        detail = None
        if (cat_tid and cat_tid != res.target['id'] and
                ws.objects.get(cat_tid, {}).get('given') != ws.objects[res.target['id']].get('given')):
            detail = f'Pack {rec["pack_id"]!r} is bound to {cat_tid!r}, not {res.target["id"]!r}.'
        elif isinstance(pack_label := catalog_entry.get('label'), str) and pack_label.strip():
            lbl_res = so_binding.resolve_target_binding(pack_label, {'target': res.target['id']}, {}, b_catalog)
            if (lbl_res.status == 'mismatch' and (lbl_res.mismatch or {}).get('kind') == 'model_mismatch') or lbl_res.status == 'unknown':
                detail = f'Pack {rec["pack_id"]!r} ({pack_label}) does not match target {res.target["id"]!r}.'
        if detail:
            return None, {
                'disposition': 'clarification', 'kind': 'pack_mismatch',
                'ambiguous_fields': ['target', 'subject.model.pack'],
                'requested_packs': [rec['pack_id']], 'target_id': res.target['id'], 'detail': detail,
            }
    return res.target['id'], None


def _build_grounding_payload(args, raw, target_id, target_obj, pack_ctx, so_packs, catalog, ground):
    d = raw if isinstance(raw, dict) else {}
    subj = d.get('subject') if isinstance(d.get('subject'), dict) else {}
    subj_e = subj.get('engine') if isinstance(subj.get('engine'), dict) else {}
    subj_m = subj.get('machine') if isinstance(subj.get('machine'), dict) else {}
    rprov = d.get('provenance') if isinstance(d.get('provenance'), dict) else {}
    rmeas = d.get('measurement') if isinstance(d.get('measurement'), dict) else {}
    anchors = d.get('anchors') if isinstance(d.get('anchors'), dict) else {}
    anch_e = anchors.get('engine') if isinstance(anchors.get('engine'), dict) else {}
    tgt_d = d.get('target') if isinstance(d.get('target'), dict) else {}

    payload = {}
    route_res, single_rec = (pack_ctx or {}).get('route_res'), (pack_ctx or {}).get('single_pack_rec')
    if route_res is None and single_rec is None:
        single_rec = so_packs.resolve_pack(target_id, catalog) or so_packs.resolve_pack(target_obj['given']['model'], catalog)

    pt = str(
        args.physical_target or d.get('physical_target') or subj_m.get('physical_target')
        or tgt_d.get('physical_target') or anchors.get('physical_target')
        or ((route_res.get('reference_pack') or route_res['packs'][0]).get('physical_target') if route_res else '')
        or (single_rec.get('physical_target') if single_rec else '') or ''
    ).strip()
    if pt:
        payload['physical_target'] = pt

    if route_res:
        def _pack_view(rec, **extra):
            return {
                'pack_id': rec['pack_id'], 'label': rec['label'], 'quant': rec['quant'], 'recipe': rec['recipe'],
                'manifest_sha256': rec['manifest_sha256'], 'verified_pack_identity': rec['verified_pack_identity'],
                'physical_target': pt or rec['physical_target'], 'total_bytes': rec['total_bytes'],
                'files': list(rec['files']), **({'arm': rec['arm']} if rec.get('arm') else {}), **extra,
            }
        payload['packs'] = [_pack_view(r) for r in route_res['packs']]
        if route_res.get('reference_pack'):
            payload['reference_pack'] = _pack_view(route_res['reference_pack'], role='cross_quant_reference')
        payload['model'] = {'packs': payload['packs'], **({'reference_pack': payload['reference_pack']} if 'reference_pack' in payload else {})}
    elif single_rec:
        payload['model'] = {
            'pack_id': single_rec['pack_id'], 'quant': single_rec['quant'], 'recipe': single_rec['recipe'],
            'pack_manifest_sha256': single_rec['manifest_sha256'], 'verified_pack_identity': single_rec['verified_pack_identity'],
            'total_bytes': single_rec['total_bytes'], 'files': list(single_rec['files']),
        }

    parent_in = dict(rprov.get('parent')) if isinstance(rprov.get('parent'), dict) else (dict(d['parent']) if isinstance(d.get('parent'), dict) else {})
    for fv, pk in ((args.parent_commit or d.get('parent_commit'), 'commit'), (args.parent_run or d.get('parent_run'), 'run_id'),
                   (args.parent_tree or d.get('parent_tree'), 'tree'), (args.parent_engine_identity or d.get('parent_engine_identity'), 'engine_identity')):
        if fv:
            parent_in[pk] = str(fv).strip()
    if (pr_raw := args.parent_report_ref if args.parent_report_ref is not None else d.get('parent_report_ref')) is not None:
        parent_in['report_ref'] = _parse_cli_json_or_str(pr_raw, cli_json=args.parent_report_ref is not None)
    stock_rev = str(rprov.get('stock_revision') or d.get('stock_revision') or subj_e.get('stock_revision') or anch_e.get('stock_revision') or '').strip()
    prov = {k: v for k, v in (('stock_revision', stock_rev), ('parent', parent_in),
                              ('derived_from', rprov.get('derived_from') if 'derived_from' in rprov else d.get('derived_from'))) if v}
    if prov:
        payload['provenance'] = prov

    meas_out = {}
    if (srr := args.stock_report_ref if args.stock_report_ref is not None else (rmeas.get('stock_report_ref') or d.get('stock_report_ref') or rprov.get('stock_report_ref'))) is not None:
        meas_out['stock_report_ref'] = _parse_cli_json_or_str(srr, cli_json=args.stock_report_ref is not None)
    if (ssp := args.shared_stock_policy if args.shared_stock_policy is not None else (rmeas.get('shared_stock_policy') or d.get('shared_stock_policy') or rprov.get('shared_stock_policy'))) is not None:
        meas_out['shared_stock_policy'] = _parse_cli_json_or_str(ssp, as_policy=True, cli_json=args.shared_stock_policy is not None)
    if meas_out:
        payload['measurement'] = meas_out
    if raw_feats := (d.get('features') or ((d.get('objective') or {}).get('features') if isinstance(d.get('objective'), dict) else None) or ((d.get('intent') or {}).get('features') if isinstance(d.get('intent'), dict) else None)):
        payload['features'] = list(raw_feats)
    if (pack_ctx or {}).get('delivery'):
        payload['delivery'] = dict(pack_ctx['delivery'])
    raw_ec = d.get('execution_constraints') if isinstance(d.get('execution_constraints'), dict) else {}
    raw_c = d.get('constraints') if isinstance(d.get('constraints'), dict) else {}
    raw_gec = (d.get('grounding') or {}).get('execution_constraints') if isinstance(d.get('grounding'), dict) and isinstance((d.get('grounding') or {}).get('execution_constraints'), dict) else {}
    dim_raw = (
        args.dimension_shape if args.dimension_shape is not None else (
            d['dimension_shape'] if 'dimension_shape' in d else (
                raw_ec['dimension_shape'] if 'dimension_shape' in raw_ec else (
                    raw_c['dimension_shape'] if 'dimension_shape' in raw_c else raw_gec.get('dimension_shape')
                )
            )
        )
    )
    pw_raw = (
        args.parent_winner if args.parent_winner is not None else (
            d['parent_winner'] if 'parent_winner' in d else (
                raw_ec['parent_winner'] if 'parent_winner' in raw_ec else (
                    raw_c['parent_winner'] if 'parent_winner' in raw_c else raw_gec.get('parent_winner')
                )
            )
        )
    )
    exec_c_out = {}
    if dim_raw is not None:
        exec_c_out['dimension_shape'] = _parse_dimension_shape(dim_raw, ground, from_cli=args.dimension_shape is not None)
    if pw_raw is not None:
        exec_c_out['parent_winner'] = _parse_parent_winner(pw_raw, ground, from_cli=args.parent_winner is not None)
    if exec_c_out:
        payload['execution_constraints'] = exec_c_out
    if payload:
        security = _load_sibling_tool('so_security.py', _SO_SECURITY_CACHE, 'Missing grounding path validator')
        if security.contains_host_path(payload):
            raise ground.PreflightError('grounding payload contains a host path')
    return payload


def cmd_ground(args):
    import ground_core as ground

    onto = pathlib.Path(args.ontology).resolve()
    work = pathlib.Path(args.out_dir).resolve()

    so_check = ground.load_so_check(onto)
    ws = so_check.Workspace(onto)

    raw = None
    base_dir = pathlib.Path.cwd().resolve()
    inferred_id = args.id
    task_resources = {}

    try:
        if args.task_dir:
            tdir = pathlib.Path(args.task_dir).resolve()
            if not tdir.is_dir():
                raise ground.PreflightError(f'--task-dir does not exist or is not a directory: {args.task_dir}')
            task_json = tdir / 'task.json'
            if not task_json.is_file():
                raise ground.PreflightError(f'missing task.json inside --task-dir: {tdir.name}')
            raw = json.loads(task_json.read_text(encoding='utf-8'))
            base_dir = tdir
            if raw.get('schema') == 'intent.task-input/1' or (raw.get('format') != 'factory.task-input/1' and 'description' not in raw):
                ground.validate_task_input(raw)
            if 'resources' not in raw or raw.get('resources') is None:
                task_resources = ground.discover_task_dir_resources(tdir)
            else:
                task_resources = dict(raw.get('resources') or {})
        elif args.input:
            raw_path = pathlib.Path(args.input).resolve()
            if not raw_path.is_file():
                raise ground.PreflightError(f'--input file not found: {args.input}')
            raw = json.loads(raw_path.read_text(encoding='utf-8'))
            base_dir = raw_path.parent
            if raw.get('schema') == 'intent.task-input/1':
                ground.validate_task_input(raw)
                task_resources = dict(raw.get('resources') or {})
            else:
                fallback_slug = re.sub(r'[^a-z0-9-]+', '-', raw_path.stem.lower()).strip('-') or 'request'
                inferred_id = args.id or (None if raw.get('requirements_id') else fallback_slug)
        else:
            raw = args.text

        ground.check_request_prose(raw)

        so_packs = _load_so_packs()
        pack_catalog = so_packs.load_pack_catalog()
        grounding_input = raw
        if isinstance(raw, dict) and raw.get('schema') == 'intent.task-input/1':
            grounding_input = {**raw, **raw.get('compile_options', {})}
        pack_ctx, pack_clarification = _prepare_pack_grounding(args, grounding_input, so_packs, pack_catalog, ground)
        if pack_clarification is not None:
            print(json.dumps(pack_clarification, indent=2, ensure_ascii=False), file=sys.stderr)
            return 2

        target_id, clarification = _resolve_target_binding(args, raw, ws, ground, pack_ctx=pack_ctx, so_packs=so_packs, catalog=pack_catalog)
        if clarification is not None:
            print(json.dumps(clarification, indent=2, ensure_ascii=False), file=sys.stderr)
            return 2

        target_obj = ws.objects[target_id]
        grounding_payload = _build_grounding_payload(args, grounding_input, target_id, target_obj, pack_ctx, so_packs, pack_catalog, ground)

        # Merge declared/discovered resources with CLI flags
        cli_docs, cli_datasets, cli_code_dir = _collect_cli_resources(args, ground)
        merged_docs = [dict(d, _base_dir=base_dir) for d in (task_resources.get('documents') or [])] + cli_docs
        merged_datasets = [dict(d, _base_dir=base_dir) for d in (task_resources.get('datasets') or [])] + cli_datasets
        merged_code_dir = cli_code_dir or (dict(task_resources['code_dir'], _base_dir=base_dir) if task_resources.get('code_dir') else None)
        ws_res, usr_res, provided_needs, res_bindings, preflight_warnings, doc_extracts = ground.preflight_resources(
            {'documents': merged_docs, 'datasets': merged_datasets, 'code_dir': merged_code_dir}, base_dir=base_dir, target_obj=target_obj, ws=ws)
        cli_warnings = []
        eff_rev = args.revision or (args.parent_commit if args.text is not None and not merged_code_dir else None)
        if args.text is not None and not eff_rev and merged_code_dir is None:
            cli_warnings.append('Quick --text mode used without --revision or --code-dir; falling back to default engine revision 9048bad8. Pass --revision <sha> or --code-dir <dir> (or use intent.task-input/1) for explicit revision pinning.')
        norm, req_id = ground.normalize_request(raw, ws, target_id, req_id=inferred_id, engine_repo=args.repo, engine_rev=eff_rev, workspace_resources=ws_res)
        if grounding_payload:
            from grounding_checks import parent_revision_disagrees
            provenance = grounding_payload.get('provenance', {})
            parent = provenance.get('parent', {})
            source = norm.get('source', {})
            stock_revision = provenance.get('stock_revision') or source.get('stock_revision') or parent.get('stock_revision')
            if parent_revision_disagrees(source.get('revision'), parent.get('commit'), stock_revision):
                raise ground.PreflightError('parent_commit must match the complete pinned engine revision when the engine is not stock')
            if args.text is not None and not args.id:
                identity = json.dumps([norm, grounding_payload], sort_keys=True, ensure_ascii=False)
                suffix = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:12]
                req_id = target_id.removeprefix('spec/').removesuffix('/target') + '-' + suffix
            norm['grounding'] = grounding_payload
            if grounding_payload.get('delivery'): norm['delivery'] = dict(grounding_payload['delivery'])
            if grounding_payload.get('execution_constraints'):
                norm.setdefault('constraints', {}).update(grounding_payload['execution_constraints'])
    except (ground.PreflightError, json.JSONDecodeError) as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 1

    req_id = re.sub(r'[^a-z0-9-]+', '-', str(req_id).lower()).strip('-') or 'request'
    work.mkdir(parents=True, exist_ok=True)
    req_out = work / 'request.json'
    _write_atomic(req_out, json.dumps(norm, indent=2, ensure_ascii=False) + '\n')
    meta_out, meta_obj = work / 'meta.json', {'request_id': req_id, 'target': target_id, 'ontology': str(onto)}
    if res_bindings: meta_obj['resource_bindings'] = res_bindings
    if grounding_payload:
        meta_meta = {k: grounding_payload[k] for k in ('physical_target', 'provenance', 'measurement', 'delivery', 'features', 'execution_constraints') if k in grounding_payload}
        if isinstance(grounding_payload.get('model'), dict):
            meta_meta.update({mk: grounding_payload['model'][mk] for mk in ('pack_id', 'quant', 'recipe', 'pack_manifest_sha256', 'files', 'packs', 'reference_pack') if mk in grounding_payload['model']})
        meta_obj['grounding'] = meta_meta
    _write_atomic(meta_out, json.dumps(meta_obj, indent=2, ensure_ascii=False) + '\n')
    chunk_files = ground.write_doc_chunks(work, {d: x['chunks'] for d, x in doc_extracts.items() if x['chunks']})
    ground_out = work / 'ground.yaml'
    pkt, text = ground.build_packet(onto, target_id, req_out, ws=ws, user_resources=usr_res,
                                    provided_needs=provided_needs, extra_warnings=preflight_warnings, doc_texts={d: x['text'] for d, x in doc_extracts.items()})
    if grounding_payload:
        pkt['grounding'] = grounding_payload
        text = ground.dump_yaml(pkt)
    _write_atomic(ground_out, text)
    print(f'wrote {req_out}')
    print(f'wrote {ground_out} ({len(text.splitlines())} lines) | request_id={req_id}')
    for cf in chunk_files:
        n_chunks = len(doc_extracts[cf.name.removesuffix(".chunks.json")]["chunks"]["chunks"])
        print(f'wrote {cf} ({n_chunks} chunks) | needs_digest: read with `read-doc`, validate digests with `check-digest`')
    for w in cli_warnings:
        print(f'[WARN] {w}')
    for w in pkt.get('warnings') or []:
        print(f'[WARN] {w}')
    return 0


def cmd_type(args):
    import ground_core as ground
    onto = pathlib.Path(args.ontology).resolve()
    print(ground.inspect_types(onto, args.ids))
    return 0


def _chunks_sha256(chunk_file):
    return hashlib.sha256(chunk_file.read_bytes()).hexdigest()


def _state_path(chunk_file, kind):
    return chunk_file.with_name(chunk_file.name.removesuffix('.chunks.json') + f'.{kind}.json')


def _fresh_state(chunk_file, kind, chunks_sha):
    """Return the receipt/read state stored for exactly this chunk-file snapshot, or {} when missing or stale."""
    try:
        state = json.loads(_state_path(chunk_file, kind).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) and state.get('chunks_sha256') == chunks_sha else {}


def _write_state(chunk_file, kind, state):
    path = _state_path(chunk_file, kind)
    _write_atomic(path, json.dumps(state, indent=1) + '\n')


def _write_atomic(path, text):
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{time.time_ns()}.tmp')
    try:
        tmp.write_text(text, encoding='utf-8', newline='\n')
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt + 1 == _REPLACE_ATTEMPTS:
                    raise
                time.sleep(0.01)
    finally:
        tmp.unlink(missing_ok=True)


def _is_str_list(value, allow_empty=False):
    return isinstance(value, list) and all(isinstance(x, str) for x in value) and (allow_empty or bool(value))


def _valid_receipt(receipt, doc_id):
    return (
        receipt.get('doc_id') == doc_id
        and type(receipt.get('verified_items')) is int
        and receipt['verified_items'] >= 1
        and _is_str_list(receipt.get('covered_chunks'))
        and _is_str_list(receipt.get('digest_sha256s'))
        and _is_str_list(receipt.get('uncovered_hard_signal_chunks'), allow_empty=True)
    )


def _read_chunk_ids(chunk_file, chunks_sha):
    read_chunks = _fresh_state(chunk_file, 'read', chunks_sha).get('read_chunks')
    return set(read_chunks) if _is_str_list(read_chunks) else set()


def _record_read(chunk_file, doc_id, chunk_ids):
    lock = _state_path(chunk_file, 'read').with_suffix('.lock')
    fd = None
    for _ in range(300):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except (FileExistsError, PermissionError):
            try:
                if time.time() - lock.stat().st_mtime > LOCK_STALE_SECONDS:
                    lock.unlink()
                    continue
            except OSError:
                pass
            time.sleep(0.01)
    try:
        chunks_sha = _chunks_sha256(chunk_file)
        seen = _read_chunk_ids(chunk_file, chunks_sha) | set(chunk_ids)
        _write_state(chunk_file, 'read', {
            'doc_id': doc_id, 'chunks_sha256': chunks_sha, 'read_chunks': sorted(seen, key=lambda c: (len(c), c)),
        })
    finally:
        if fd is not None:
            os.close(fd)
            os.unlink(lock)


def _ingestion_guard(work, strict_docs, allow_undigested):
    chunk_files = sorted((work / 'extracted_docs').glob('*.chunks.json'))
    if not chunk_files:
        return 0
    if allow_undigested:
        print('[WARN] [INGESTION_GUARD] bypassed via --allow-undigested-docs')
        return 0
    blocked = False
    for chunk_file in chunk_files:
        doc_id = chunk_file.name.removesuffix('.chunks.json')
        chunks_sha = _chunks_sha256(chunk_file)
        try:
            chunks = json.loads(chunk_file.read_text(encoding='utf-8'))['chunks']
            hard_signal_ids = [c['chunk_id'] for c in chunks if c['hard_signal_count'] >= 2]
            chunk_ids = {c['chunk_id'] for c in chunks}
        except (ValueError, KeyError, TypeError):
            chunk_ids = set()
        receipt = _fresh_state(chunk_file, 'receipt', chunks_sha)
        if not _valid_receipt(receipt, doc_id):
            receipt = {}
        read = _read_chunk_ids(chunk_file, chunks_sha)
        if not chunk_ids or not (receipt or chunk_ids <= read):
            print(f'[INGESTION_GUARD] Tier-1 chunked document "{doc_id}" has not been digested (run check-digest) or fully read (run read-doc) for the current ground snapshot.')
            blocked = True
            continue
        if (unread := [c for c in hard_signal_ids if c not in (read | set(receipt.get('covered_chunks') or []))]):
            print(f'[WARN] [INGESTION_GUARD] "{doc_id}" has unread hard-signal chunk(s): {", ".join(unread)} (inspect with read-doc or pass --strict-docs to gate)')
            blocked = blocked or strict_docs
    return 1 if blocked else 0


def cmd_read_doc(args):
    import ground_core as ground

    work = pathlib.Path(args.work_dir).resolve()
    chunk_file = work / 'extracted_docs' / f'{args.doc_id}.chunks.json'
    try:
        doc = ground.load_doc(work, args.doc_id)
        read_ids = []
        chunks = doc['chunks']
        full = ''.join(c['text'] for c in chunks) + doc.get('skipped_tail_text', '')
        sliced = args.offset is not None or args.limit is not None
        if args.chunk is not None and sliced:
            raise ground.PreflightError('use either --chunk or --offset/--limit, not both')
        if args.chunk is not None:
            by_id = {c['chunk_id']: c for c in chunks}
            wanted = [c.strip() for c in args.chunk.split(',') if c.strip()]
            unknown = [c for c in wanted if c not in by_id]
            if unknown or not wanted:
                raise ground.PreflightError(
                    f'--chunk needs known chunk id(s) for "{args.doc_id}"; unknown: {unknown} (available: {", ".join(by_id)})'
                )
            for cid in wanted:
                c = by_id[cid]
                print(f'=== {args.doc_id} {cid} | {c["locator"]} | chars {c["char_range"][0]}-{c["char_range"][1]} ===\n{c["text"]}')
            read_ids = wanted
        elif sliced:
            offset = args.offset or 0
            limit = min(READ_DOC_DEFAULT_LIMIT if args.limit is None else args.limit, READ_DOC_MAX_LIMIT)
            if offset < 0 or limit <= 0:
                raise ground.PreflightError('--offset must be >= 0 and --limit must be >= 1')
            start, stop = min(offset, len(full)), min(min(offset, len(full)) + limit, len(full))
            print(f'=== {args.doc_id} | chars {start}-{stop} of {len(full)} ===\n{full[start:stop]}')
            read_ids = [c['chunk_id'] for c in chunks if c['char_range'][0] < stop and c['char_range'][1] > start]
        elif doc['tier'] == 'inline':
            print(f'=== {args.doc_id} | inline full text | chars 0-{len(full)} ===\n{full}')
        else:
            print(f'=== {args.doc_id} | {doc["role"]} | digest_template: {doc["digest_template"]} | {len(chunks)} chunks, {len(full)} chars ===')
            for c in chunks:
                sig = f' | hard signals ({c["hard_signal_count"]}): {"; ".join(c["hard_signals"])}' if c['hard_signal_count'] else ''
                print(f'{c["chunk_id"]} | {c["locator"]} | {c["char_count"]} chars{sig}')
            if (tail := doc.get('skipped_tail')):
                print(f'skipped tail: {tail["title"]} | {tail.get("locator", "to end of document")} | chars {tail["char_range"][0]}-{tail["char_range"][1]} ({tail["note"]})')
        if read_ids and doc['tier'] == 'chunked':
            _record_read(chunk_file, args.doc_id, read_ids)
    except ground.PreflightError as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 1
    return 0


def cmd_check_digest(args):
    import jsonschema
    import yaml
    import ground_core as ground

    work = pathlib.Path(args.work_dir).resolve()
    validator = jsonschema.Draft202012Validator(json.loads((REFS_DIR / 'resource-digest.schema.json').read_text(encoding='utf-8')))

    def norm(s):
        return re.sub(r'\s+', ' ', str(s)).strip()

    def dewrap(s):
        return re.sub(r'([A-Za-z])-\s*([A-Za-z])', r'\1\2', s)

    docs, verified, digest_hashes, uncovered_ids = {}, {}, {}, {}
    schema_errors = unanchored = uncovered = 0
    for raw_path in args.digest:
        name = pathlib.Path(raw_path).name
        try:
            raw = pathlib.Path(raw_path).read_bytes()
            digest = yaml.safe_load(raw.decode('utf-8'))
            errs = sorted(validator.iter_errors(digest), key=lambda e: list(e.absolute_path))
            messages = [f'/{"/".join(map(str, e.absolute_path))}: {e.message}' for e in errs]
            if not messages and digest['doc_id'] not in docs:
                docs[digest['doc_id']] = ground.load_doc(work, digest['doc_id'])
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ground.PreflightError) as exc:
            messages = [str(exc)]
        if messages:
            for msg in messages:
                print(f'[DIGEST-SCHEMA] {name} {msg}')
            schema_errors += len(messages)
            continue

        doc_id = digest['doc_id']
        digest_hashes.setdefault(doc_id, set()).add(hashlib.sha256(raw).hexdigest())
        chunk_text = {c['chunk_id']: norm(c['text']) for c in docs[doc_id]['chunks']}
        chunk_dewrapped = {cid: dewrap(text) for cid, text in chunk_text.items()}

        def anchored(quote, cid):
            return len(quote) >= 8 and (quote in chunk_text.get(cid, '') or dewrap(quote) in chunk_dewrapped.get(cid, ''))

        consistency = []
        expected_template = docs[doc_id].get('digest_template')
        if digest['template'] != expected_template:
            consistency.append(f'/template: "{digest["template"]}" does not match the template of {doc_id} ("{expected_template}")')
        consistency += [
            f'/chunks_covered: unknown chunk "{cid}" for {doc_id}' for cid in digest['chunks_covered'] if cid not in chunk_text
        ]
        consistency += [
            f'/items/{i}/chunk_id: "{item["chunk_id"]}" is not listed in chunks_covered'
            for i, item in enumerate(digest['items']) if item['chunk_id'] not in digest['chunks_covered']
        ]
        for msg in consistency:
            print(f'[DIGEST-SCHEMA] {name} {msg}')
        schema_errors += len(consistency)
        for i, item in enumerate(digest['items']):
            quote, cid = norm(item['verbatim_quote']), item['chunk_id']
            if anchored(quote, cid):
                verified[(doc_id, cid)] = verified.get((doc_id, cid), 0) + 1
                continue
            elsewhere = [c for c in chunk_text if anchored(quote, c)]
            reason = 'unknown chunk_id' if cid not in chunk_text else 'quote not found in chunk text'
            hint = f' (found in {", ".join(elsewhere)} instead)' if elsewhere else ''
            print(f'[UNANCHORED_QUOTE] {name} items[{i}] ({doc_id}, {cid}, {item["locator"]}): {reason}{hint}: "{item["verbatim_quote"]}"')
            unanchored += 1

    for doc_id, doc in docs.items():
        for c in doc['chunks']:
            if c['hard_signal_count'] >= 2 and not verified.get((doc_id, c['chunk_id'])):
                print(
                    f'[WARN] UNCOVERED_HARD_SIGNALS ({doc_id}, {c["chunk_id"]}, {c["locator"]}): '
                    f'{"; ".join(c["hard_signals"][:5])} -> inspect with `read-doc --work-dir <work-dir> {doc_id} --chunk {c["chunk_id"]}`'
                )
                uncovered += 1
                uncovered_ids.setdefault(doc_id, []).append(c['chunk_id'])

    verified_items = sum(verified.values())
    print(
        f'check-digest: verified_items={verified_items} unanchored_items={unanchored} '
        f'schema_errors={schema_errors} uncovered_hard_signal_chunks={uncovered}'
    )
    failed = bool(schema_errors or unanchored or (args.strict and uncovered))
    if not failed:
        for doc_id, doc in docs.items():
            chunk_file = work / 'extracted_docs' / f'{doc_id}.chunks.json'
            covered = [c['chunk_id'] for c in doc['chunks'] if verified.get((doc_id, c['chunk_id']))]
            if doc['tier'] != 'chunked' or not covered:
                continue
            _write_state(chunk_file, 'receipt', {
                'doc_id': doc_id,
                'chunks_sha256': _chunks_sha256(chunk_file),
                'verified_items': sum(verified[(doc_id, cid)] for cid in covered),
                'covered_chunks': covered,
                'uncovered_hard_signal_chunks': uncovered_ids.get(doc_id, []),
                'digest_sha256s': sorted(digest_hashes[doc_id]),
            })
            print(f'wrote extracted_docs/{doc_id}.receipt.json')
    print('DIGEST FAILED' if failed else 'DIGEST OK')
    return 1 if failed else 0


def cmd_verify(args):
    import assemble_core as asm
    import sheet_core as sheet

    work = pathlib.Path(args.work_dir).resolve()
    if _ingestion_guard(work, args.strict_docs, args.allow_undigested_docs):
        return 1
    meta_p = work / 'meta.json'
    meta = json.loads(meta_p.read_text(encoding='utf-8')) if meta_p.exists() else {}
    onto = pathlib.Path(args.ontology or meta.get('ontology') or find_default_ontology()).resolve()
    target_id = args.target or meta.get('target') or DEFAULT_TARGET

    req_p = work / 'request.json'
    dec_p = work / 'decision.yaml'
    con_p = work / 'contract.yaml'
    chk_p = work / 'check.txt'
    sht_p = work / 'sheet.txt'

    for label, p in (('request.json', req_p), ('decision.yaml', dec_p)):
        if not p.exists():
            print(f'[ERROR] missing {label} in {work}', file=sys.stderr)
            return 1

    # 1. Deterministic assembly
    ok, res = asm.assemble_contract(onto, target_id, req_p, dec_p, con_p)
    if not ok:
        for line in res:
            print(line, file=sys.stderr)
        return 1
    print(res)

    # 2. Run the independent checker in a fresh process.
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    proc = subprocess.run(
        [
            sys.executable, '-B', str(SCRIPTS_DIR / 'check_core.py'),
            '--request', str(req_p),
            '--contract', str(con_p),
            '--ontology', str(onto),
            '--out-check', str(chk_p),
        ],
        capture_output=True, text=True, encoding='utf-8', env=env,
    )
    if proc.stdout:
        print(proc.stdout.rstrip())
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)
    if proc.returncode != 0:
        print(f'VERIFY FAILED (exit {proc.returncode}). Fix {dec_p} and re-run `verify`.')
        return proc.returncode

    # 3. Ontology-free human review sheet
    out_sheet, n_lines = sheet.render_sheet(con_p, sht_p)
    print(f'wrote {out_sheet} ({n_lines} lines, zero ontology reads)')
    print(f'CONTRACT READY: {con_p}')
    return 0


def cmd_review_brief(args):
    work = pathlib.Path(args.work_dir).resolve()
    req_p = work / 'request.json'
    con_p = work / 'contract.yaml'
    rev_p = work / 'review.yaml'
    print(
        f'Independent Blind Review Prompt (for a strong reviewer model — do NOT read decision.yaml):\n'
        f'- Request:  {req_p}\n'
        f'- Contract: {con_p}\n'
        f'- Output:   {rev_p}\n\n'
        f'Read ONLY request.json, contract.yaml, and the pinned ontology. Check for:\n'
        f'1. Missing touched/relied-on node types or cross-part interactions (e.g. cache-slot arbitration, storage-reader priority).\n'
        f'2. Unstated hidden premises, missing input/instrument needs (N-*), or undecided semantics (U-*).\n'
        f'3. Over-binding (absolute limits on change, unrequested thresholds) or under-binding (unguarded solo arms, telemetry-off contradictions).\n'
        f'4. Record every finding in review.yaml with id, severity, issue, and leave answer blank until resolved.'
    )
    return 0


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    default_onto = str(find_default_ontology())

    ap = argparse.ArgumentParser(
        prog='intent_compile.py',
        description='Lightweight Intent Compiler CLI (stateless Skill companion, intent.contract/2 v5.2).',
    )
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_doc = sub.add_parser('doctor', help='Verify Python packages, references, and pinned ontology health.')
    p_doc.add_argument('--ontology', default=default_onto)
    p_doc.add_argument('--target', default=DEFAULT_TARGET)
    p_doc.set_defaults(func=cmd_doctor)

    p_grd = sub.add_parser('ground', help='Preflight & normalize request (task-dir, task-input/1, JSON, or text) and emit ground.yaml.')
    src_g = p_grd.add_mutually_exclusive_group(required=True)
    src_g.add_argument('--task-dir', help='Path to structured task directory containing task.json (and optional docs/ and datasets/)')
    src_g.add_argument('--input', help='Path to request JSON (intent.task-input/1, factory.task-input/1, or native JSON)')
    src_g.add_argument('--text', help='Plain natural-language request string')
    p_grd.add_argument('--out-dir', required=True, help='Working directory for request.json, ground.yaml, decision.yaml, contract.yaml')
    p_grd.add_argument('--id', default=None, help='Contract/request slug (^[a-z0-9][a-z0-9-]*$)')
    p_grd.add_argument('--ontology', default=default_onto)
    p_grd.add_argument('--target', default=None, help=f'Target spec ID (defaults to anchors.target_spec or {DEFAULT_TARGET})')
    p_grd.add_argument('--repo', default=None, help='Override engine git repository URL')
    p_grd.add_argument('--revision', default=None, help='Override engine git revision SHA')
    p_grd.add_argument('--doc', action='append', default=[], help='Attach reference document (<path> or <id>:<role>=<path>; .txt/.md/.pdf)')
    p_grd.add_argument('--dataset', action='append', default=[], help='Attach dataset (<path>, <id>:<role>=<path>, or <id>:<role>:<N-need>=<path>; .jsonl/.json/.csv/.txt)')
    p_grd.add_argument('--code-dir', default=None, help='Attach local code directory (<path> or <id>:<role>=<path>)')
    p_grd.add_argument('--pack', action='append', default=[], help='Attach cataloged model pack route label (repeatable for Run 3 multi-pack)')
    p_grd.add_argument('--reference-pack', default=None, help='Cataloged separate reference pack label (e.g. uniform-iq2-xs)')
    p_grd.add_argument('--parent-commit', default=None, help='Pinned parent commit SHA for Run 2/3 follow-up lineage')
    p_grd.add_argument('--parent-run', default=None, help='Accepted parent run ID for Run 2/3 follow-up lineage')
    p_grd.add_argument('--parent-tree', default=None, help='Pinned parent source tree SHA')
    p_grd.add_argument('--parent-engine-identity', default=None, help='Pinned parent engine identity string')
    p_grd.add_argument('--parent-report-ref', default=None, help='Parent report reference string or JSON object')
    p_grd.add_argument('--stock-report-ref', default=None, help='Stock baseline report reference string or JSON object')
    p_grd.add_argument('--shared-stock-policy', default=None, help='Shared stock reuse policy mode string or JSON object')
    p_grd.add_argument('--physical-target', default=None, help='Physical machine/target identifier (e.g. tpc-spark-001)')
    p_grd.add_argument('--delivery-mode', choices=['source_only', 'built'], default=None, help='Explicit handoff delivery mode')
    p_grd.add_argument('--delivery-count', type=int, default=None, help=f'Explicit fixed delivery count 1..{MAX_DELIVERIES} (sets min=max=N)')
    p_grd.add_argument('--min-deliveries', type=int, default=None, help=f'Minimum deliveries 1..{MAX_DELIVERIES} (decoupled from max)')
    p_grd.add_argument('--max-deliveries', type=int, default=None, help=f'Maximum deliveries 1..{MAX_DELIVERIES} (decoupled from min)')
    p_grd.add_argument('--dimension-shape', default=None, help='CDR matrix shape (e.g. 4x4x4 or JSON object {"C":4,"D":4,"R":4})')
    p_grd.add_argument('--parent-winner', default=None, help='Pinned parent winner mapping as JSON object (e.g. {"C_kernel":"enabled"})')
    p_grd.set_defaults(func=cmd_ground)

    p_typ = sub.add_parser('type', help='Inspect exact node-type definitions (forms, takes, gives, owns_state, rules).')
    p_typ.add_argument('ids', nargs='+', help='One or more node type IDs from draft 0.9')
    p_typ.add_argument('--ontology', default=default_onto)
    p_typ.set_defaults(func=cmd_type)

    p_rd = sub.add_parser('read-doc', help='Read a grounded document on demand: chunk index, exact chunk text, or an offset/limit slice.')
    p_rd.add_argument('doc_id', help='Logical document id from ground.yaml user_resources.documents')
    p_rd.add_argument('--work-dir', required=True, help='Directory containing ground.yaml and extracted_docs/')
    p_rd.add_argument('--chunk', default=None, help='Chunk id(s) to print, e.g. C1 or C1,C2')
    p_rd.add_argument('--offset', type=int, default=None, help='Start character offset into the chunked text')
    p_rd.add_argument('--limit', type=int, default=None, help=f'Characters to print (default {READ_DOC_DEFAULT_LIMIT}, max {READ_DOC_MAX_LIMIT})')
    p_rd.set_defaults(func=cmd_read_doc)

    p_cd = sub.add_parser('check-digest', help='Validate intent.resource-digest/1 files: every verbatim quote must exist in its chunk; warn on uncovered hard signals.')
    p_cd.add_argument('--work-dir', required=True, help='Directory containing ground.yaml and extracted_docs/')
    p_cd.add_argument('--digest', required=True, nargs='+', help='One or more digest files (YAML or JSON); coverage is computed per document across all of them')
    p_cd.add_argument('--strict', action='store_true', help='Also exit 1 when a chunk with hard signals has no verified item')
    p_cd.set_defaults(func=cmd_check_digest)

    p_ver = sub.add_parser('verify', help='Assemble contract.yaml, run independent 16-check validator, and render sheet.txt.')
    p_ver.add_argument('--work-dir', required=True, help='Directory containing request.json and decision.yaml')
    p_ver.add_argument('--ontology', default=None)
    p_ver.add_argument('--target', default=None)
    p_ver.add_argument('--strict-docs', action='store_true', help='Also fail when a digested chunked document still has unread hard-signal chunks')
    p_ver.add_argument('--allow-undigested-docs', action='store_true', help='Debug escape hatch: skip the chunked-document ingestion guard')
    p_ver.set_defaults(func=cmd_verify)

    p_rev = sub.add_parser('review-brief', help='Print an optional blind-review prompt for a strong reviewer model.')
    p_rev.add_argument('--work-dir', required=True)
    p_rev.set_defaults(func=cmd_review_brief)

    args = ap.parse_args()
    try:
        status = args.func(args)
    except Exception as exc:
        message = ' '.join(str(exc).splitlines())
        print(f'[ERROR] {type(exc).__name__}: {message}', file=sys.stderr)
        status = 1
    raise SystemExit(status)


if __name__ == '__main__':
    main()
