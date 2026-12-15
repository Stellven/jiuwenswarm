"""Ontology-free single-file human review sheet renderer for `intent.contract/2` (v5.2)."""
import pathlib
import sys
import textwrap

import yaml


def render_sheet(contract_path, out_path=None):
    cpath = pathlib.Path(contract_path).resolve()
    out_p = pathlib.Path(out_path).resolve() if out_path else cpath.with_suffix('').with_suffix('.sheet.txt')
    c = yaml.safe_load(cpath.read_text(encoding='utf-8'))

    undecided = {u['id']: u for u in c['open']['undecided']}
    needs = {n['id']: n for n in c['open']['needs']}
    lines = []

    def put(text='', indent=0):
        for ln in textwrap.wrap(text, 114 - indent) or ['']:
            lines.append(' ' * indent + ln)

    sec = [0]
    def heading(title):
        sec[0] += 1
        put(f'{sec[0]}. {title}')

    def status_tag(o):
        v = o['verdict']
        deps = o.get('depends_on', [])
        unmet_deps = [d for d in deps if d.startswith('O') or (d.startswith('N-') and needs.get(d, {}).get('met') is not True)]
        dep_s = f'; depends_on {", ".join(deps)}' if deps else ''
        if 'rule' in v:
            return f'EXECUTABLE TODAY (instrument: {v["instrument"]})' if not unmet_deps else f'RULE READY AFTER DEPS (instrument: {v["instrument"]}{dep_s})'
        if 'opinion' in v:
            return f'REVIEW OPINION by {v["reviewer"]}{dep_s}'
        if 'withheld' in v:
            ws_ids = [v['withheld']] if isinstance(v['withheld'], str) else v['withheld']
            owners = sorted({undecided[w]['owner'] for w in ws_ids if w in undecided})
            return f'WITHHELD on {", ".join(ws_ids)} ({"; ".join(owners)}) -> until then {v["until_then"]}{dep_s}'
        return f'REPORT ONLY{dep_s}'

    s, ob = c['subject'], c['objective']
    put(f'CONTRACT {c["contract"]["id"]} v{c["contract"]["version"]} ({c["contract"]["state"]}) | kind: {ob["kind"]} | review: {c["basis"]["written_by"]["review"]}')
    if c['contract'].get('disposition'):
        put(f'Disposition: {c["contract"]["disposition"]}')
    put(f'Request: "{ob["request"]}"')
    put(f'Target: {c["basis"]["target"]["spec"]} ({c["basis"]["target"]["checked"]})')
    delivery = c.get('delivery')
    if isinstance(delivery, dict) and delivery:
        bits = []
        min_d, max_d = delivery.get('min_deliveries'), delivery.get('max_deliveries')
        if min_d is not None and max_d is not None:
            bits.append(f'count={min_d}' if min_d == max_d else f'count={min_d}..{max_d}')
        elif min_d is not None:
            bits.append(f'min={min_d}')
        elif max_d is not None:
            bits.append(f'max={max_d}')
        if delivery.get('mode') is not None:
            bits.append(f'mode={delivery["mode"]}')
        if delivery.get('distinct') is not None:
            bits.append(f'distinct={"true" if delivery["distinct"] else "false"}')
        if bits:
            put(f'Delivery: {", ".join(bits)}')
    put()
    heading('OBJECTIVE & SUBJECT')
    lw = s['engine'].get('local_workspace')
    lw_s = ''
    if lw:
        lw_s = f' | local_workspace: {lw["resource_id"]} (dirty={lw["dirty"]}' + (f', changed={lw["changed_files_count"]}' if 'changed_files_count' in lw else '') + ')'
    put(f'Engine: {s["engine"]["name"]} @ {s["engine"]["revision"][:12]} ({s["engine"]["description_status"]}){lw_s}', 2)
    if s['engine'].get('stock_revision'):
        put(f'Stock revision: {s["engine"]["stock_revision"]}', 2)
    put(f'Model: {s["model"]["description"]} (checkpoint: {s["model"]["checkpoint"]["value"]}) | Machine: {s["machine"]["hardware"]}, {s["machine"]["environment"]}', 2)
    if s['machine'].get('physical_target'):
        put(f'Physical target: {s["machine"]["physical_target"]}', 2)
    mdl = s['model']
    if any(mdl.get(k) for k in ('pack_id', 'quant', 'recipe', 'pack_manifest_sha256', 'manifest_sha256', 'files')):
        msha = mdl.get('pack_manifest_sha256') or mdl.get('manifest_sha256') or ''
        p_bits = [f'id={mdl.get("pack_id", "?")}', f'quant={mdl.get("quant") or mdl.get("recipe", "?")}']
        if msha:
            p_bits.append(f'manifest={msha[:12]}')
        if mdl.get('files'):
            p_bits.append(f'files={len(mdl["files"])} shard(s)')
        put('Pack: ' + ' | '.join(p_bits), 2)
        for sf in mdl.get('files') or []:
            put(f'Shard: {sf["name"]} (sha256={sf["sha256"][:12]}' + (f', {sf["size"]} B)' if 'size' in sf else ')'), 4)
    if mdl.get('reference_pack'):
        rp = mdl['reference_pack']
        rsha = rp.get('manifest_sha256') or rp.get('pack_manifest_sha256') or ''
        put(f'Reference pack: {rp["pack_id"]} ({rp.get("quant") or rp.get("recipe", "?")})' + (f' | arm={rp["arm"]}' if rp.get('arm') else '') + (f' | manifest={rsha[:12]}' if rsha else ''), 2)
    for pk in mdl.get('packs') or []:
        psha = pk.get('manifest_sha256') or pk.get('pack_manifest_sha256') or ''
        put(f'Pack route: {pk["pack_id"]} ({pk.get("recipe") or pk.get("quant", "?")})' + (f' | arm={pk["arm"]}' if pk.get('arm') else '') + (f' | manifest={psha[:12]}' if psha else ''), 2)
    prov = c.get('provenance') or {}
    if prov:
        pr_bits = []
        if prov.get('stock_revision') and prov.get('stock_revision') != s['engine'].get('stock_revision'):
            pr_bits.append(f'stock_revision={prov["stock_revision"][:12]}')
        par = prov.get('parent') or {}
        if isinstance(par, dict) and par:
            par_bits = [f'{k}={par[k]}' for k in ('run_id', 'arm_id', 'engine_identity') if par.get(k)]
            if par.get('commit'):
                par_bits.append(f'commit={par["commit"][:12]}')
            if par.get('inherited_features'):
                par_bits.append(f'inherited_features={", ".join(par["inherited_features"])}')
            if par_bits:
                pr_bits.append('parent(' + ', '.join(par_bits) + ')')
        if prov.get('derived_from') is not None:
            pr_bits.append(f'derived_from={prov["derived_from"]}')
        if pr_bits:
            put('Provenance: ' + ' | '.join(pr_bits), 2)
    if ob.get('features'):
        f_bits = []
        for ft in ob['features']:
            nm = ft.get('name') or ft.get('id', '?')
            tags = []
            if 'default_on' in ft:
                tags.append(f'default_on={"true" if ft["default_on"] else "false"}')
            if ft.get('opt_in'):
                tags.append(f'opt_in={ft["opt_in"]}')
            if ft.get('opt_out'):
                tags.append(f'opt_out={ft["opt_out"]}')
            elif not ft.get('opt_in') and ft.get('flag'):
                label = 'opt_in' if ft.get('default_on') is False else 'opt_out'
                tags.append(f'{label}={ft["flag"]}')
            f_bits.append(f'{nm} ({", ".join(tags)})' if tags else nm)
        put('Features: ' + '; '.join(f_bits), 2)
    prof = s['model'].get('profile') or {}
    if prof:
        wt_bits = ', '.join(
            f'{k}={v["value"]} {v["unit"]}' + (f' {v["unit_basis"]}' if v.get('unit_basis') else '')
            for k, v in (prof.get('weights') or {}).items()
        )
        put(
            f'Model profile: layers={prof.get("layers", "?")} | ctx={prof.get("context_length", "?")} '
            f'| kv={prof.get("attention_state_per_token", "?")} ({prof.get("attention_windowed_layers", "?")}w @ {prof.get("attention_window_tokens", "?")}) '
            f'| weights: {wt_bits}',
            2,
        )
    plat = s['machine'].get('platform') or {}
    if plat:
        pools_s = '; '.join(
            f'{p["pool"]}({p.get("kind", "?")})={p["value"]} {p["unit"]}' + (f' {p["unit_basis"]}' if p.get('unit_basis') else '')
            for p in plat.get('allocatable_pools', [])
        ) or 'n/a'
        gpu_s = plat.get('gpu', '?')
        if plat.get('gpu_count') and plat['gpu_count'] > 1:
            gpu_s = f'{plat["gpu_count"]}x {gpu_s}'
        sm_part = f' | sm={plat["sm"]}' if plat.get('sm') else ''
        put(
            f'Platform: arch={plat.get("arch", "?")} | cpu={plat.get("cpu_count", "?")} | gpu={gpu_s}{sm_part} '
            f'| cuda={plat.get("cuda", "?")} | unified={plat.get("unified_memory", False)} | pools: {pools_s}',
            2,
        )
        bw_s = ', '.join(f'{k}={v}' for k, v in (plat.get('bandwidth') or {}).items())
        if bw_s:
            put(f'Bandwidth: {bw_s}', 2)
        st_s = ', '.join(f'{k}={v}' for k, v in (plat.get('storage') or {}).items())
        if st_s:
            put(f'Storage: {st_s}', 2)
    tb = s.get('target_boundary') or {}
    if tb:
        ifc = tb.get('interface') or {}
        put(f'Target boundary: form={(tb.get("form") or {}).get("value", "?")}, packaging={(tb.get("packaging") or {}).get("value", "?")}, interface={ifc.get("input", "?")}->{ifc.get("output", "?")}, streaming={ifc.get("streaming", "?")}', 2)
    for m in s.get('misfit', []):
        w, d = m['what'], m['does_not_fit']
        put(f'Misfit {m["id"]}: {w["data"]} = {w["size"]["value"]} {w["size"]["unit"]} ({w["size"]["status"]}) vs {d["pool"]} allocatable {d["allocatable"]["value"]} {d["allocatable"]["unit"]} ({w["size"]["value"]/d["allocatable"]["value"]:.2f}x)', 2)
    if 'rests_on' in ob:
        r = ob['rests_on']
        unk = '; '.join(f'{u["text"]} ({u["need"]})' for u in r['unknown_preconditions']) or 'none'
        put(f'Mechanism: {r["mechanism"]} ({r["on_this_target"]}); unknown: {unk}', 2)
    if 'not_also' in ob:
        put(f'Boundary (not {ob["not_also"]["kind"]}): {ob["not_also"]["because"]}', 2)
    ws_res = c.get('workspace_resources') or {}
    if ws_res:
        put()
        heading('WORKSPACE RESOURCES (logical IDs & digests only; zero host paths)')
        for d in ws_res.get('documents', []):
            extra = []
            if 'page_count' in d:
                extra.append(f'{d["page_count"]}p')
            if 'char_count' in d:
                extra.append(f'{d["char_count"]} chars')
            extra_s = f' ({", ".join(extra)})' if extra else ''
            note_s = f' - {d["note"]}' if d.get('note') else ''
            put(f'[doc] {d["id"]} | role={d["role"]} | {d["format"]} | sha256={d["sha256"][:12]} | {d["size_bytes"]} B{extra_s}{note_s}', 2)
        for ds in ws_res.get('datasets', []):
            extra = []
            if 'usage_scope' in ds:
                extra.append(f'scope={ds["usage_scope"]}')
            if 'record_count' in ds:
                extra.append(f'records={ds["record_count"]}')
            if ds.get('is_smoke_fixture'):
                extra.append('smoke_fixture')
            if ds.get('satisfies_need'):
                extra.append(f'satisfies={ds["satisfies_need"]}')
            extra_s = ' | ' + ', '.join(extra) if extra else ''
            put(f'[dataset] {ds["id"]} | role={ds["role"]} | {ds["format"]} | sha256={ds["sha256"][:12]} | {ds["size_bytes"]} B{extra_s}', 2)
            if ds.get('scope_note'):
                put(f'Scope note: {ds["scope_note"]}', 6)
        cd = ws_res.get('code_dir')
        if cd:
            if cd.get('is_git'):
                st = f'dirty ({cd.get("changed_files_count", "?")} changed)' if cd.get('dirty') else 'clean'
                put(f'[code_dir] {cd["id"]} | role={cd["role"]} | git {cd.get("branch", "?")} @ {str(cd.get("head_commit", "?"))[:12]} | {st} | digest={str(cd.get("tree_or_diff_sha256", ""))[:12]}', 2)
            else:
                put(f'[code_dir] {cd["id"]} | role={cd["role"]} | non-git ({cd.get("file_count", "?")} files) | manifest={str(cd.get("manifest_sha256", ""))[:12]}', 2)
    put()
    heading(f'SCOPE ON ENGINE (node types from draft {c["basis"]["node_types"]["draft"]}, embedded in contract)')
    put(f'Means: {c["scope"]["means"]}' + ('; changed_parts: open' if c['scope'].get('changed_parts') == 'open' else '') + (f'; acted_through: {c["scope"]["acted_through_status"]}' if 'acted_through_status' in c['scope'] else ''), 2)
    for p in c['scope']['parts']:
        detail = ''
        if 'in_engine' in p:
            detail += ' | in_engine: ' + (', '.join(p['in_engine']) or 'none')
        if 'change' in p:
            detail += ' | adds: ' + ', '.join(f'{k}={v}' for k, v in p['change'].items())
        if 'stays' in p:
            detail += ' | stays: ' + ', '.join(f'{k}={v}' for k, v in p['stays'].items() if k != 'because_quote')
        put(f'[{p["role"]}] {p["node_type"]}{detail}', 2)
        put(f'({p.get("meaning", "")})', 6)
    if c.get('proposals'):
        put()
        heading('PROPOSALS FOR UNDEFINED REQUEST FIELDS')
        for pr in c['proposals']:
            put(f'{pr["field"]}={pr["raw_value"]!r} -> {pr["proposal"]} ({pr["rationale"]})', 2)
    put()
    heading('OBLIGATIONS (grouped by planner execution order & form)')
    for o in c['obligations']:
        b_tag = ''
        if o['form'] == 'bound':
            b_tag = f' [{o["bound"]["relation"]}, {o["bound"]["basis"]}]'
        elif o['form'] == 'provide':
            d = o['deliverable']
            b_tag = f' [deliverable={d["kind"]}' + (f', named={d["named"]}' if 'named' in d else '') + (', proposal' if d.get('proposal') else '') + ']'
        put(f'{o["id"]} ({o["form"]}{b_tag}): {o["statement"]}', 2)
        put(f'-> {status_tag(o)}', 5)
        if 'levels' in o:
            lv = o['levels']
            if 'can_reach' in lv:
                cr = ', '.join(lv['can_reach']) if isinstance(lv['can_reach'], list) else str(lv['can_reach'])
                th = ', '.join(lv.get('through') or []) or 'none'
                put(f'Levels ({lv.get("status", "")}): can_reach=[{cr}]; through=[{th}]', 5)
            elif 'status' in lv:
                put(f'Levels: {lv["status"]}', 5)
        if 'rule' in o['verdict']:
            put(f'Rule: {o["verdict"]["rule"]}', 5)
        elif 'rule_once_decided' in o['verdict']:
            put(f'Rule once decided: {o["verdict"]["rule_once_decided"]}', 5)
    put()
    heading('ARMS, WORKLOAD & OBSERVED DEFINITIONS')
    wl = c['measurement']['workload']
    put(f'Workload ({wl["status"]}): {wl["definition"]}', 2)
    def _arm_s(a):
        extras = [f'{k}={a[k]}' for k in ('role', 'from', 'pack', 'pack_id') if a.get(k)]
        ex_s = f', {", ".join(extras)}' if extras else ''
        return f'{a["id"]} (settings: {a["settings"]}{ex_s})'
    put('Arms: ' + '; '.join(_arm_s(a) for a in c['measurement']['arms']), 2)
    if c['measurement'].get('held_equal'):
        put('Held equal: ' + '; '.join(c['measurement']['held_equal']), 2)
    if c['measurement'].get('recorded_settings'):
        put('Recorded settings: ' + '; '.join(c['measurement']['recorded_settings']), 2)
    if c['measurement'].get('stock_report_ref') is not None:
        put(f'Stock report ref: {c["measurement"]["stock_report_ref"]}', 2)
    if c['measurement'].get('shared_stock_policy') is not None:
        put(f'Shared stock policy: {c["measurement"]["shared_stock_policy"]}', 2)
    put(f'Reference evidence: {c["measurement"]["reference_evidence"]}', 2)
    for rid, info in c['measurement']['observed'].items():
        st = info.get('state') or {}
        st_s = ' | state: ' + ', '.join(f'{k}={v}' for k, v in st.items()) if st else ''
        put(f'Observed {rid} ({info["quantity"]}, {info["kind"]}, {info["polarity"]}){st_s}', 2)
        for dk, dv in (info.get('definition') or {}).items():
            put(f'{dk}: {dv}', 6)
    if c['measurement'].get('not_observed'):
        for no in c['measurement']['not_observed']:
            put(f'Not observed: {no["requirement"]} ({no["because"]})', 2)
    if c.get('execution_constraints'):
        ec = c['execution_constraints']
        put()
        heading('FACTORY EXECUTION CONSTRAINTS (separate from engine obligations)')
        if ec.get('allowed_effects'):
            put('Allowed effects: ' + ', '.join(ec['allowed_effects']), 2)
        if ec.get('budget'):
            put('Budget: ' + ', '.join(f'{k}={v}' for k, v in ec['budget'].items()), 2)
        if ec.get('dimension_shape') is not None:
            ds = ec['dimension_shape']
            ds_s = ', '.join(f'{k}={v}' for k, v in ds.items()) if isinstance(ds, dict) else str(ds)
            put(f'Dimension shape: {ds_s}', 2)
        if ec.get('parent_winner'):
            pw = ec['parent_winner']
            pw_s = ', '.join(f'{k}={v}' for k, v in pw.items()) if isinstance(pw, dict) else str(pw)
            put(f'Parent winner: {pw_s}', 2)
        for note in ec.get('operational_notes', []):
            put(f'Note: {note}', 2)
    put()
    heading('OPEN NEEDS, UNDECIDED ITEMS & TARGET DEFECTS')
    for n in c['open']['needs']:
        supplied = n.get('supplied')
        binding = f', supplied={supplied["resource_id"]} ({supplied["status"]})' if supplied else ''
        put(f'{n["id"]} [{n["need"]}, met={n["met"]}{binding}]: {n["says"]} -> settled by: {n["settled_by"]}', 2)
    for u in c['open']['undecided']:
        q = f' Q: {u["question"]}' if 'question' in u else ''
        put(f'{u["id"]} [{u["in"]}, owner={u["owner"]}]: {" / ".join(u["says"])}{q}', 2)
    for d in c['open'].get('target_defects', []):
        put(f'TARGET DEFECT ({d["about"]}, owner={d["owner"]}): {d["says"]}', 2)
    put()
    startable = [
        o['id'] for o in c['obligations']
        if not any((d.startswith('N-') and needs.get(d, {}).get('met') is not True) or d.startswith('O') for d in o.get('depends_on', []))
        and 'withheld' not in o['verdict']
    ]
    exec_now = [o['id'] for o in c['obligations'] if 'rule' in o['verdict'] and o['id'] in startable]
    exec_wait = [o['id'] for o in c['obligations'] if 'rule' in o['verdict'] and o['id'] not in startable]
    opin = [o['id'] for o in c['obligations'] if 'opinion' in o['verdict']]
    wh = [o['id'] for o in c['obligations'] if 'withheld' in o['verdict']]
    rep = [o['id'] for o in c['obligations'] if 'none' in o['verdict']]
    put(f'READINESS TODAY: {len(c["obligations"])} obligations | executable_now={len(exec_now)} ({", ".join(exec_now) or "none"}) | rule_waiting={len(exec_wait)} | review_opinion={len(opin)} | withheld={len(wh)} | report_only={len(rep)}')
    put(f'PLANNER CAN START TODAY (0 unmet deps): {", ".join(startable) or "none (blocked on external needs)"}')

    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')
    return out_p, len(lines)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    if len(sys.argv) not in (2, 3):
        print('Usage: python -B sheet_core.py <contract.yaml> [out_sheet.txt]', file=sys.stderr)
        raise SystemExit(2)
    out_p, n_lines = render_sheet(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else None)
    print(f'wrote {out_p} ({n_lines} lines, zero ontology reads)')
