"""Thin deterministic CLI for the `compile-intent` Skill (v5.2).

    python -B intent_compile.py doctor [--ontology DIR] [--target SPEC_ID]
    python -B intent_compile.py ground (--input FILE | --text TEXT) --out-dir DIR [--id ID] [--ontology DIR] [--target SPEC_ID] [--repo URL] [--revision REV]
    python -B intent_compile.py type <node_type_id> [<id> ...] [--ontology DIR]
    python -B intent_compile.py verify --work-dir DIR [--ontology DIR] [--target SPEC_ID]
    python -B intent_compile.py review-brief --work-dir DIR

Stateless, zero LLM SDK dependency. One <work-dir> holds:
  request.json -> ground.yaml -> decision.yaml (agent-written) -> contract.yaml + check.txt + sheet.txt
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

SKILL_ROOT = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = SKILL_ROOT / 'scripts'
REFS_DIR = SKILL_ROOT / 'references'
sys.path.insert(0, str(SCRIPTS_DIR))

DEFAULT_TARGET = 'spec/muse-spark-open-on-dgx-spark/target'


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

    onto = pathlib.Path(args.ontology).resolve()
    nt_file = onto / 'ontology' / 'node-types.draft.yaml'
    print(f'Ontology dir: {onto} ({"ok" if nt_file.exists() else "MISSING node-types.draft.yaml"})')
    if not nt_file.exists():
        ok = False

    for ref in ('checks.yaml', 'decision.schema.json', 'contract.schema.json'):
        p = REFS_DIR / ref
        print(f'Reference {ref}: {"ok" if p.exists() else "MISSING"}')
        if not p.exists():
            ok = False

    if ok:
        import ground_core as ground
        so_check = ground.load_so_check(onto)
        ws = so_check.Workspace(onto)
        if args.target in ws.objects:
            concl, _, _ = ground.parse_so_check(ground.run_so_check(onto, args.target))
            print(f'Target {args.target}: ok ({concl})')
        else:
            print(f'Target {args.target}: NOT FOUND in workspace')
            ok = False

    print('READY' if ok else 'NOT READY')
    return 0 if ok else 2


def cmd_ground(args):
    import ground_core as ground

    onto = pathlib.Path(args.ontology).resolve()
    work = pathlib.Path(args.out_dir).resolve()
    work.mkdir(parents=True, exist_ok=True)

    so_check = ground.load_so_check(onto)
    ws = so_check.Workspace(onto)
    if args.target not in ws.objects:
        print(f'[ERROR] unknown target {args.target}', file=sys.stderr)
        return 1

    if args.input:
        raw_path = pathlib.Path(args.input).resolve()
        raw = json.loads(raw_path.read_text(encoding='utf-8'))
        fallback_slug = re.sub(r'[^a-z0-9-]+', '-', raw_path.stem.lower()).strip('-') or 'request'
        inferred_id = args.id or (None if raw.get('requirements_id') else fallback_slug)
        norm, req_id = ground.normalize_request(
            raw, ws, args.target, req_id=inferred_id, engine_repo=args.repo, engine_rev=args.revision
        )
    else:
        norm, req_id = ground.normalize_request(
            args.text, ws, args.target, req_id=args.id, engine_repo=args.repo, engine_rev=args.revision
        )
    req_id = re.sub(r'[^a-z0-9-]+', '-', str(req_id).lower()).strip('-') or 'request'

    req_out = work / 'request.json'
    req_out.write_text(json.dumps(norm, indent=2, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
    meta_out = work / 'meta.json'
    meta_out.write_text(
        json.dumps({'request_id': req_id, 'target': args.target, 'ontology': str(onto)}, indent=2) + '\n',
        encoding='utf-8', newline='\n',
    )

    ground_out = work / 'ground.yaml'
    pkt, text = ground.build_packet(onto, args.target, req_out, ground_out)
    print(f'wrote {req_out}')
    print(f'wrote {ground_out} ({len(text.splitlines())} lines) | request_id={req_id}')
    for w in pkt.get('warnings') or []:
        print(f'[WARN] {w}')
    return 0


def cmd_type(args):
    import ground_core as ground
    onto = pathlib.Path(args.ontology).resolve()
    print(ground.inspect_types(onto, args.ids))
    return 0


def cmd_verify(args):
    import assemble_core as asm
    import sheet_core as sheet

    work = pathlib.Path(args.work_dir).resolve()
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

    # 2. Completely independent checker in a fresh subprocess (zero shared imports/state)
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
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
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

    p_grd = sub.add_parser('ground', help='Normalize request (text, task-input/1, or JSON) and emit ground.yaml.')
    src_g = p_grd.add_mutually_exclusive_group(required=True)
    src_g.add_argument('--input', help='Path to request JSON (native, 11-24 planner JSON, or factory.task-input/1)')
    src_g.add_argument('--text', help='Plain natural-language request string')
    p_grd.add_argument('--out-dir', required=True, help='Working directory for request.json, ground.yaml, decision.yaml, contract.yaml')
    p_grd.add_argument('--id', default=None, help='Contract/request slug (^[a-z0-9][a-z0-9-]*$)')
    p_grd.add_argument('--ontology', default=default_onto)
    p_grd.add_argument('--target', default=DEFAULT_TARGET)
    p_grd.add_argument('--repo', default=None, help='Override engine git repository URL')
    p_grd.add_argument('--revision', default=None, help='Override engine git revision SHA')
    p_grd.set_defaults(func=cmd_ground)

    p_typ = sub.add_parser('type', help='Inspect exact node-type definitions (forms, takes, gives, owns_state, rules).')
    p_typ.add_argument('ids', nargs='+', help='One or more node type IDs from draft 0.9')
    p_typ.add_argument('--ontology', default=default_onto)
    p_typ.set_defaults(func=cmd_type)

    p_ver = sub.add_parser('verify', help='Assemble contract.yaml, run independent 16-check validator, and render sheet.txt.')
    p_ver.add_argument('--work-dir', required=True, help='Directory containing request.json and decision.yaml')
    p_ver.add_argument('--ontology', default=None)
    p_ver.add_argument('--target', default=None)
    p_ver.set_defaults(func=cmd_verify)

    p_rev = sub.add_parser('review-brief', help='Print an optional blind-review prompt for a strong reviewer model.')
    p_rev.add_argument('--work-dir', required=True)
    p_rev.set_defaults(func=cmd_review_brief)

    args = ap.parse_args()
    raise SystemExit(args.func(args))


if __name__ == '__main__':
    main()
