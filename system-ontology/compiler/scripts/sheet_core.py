"""Ontology-free single-file human review sheet renderer for `intent.contract/2` (v5.2)."""
import pathlib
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
        dep_s = f'; depends_on {", ".join(deps)}' if deps else ''
        if 'rule' in v:
            return f'EXECUTABLE TODAY (instrument: {v["instrument"]})' if not deps else f'RULE READY AFTER DEPS (instrument: {v["instrument"]}{dep_s})'
        if 'opinion' in v:
            return f'REVIEW OPINION by {v["reviewer"]}{dep_s}'
        if 'withheld' in v:
            ws_ids = [v['withheld']] if isinstance(v['withheld'], str) else v['withheld']
            owners = sorted({undecided[w]['owner'] for w in ws_ids if w in undecided})
            return f'WITHHELD on {", ".join(ws_ids)} ({"; ".join(owners)}) -> until then {v["until_then"]}{dep_s}'
        return f'REPORT ONLY{dep_s}'

    s, ob = c['subject'], c['objective']
    put(f'CONTRACT {c["contract"]["id"]} v{c["contract"]["version"]} ({c["contract"]["state"]}) | kind: {ob["kind"]} | review: {c["basis"]["written_by"]["review"]}')
    put(f'Request: "{ob["request"]}"')
    put(f'Target: {c["basis"]["target"]["spec"]} ({c["basis"]["target"]["checked"]})')
    put()
    heading('OBJECTIVE & SUBJECT')
    put(f'Engine: {s["engine"]["name"]} @ {s["engine"]["revision"][:12]} ({s["engine"]["description_status"]})', 2)
    put(f'Model: {s["model"]["description"]} (checkpoint: {s["model"]["checkpoint"]["value"]}) | Machine: {s["machine"]["hardware"]}, {s["machine"]["environment"]}', 2)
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
        put(
            f'Platform: arch={plat.get("arch", "?")} | cpu={plat.get("cpu_count", "?")} | gpu={plat.get("gpu", "?")} '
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
    put('Arms: ' + '; '.join(f'{a["id"]} (settings: {a["settings"]})' for a in c['measurement']['arms']), 2)
    if c['measurement'].get('held_equal'):
        put('Held equal: ' + '; '.join(c['measurement']['held_equal']), 2)
    if c['measurement'].get('recorded_settings'):
        put('Recorded settings: ' + '; '.join(c['measurement']['recorded_settings']), 2)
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
        for note in ec.get('operational_notes', []):
            put(f'Note: {note}', 2)
    put()
    heading('OPEN NEEDS, UNDECIDED ITEMS & TARGET DEFECTS')
    for n in c['open']['needs']:
        put(f'{n["id"]} [{n["need"]}, met={n["met"]}]: {n["says"]} -> settled by: {n["settled_by"]}', 2)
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
